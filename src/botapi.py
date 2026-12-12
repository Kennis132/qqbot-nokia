"""QQ 官方机器人 OpenAPI 客户端（只依赖标准库）。

与 OneBot 客户端的根本差别
--------------------------
- 身份是**机器人自己**，不是用户的 QQ 号，所以不存在"伪装客户端"的封号风险。
- 回复必须带 msg_id（被动）才有宽松额度；不带 msg_id 就是主动消息，
  额度小且 2025-04-21 起对多数机器人已停止投递。
- 媒体要先上传换 file_info，再以 msg_type=7 发出。

两个必须记住的坑
----------------
1. **取 token 失败也返回 HTTP 200**，必须看 body 里的 code，不能只看状态码。
2. **同一 msg_id + msg_seq 重复发送**会返回 40054005。msg_seq 由 store 递增管理。
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

import config

# 平台把同一个 code 复用到多种原因上（实测 2026-11-28）：
#   code=100017 既是「机器人不存在」，也是「接口调用超过频率限制」（err_code=40023001）。
# 只按 code 查表会把限流说成"机器人被下架"，排障方向直接跑偏。
# 因此**优先用平台给的 message**，code 表只在 message 为空时兜底；err_code 最细，先行匹配。
_ERR_ECODE = {
    40023001: "调用太频繁，请稍后重试",
}
_ERR_TEXT = {
    100016: "AppID 或 Secret 不对",
    100017: "机器人不存在或被下架",
    # 被动回复窗口的三个码（官方错误码表 2026-11-27 版）。2026-11-29 实测：
    # 平台回的是 40034005「回复消息msg_id已过期」，而旧代码只按「时间窗」
    # 三个字判断，导致它既不算窗口错、也不算 msg_seq 去重，
    # 主动/唤醒两级降级被跳过，最终「msg_id 一过期就彻底发不出去」。
    304103: "被动回复的 msg_id 已过期，需要对方再发一条",
    40034001: "消息内容为空",
    40034002: "消息内容太长",
    40034003: "消息类型不对",
    40034005: "被动回复的 msg_id 已过期，需要对方再发一条",
    40034024: "msg_id 无效或越权",
    40034026: "event_id 已过期",
    40034027: "该事件不支持回复消息",
    40034100: "超出回复时间窗，需要对方再发一条",
    40034105: "主动消息发送失败，无权限",
    40034128: "被动回复时间或次数超限，需要对方再发一条",
    40054002: "机器人被禁言",
    40054003: "机器人不是群成员",
    40054005: "重复发送（msg_seq 冲突）",
    40054007: "消息长度超限",
    40054010: "不允许发送 URL",
    40054013: "超出回复时间窗，需要对方再发一条",
    40054016: "机器人已下线",
    11244: "机器人不在该会话中",
}


def _has_cjk(s: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in s)


def _err_text(code, message: str = "", err_code=None) -> str:
    """把平台错误翻成中文短句。

    顺序：err_code（最细） > 中文 message（最准） > code 表（中文兜底）。
    - 平台 message 能区分同 code 下的不同原因（100017 既是"不存在"也是"限流"），
      所以它是中文时优先用它。
    - 但 token 接口回的是英文（invalid appid or secret），功能机用户看不懂，
      此时回落到码表里的中文。
    """
    try:
        ec = int(err_code)
    except (TypeError, ValueError):
        ec = 0
    known = _ERR_ECODE.get(ec)
    if known:
        return known
    try:
        c = int(code)
    except (TypeError, ValueError):
        c = 0
    msg = (message or "").strip()
    if msg and _has_cjk(msg):
        return msg[:40]
    text = _ERR_TEXT.get(c)
    if text:
        return text
    if msg:
        return msg[:40]
    return "平台返回错误 %s" % (code or "未知")


class BotAPI:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.appid = str(cfg.get("appid") or "").strip()
        self.secret = str(cfg.get("secret") or "").strip()
        self.api_base = config.effective_api_base(cfg)
        self.token_url = str(cfg.get("token_url") or "").strip()
        self.timeout = max(2, int(cfg.get("api_timeout") or 8))
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._lock = threading.Lock()
        self._token = ""
        self._expire_at = 0.0
        # 网关地址缓存：/gateway 有频率限制（实测连续取会被 40023001 挡住），
        # 而网关地址本身几乎不变。断线重连时必须复用它，否则重连越快越连不上。
        self._gw = ""
        self._gw_at = 0.0
        self._gw_ttl = 600.0
        self.last_error = ""
        # 最近一次失败的原始错误码 / err_code / message。
        # 中文文案会被截断和改写（40034005 的文案里就没有"时间窗"），
        # 排查与降级判定都只能靠原始码，所以必须留下来。
        self.last_code = 0
        self.last_ecode = 0
        self.last_message = ""
        # 最近一次发送成功时，平台在响应里回的 timestamp（RFC3339 东八区）。
        # 自己发的消息必须用它当 ts：收到的消息用的是平台时钟，
        # 若自己发的用本机时钟，两个时钟有偏差时排序就会错乱。
        self.last_sent_ts = 0

    # ------------------------------------------------------------ 底层

    def _remember_err(self, code, err_code, message: str) -> None:
        """记下最近一次失败的原始错误信息，供上层做精确降级判定。"""
        try:
            self.last_code = int(code)
        except (TypeError, ValueError):
            self.last_code = 0
        try:
            self.last_ecode = int(err_code)
        except (TypeError, ValueError):
            self.last_ecode = 0
        self.last_message = str(message or "")

    def last_error_kind(self) -> str:
        """把最近一次失败归类：`passive_expired` / `dup_seq` / `rate` / `""`。

        按**错误码**判定，不按中文文案——文案会被截断、会被平台改写。
        """
        if self.last_ecode == 40023001:
            return "rate"
        expired = {304103, 40034005, 40034026, 40034128}
        if self.last_code in expired or self.last_ecode in expired:
            return "passive_expired"
        if self.last_code == 40054005 or self.last_ecode == 40054005:
            return "dup_seq"
        return ""

    @staticmethod
    def parse_api_ts(raw) -> int:
        """解析平台时间戳：RFC3339 东八区 / 毫秒数 / 秒数。失败返回 0。"""
        if raw is None or raw == "":
            return 0
        if isinstance(raw, (int, float)):
            v = int(raw)
            return v // 1000 if v > 10 ** 11 else v
        text = str(raw).strip()
        if not text:
            return 0
        if text.isdigit():
            v = int(text)
            return v // 1000 if v > 10 ** 11 else v
        cleaned = re.sub(r"\.\d+", "", text.replace("Z", "+00:00"))
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M:%S"):
            try:
                return int(datetime.strptime(cleaned, fmt).timestamp())
            except ValueError:
                continue
        return 0

    def _request(self, method: str, url: str, body: dict | None = None,
                 auth: bool = True, timeout: float | None = None):
        """返回 (ok, json_dict_or_None, err)。失败一定给中文可读 err。"""
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if auth:
            tok = self.token()
            if not tok:
                return False, None, self.last_error or "还没拿到访问凭据"
            headers["Authorization"] = "QQBot " + tok
            headers["X-Union-Appid"] = self.appid
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read(4 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            # 平台的习惯：业务错误也可能 200，但 4xx 是真错误
            raw = b""
            try:
                raw = exc.read()
            except Exception:                            # noqa: BLE001
                pass
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except (ValueError, UnicodeError):
                return False, None, "平台返回 HTTP %d" % exc.code
            code = obj.get("code")
            err = _err_text(code, obj.get("message") or "", obj.get("err_code"))
            self.last_error = err
            self._remember_err(code, obj.get("err_code"), obj.get("message") or "")
            return False, None, err
        except urllib.error.URLError as exc:
            self.last_error = "连不上平台：%s" % (getattr(exc, "reason", exc) or "超时")
            return False, None, self.last_error
        except TimeoutError:
            self.last_error = "连不上平台：超时"
            return False, None, self.last_error
        except Exception as exc:                          # noqa: BLE001
            self.last_error = "请求失败：%s" % type(exc).__name__
            return False, None, self.last_error
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, UnicodeError):
            return False, None, "平台返回的不是 JSON"
        # 业务错误：有 code 且非 0
        if isinstance(obj, dict) and obj.get("code") not in (None, 0, "0"):
            err = _err_text(obj.get("code"), obj.get("message") or "",
                            obj.get("err_code"))
            self.last_error = err
            self._remember_err(obj.get("code"), obj.get("err_code"),
                               obj.get("message") or "")
            return False, None, err
        return True, obj if isinstance(obj, dict) else {}, ""

    # ------------------------------------------------------------ 凭据

    def token(self, force: bool = False) -> str:
        """拿 access_token，提前 5 分钟刷新。并发只允许一个刷新在飞。"""
        now = time.time()
        if not force and self._token and now < self._expire_at:
            return self._token
        if not (self.appid and self.secret):
            self.last_error = "还没配置 AppID / Secret"
            return ""
        with self._lock:
            # 双重检查：另一个线程可能刚刷完
            if not force and self._token and time.time() < self._expire_at:
                return self._token
            ok, obj, err = self._request(
                "POST", self.token_url,
                {"appId": self.appid, "clientSecret": self.secret},
                auth=False)
            if not ok or not obj:
                self.last_error = err or "取访问凭据失败"
                return ""
            tok = str(obj.get("access_token") or "")
            if not tok:
                # 有些实现把错误放在 200 的 body 里
                self.last_error = _err_text(obj.get("code"), obj.get("message") or "",
                                            obj.get("err_code"))
                return ""
            try:
                ttl = int(obj.get("expires_in") or 7200)
            except (TypeError, ValueError):
                ttl = 7200
            self._token = tok
            self._expire_at = time.time() + max(60, ttl - 300)
            return tok

    # ------------------------------------------------------------ 网关

    def gateway(self, force: bool = False) -> tuple[bool, str, str]:
        """取 WebSocket 网关地址。返回 (ok, url, err)。

        /gateway 有频率限制，而地址极少变化 → 缓存 10 分钟；取失败时如果手里有
        旧地址就直接用旧的（宁可拿旧地址重连，也别让重连被限流彻底卡死）。
        """
        now = time.time()
        if not force and self._gw and now - self._gw_at < self._gw_ttl:
            return True, self._gw, ""
        bases = [self.api_base]
        fb = str(self.cfg.get("api_base_fallback") or "").rstrip("/")
        if fb and fb not in bases:
            bases.append(fb)
        last = ""
        for base in bases:
            ok, obj, err = self._request("GET", base + "/gateway")
            if ok and obj and obj.get("url"):
                if base != self.api_base:
                    sys.stderr.write("[api] %s 不通，已切到 %s\n"
                                     % (self.api_base, base))
                    self.api_base = base
                self._gw = str(obj["url"])
                self._gw_at = now
                return True, self._gw, ""
            last = err or "网关地址为空"
        if self._gw:
            self.last_error = last
            return True, self._gw, ""          # 用旧地址，交给连接层去试
        return False, "", last

    # ------------------------------------------------------------ 发送

    @staticmethod
    def _path(kind: str, peer: str, suffix: str) -> str:
        seg = "groups" if kind == "group" else "users"
        return "/v2/%s/%s/%s" % (seg, peer, suffix)

    def send_text(self, kind: str, peer: str, text: str,
                  msg_id: str = "", msg_seq: int = 0, wakeup: bool = False,
                  at_openid: str = ""):
        """发文本。返回 (ok, id, err)。

        三条通道，由调用方决定用哪条：
        - 带 `msg_id`            → 被动回复（最稳，受被动窗口约束）
        - `wakeup=True`（仅 c2c） → 唤醒消息：用户发起过一次后 30 天内可周期性发，
                                    不消耗主动消息额度（实测 2026-11-28 可用）
        - 都不带                 → 主动消息（群侧实测无权限，私聊侧实测可用）

        `at_openid` 非空时改用 **markdown 消息（msg_type=2）**：
        官方文档（2026-10-26 更新）明确「群聊 @用户」**只支持 markdown 消息**，
        格式 `<qqbot-at-user id="member_openid" />`；旧的 `<@userid>` 即将弃用。
        用 msg_type=0 发这个标签，客户端只会当纯文本，不会渲染成 @。

        **实测（2026-12-11，真凭据）—— 这里踩过一个坑**：
        `{"content": "<qqbot-at-user …/> x", "msg_type": 2}` 平台直接回
        「无效 markdown content」。正文必须放进 `markdown.content` 对象里：
        `{"msg_type": 2, "markdown": {"content": "<qqbot-at-user …/> x"}}`，
        同一条内容这样发就成功。
        """
        if at_openid:
            body = {"msg_type": 2,
                    "markdown": {"content": '<qqbot-at-user id="%s" /> %s'
                                            % (at_openid, text or " ")}}
        else:
            body = {"content": text, "msg_type": 0}
        if msg_id:
            body["msg_id"] = msg_id
            body["msg_seq"] = int(msg_seq or 1)
        elif wakeup and kind == "c2c":
            body["is_wakeup"] = True
        ok, obj, err = self._request(
            "POST", self.api_base + self._path(kind, peer, "messages"), body)
        if not ok:
            return False, "", err
        self.last_sent_ts = self.parse_api_ts((obj or {}).get("timestamp"))
        return True, str((obj or {}).get("id") or ""), ""

    def upload_media(self, kind: str, peer: str, data: bytes,
                     file_type: int = 1):
        """上传图片/语音等，换回 file_info。file_type：1图 2视频 3语音 4文件。

        官方不要求公网 CDN，可直接用 file_data（base64）上传。
        返回 (ok, file_info, err)。
        """
        import base64

        if not data:
            return False, "", "文件是空的"
        body = {
            "file_type": int(file_type),
            "file_data": base64.b64encode(data).decode("ascii"),
            "srv_send_msg": False,
        }
        ok, obj, err = self._request(
            "POST", self.api_base + self._path(kind, peer, "files"), body,
            timeout=max(self.timeout, 20))
        if not ok:
            return False, "", err
        info = str((obj or {}).get("file_info") or "")
        if not info:
            return False, "", "上传后没拿到 file_info"
        return True, info, ""

    def send_media(self, kind: str, peer: str, file_info: str,
                   msg_id: str = "", msg_seq: int = 0, caption: str = " ",
                   wakeup: bool = False):
        """以 msg_type=7 发媒体。caption 官方要求非空，默认一个空格。"""
        body = {"content": caption or " ", "msg_type": 7,
                "media": {"file_info": file_info}}
        if msg_id:
            body["msg_id"] = msg_id
            body["msg_seq"] = int(msg_seq or 1)
        elif wakeup and kind == "c2c":
            body["is_wakeup"] = True
        ok, obj, err = self._request(
            "POST", self.api_base + self._path(kind, peer, "messages"), body)
        if not ok:
            return False, "", err
        self.last_sent_ts = self.parse_api_ts((obj or {}).get("timestamp"))
        return True, str((obj or {}).get("id") or ""), ""

    # ------------------------------------------------------------ 自检

    def ping(self) -> dict:
        """状态页用：探一次凭据与网关。"""
        started = time.time()
        if not self.token():
            return {"ok": False, "err": self.last_error or "凭据无效",
                    "ms": int((time.time() - started) * 1000), "info": {}}
        ok, url, err = self.gateway()
        return {"ok": ok, "err": err, "url": url,
                "info": {"appid": self.appid, "api": self.api_base},
                "ms": int((time.time() - started) * 1000)}
