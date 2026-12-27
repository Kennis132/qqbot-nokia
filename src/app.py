"""bot-nokia · 给 Nokia 220 4G（Opera Mini 4.4）用的零 JS QQ 机器人前端。

与 qq-nokia（OneBot 版）的根本区别
---------------------------------
- 身份是**官方机器人账号**，不是用户的 QQ 号 → 不存在"伪装客户端"的封号风险。
- 官方**没有好友/群列表接口**，也没有历史消息接口，所以：
  * 通讯录页改为"已发现的会话"（谁跟机器人说过话）；
  * 「打开会话补历史」取消，页面只显示接入后收到的消息。
- 发言必须尽量带 msg_id 走**被动回复**（群 5 分钟 / 单聊 60 分钟），
  超窗口会失败，页面要明确告知。

路由
    GET  /              会话列表（未读 / 最后一条）
    GET  /c?k=u:xxx     会话页（看消息 + 发文本表单）
    GET  /p?w=f|g       已发现的会话（单聊 / 群）
    GET  /s             状态：WS 连接、凭据、统计
    GET  /a             访问口令页
    GET  /em            表情面板
    GET  /d             追加 emoji 到草稿
    GET  /st            发内置表情包（图片消息）
    GET  /e/<码点>.png  emoji 小图
    GET  /i?k=<key>     聊天图片
    GET  /fav           收藏夹列表
    GET  /fav/v?id=N    收藏详情（文字快照 + 本地图片）
    GET  /fav/i?id=N&n=K  收藏图片（服务端本地文件直出）
    GET  /fav/add?k=<会话>&id=<消息rid>&pg=<页>  收藏一条消息
    GET  /fav/del?id=N  取消收藏
    GET  /healthz       健康检查（不鉴权）
    POST /auth          校验口令（PRG）
    POST /send          发消息（PRG）

自动更新：零 JS，用 HTTP Refresh 头 + <meta http-equiv="refresh"> 双通道让页面自载。
只在第 1 页生效，URL 加 au=0 可临时关（打字时用，否则刷新会清空输入框）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import botapi                                        # noqa: E402
import botws                                         # noqa: E402
import compat                                        # noqa: E402
import config                                        # noqa: E402
import emoji as emo                                  # noqa: E402
import events                                        # noqa: E402
import media as media_mod                            # noqa: E402
import render                                         # noqa: E402
from store import Store                               # noqa: E402

CFG: dict = {}
ST: Store | None = None
API: botapi.BotAPI | None = None
WS: botws.BotWS | None = None
MEDIA: media_mod.Media | None = None
FAV_DIR: Path | None = None        # 收藏副本目录 data/favorites/
AUTH_TOKEN = ""
COOKIE_AUTH = "botauth"
COOKIE_MAX_AGE = 365 * 86400
# 会话键：u:<user_openid> / g:<group_openid>。openid 是长串，可能含 - _
# 长度下限放宽到 1：真实 openid 都是 32+ 位，校验过紧只会在自检/手填时误伤
_CONV_RE = re.compile(r"^[ug]:[A-Za-z0-9_\-]{1,80}$")
_EMOJI_PATH_RE = re.compile(r"^/e/([0-9a-f]{2,}(?:-[0-9a-f]{2,}){0,8})\.png$")


def auth_token(code: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", (code or "").encode("utf-8"),
                               b"bot-nokia", 100_000).hex()[:32]


def init(cfg: dict, st: Store, api: botapi.BotAPI) -> None:
    """注入依赖。selftest 用同一入口在线程里起服务，不依赖全局副作用。"""
    global CFG, ST, API, MEDIA, FAV_DIR, AUTH_TOKEN
    CFG, ST, API = cfg, st, api
    AUTH_TOKEN = auth_token(cfg.get("access_code") or "") if cfg.get("access_code") else ""
    render.set_token(AUTH_TOKEN)
    render.set_emoji_px(int(cfg.get("emoji_px") or 20))
    data_dir = Path(str(cfg.get("data_dir") or "")) if cfg.get("data_dir") else (ROOT / "data")
    emo.init(data_dir / "emoji", cfg)
    MEDIA = media_mod.Media(data_dir / "media", cfg)
    FAV_DIR = data_dir / "favorites"
    try:
        FAV_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    if cfg.get("access_code"):
        sys.stderr.write("[auth] 页面口令已启用\n")
    if not config.has_credentials(cfg):
        sys.stderr.write("[warn] 未配置 appid / secret：收不到也发不出消息\n")


def ingest(msg: dict) -> bool:
    """把规范化后的消息入库，登记图片并异步预取，记住被动回复用的 msg_id。

    返回是否新消息（官方同一条消息可能重复投递，靠 msg_id 主键去重）。
    """
    if not (ST and msg):
        return False
    conv = str(msg.get("conv") or "")
    media_items = msg.get("media_items") or msg.get("images") or []
    keys: list[str] = []
    for it in media_items:
        if not isinstance(it, dict):
            continue
        # 视频若有封面字段就优先用封面（thumb）；否则下载 mp4 由 ffmpeg 抽首帧
        thumb = str(it.get("thumb") or "").strip()
        url = thumb or str(it.get("url") or "")
        kind = "image" if thumb else str(it.get("kind") or "image")
        if not url:
            continue
        key = media_mod.key_for(url)
        if key in keys:
            continue
        keys.append(key)
        ST.media_register(key, url, kind)
        if MEDIA is not None:
            MEDIA.ensure_async(key, url, kind=kind)
    if keys:
        # 合并转发的聊天记录一条消息里可能有多张图/多个视频（实测一条含 2 张图）。
        # 单列 media 存逗号分隔的 key 列表，单图时与旧格式完全一致。
        msg["media"] = ",".join(keys)
    stored = ST.put_message(msg, unread_delta=0 if msg.get("is_self") else 1)
    if stored and not msg.get("is_self"):
        # 被动回复只能基于「最近一条入站消息」，必须持久化（重启后窗口仍有效）
        ST.set_last_inbound(conv, str(msg.get("msg_id") or ""),
                            int(msg.get("ts") or time.time()))
        # 同一条消息 @ 了哪些**别的**机器人 → 顺手写进名册。
        # 这是「@凯伊 / @AL_1S」的 openid 唯一来源：真实事件，不猜不写死。
        for b in (msg.get("at_bots") or []):
            try:
                ST.bot_learn(str(b.get("openid") or ""),
                             str(b.get("name") or ""), conv)
            except Exception:                            # noqa: BLE001
                pass
    return stored


_ARCH_SWEPT = [0.0]          # 上次清理过期归档的时间戳


def _data_dir() -> str:
    return str(CFG.get("data_dir") or (ROOT / "data"))


def _fav_unlink(name: str) -> None:
    """删收藏副本文件。只认固定命名格式，防路径穿越。"""
    if FAV_DIR is None:
        return
    if not re.match(r"^f\d+-\d+\.jpg$", str(name or "")):
        return
    try:
        (FAV_DIR / name).unlink()
    except OSError:
        pass


def _fav_copy_files(fav_id: int, keys: list[str]) -> list[dict]:
    """把已缓存的图片 / 视频首帧复制到 data/favorites/。

    只复制**已缓存**的 200px JPEG：不在这里触发网络下载，收藏请求不卡。
    未缓存的由页面提示先点开加载。
    """
    saved: list[dict] = []
    if not (ST and MEDIA and FAV_DIR) or not keys:
        return saved
    try:
        FAV_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return saved
    for idx, key in enumerate(keys):
        if not key or not MEDIA.have(key):
            continue
        info = ST.media_get(key) or {}
        kind = str(info.get("kind") or "image")
        try:
            data = MEDIA.path(key).read_bytes()
        except OSError:
            continue
        if len(data) < 128:
            continue
        name = "f%d-%d.jpg" % (int(fav_id), idx)
        try:
            (FAV_DIR / name).write_bytes(data)
        except OSError:
            continue
        w, h = MEDIA.size(key)
        if not (w and h):
            w, h = int(info.get("w") or 0), int(info.get("h") or 0)
        ST.fav_add_file(fav_id, idx, name, kind, w, h)
        saved.append({"ord": idx, "name": name, "kind": kind,
                      "w": w, "h": h})
    return saved


def _archive_event(name: str, data: dict) -> None:
    """把收到的原始事件追加到 data/events-YYYYMMDD.jsonl。

    为什么必须做：官方**没有历史消息接口**，接入前和归档没开时的消息永久不可得；
    连"收到过但解析失败"这类事实，也只有原始 payload 能证明。
    为什么在入库之前写：parse/ingest 抛异常时原文仍在，复盘才有据可查。
    归档失败绝不能影响主流程，整体静默。
    """
    if not CFG.get("event_archive"):
        return
    try:
        rec = {"ts": int(time.time()), "t": name, "d": data}
        line = json.dumps(rec, ensure_ascii=False)
        if len(line) > 60000:
            # 单条异常大：只留事件名与头部，别把盘写爆
            rec = {"ts": rec["ts"], "t": name,
                   "d": {"_truncated": True, "_head": line[:2000]}}
            line = json.dumps(rec, ensure_ascii=False)
        path = os.path.join(_data_dir(), "events-%s.jsonl" % time.strftime("%Y%m%d"))
        os.makedirs(_data_dir(), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:                                   # noqa: BLE001
        pass
    now = time.time()
    if now - _ARCH_SWEPT[0] > 3600:                     # 每小时最多扫一次
        _ARCH_SWEPT[0] = now
        _sweep_archive()


def _sweep_archive() -> None:
    """删掉超过 event_archive_days 天的 events-*.jsonl。失败静默。"""
    try:
        keep = max(1, int(CFG.get("event_archive_days") or 7))
        cutoff = time.time() - keep * 86400
        folder = _data_dir()
        for fn in os.listdir(folder):
            if not (fn.startswith("events-") and fn.endswith(".jsonl")):
                continue
            p = os.path.join(folder, fn)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    sys.stderr.write("[arch] 清理过期归档 %s\n" % fn)
            except OSError:
                pass
    except Exception:                                   # noqa: BLE001
        pass


def on_ws_event(name: str, data: dict) -> None:
    """WebSocket 事件回调。必须快：只写库/写盘，不做网络请求。"""
    _archive_event(name, data)
    try:
        msg = events.parse_event(
            name, data,
            text_limit=int(CFG.get("message_limit") or 500),
            forward_limit=int(CFG.get("forward_limit") or 0))
        if msg:
            stored = ingest(msg)
            # 事件名必须一并记下来：`GROUP_AT_MESSAGE_CREATE` 与
            # `GROUP_MESSAGE_CREATE` 都算群消息，但前者是 @ 触发、后者是全量。
            # 曾经只记时间不记名字，导致"群里到底 @ 没 @ 就收得到"这件事查无可查。
            ST.meta_set("last_event", "%s %s" % (
                name, time.strftime("%m-%d %H:%M:%S")))
            sys.stderr.write("[ev] %s %s%s\n" % (
                name, time.strftime("%H:%M:%S"),
                ("  @" + str(msg.get("sender_name") or ""))
                if msg.get("at_me") else ""))
            # 被 @ 就回一句。只在**新消息**上做：官方同一 msg_id 可能重复推送，
            # ingest 靠主键去重返回 False，双推不会回两遍。
            if stored and msg.get("at_me") and CFG.get("at_reply"):
                try:
                    _AT_Q.put_nowait(msg)
                except queue.Full:
                    sys.stderr.write("[at] 队列满，丢弃本条\n")
        elif events.is_pingable(name, data):
            # 入群/加好友：只记一笔，让状态页能看到
            ST.meta_set("last_notice", "%s %s" % (
                name, time.strftime("%m-%d %H:%M:%S")))
            sys.stderr.write("[ev] %s（通知）\n" % name)
    except Exception as exc:                             # noqa: BLE001
        sys.stderr.write("[ws] 入库失败 %s: %s\n" % (name, exc))


def conv_parts(k: str) -> tuple[str, str]:
    return ("group" if k.startswith("g:") else "c2c"), k[2:]


def conv_label(kind: str, peer: str, name: str = "") -> str:
    """官方不给昵称/群名，只能退化显示 openid 短码。"""
    if name:
        return name
    tail = peer[-6:] if len(peer) > 6 else peer
    return ("群 " if kind == "group" else "用户 ") + tail


def _window_err(err: str) -> bool:
    """平台是不是因为「被动回复窗口过期/超时」拒绝的。

    2026-11-29 修：原实现只认「时间窗」三个字，而平台实际回的是
    **40034005「回复消息msg_id已过期」**（官方错误码表另有 304103 / 40034128），
    文案里根本没有"时间窗"。于是这个错误既不算窗口错、也不算 msg_seq 去重，
    _deliver() 在第 345 行「非窗口且非去重 → 直接 return」处退出，
    **② 唤醒、③ 主动消息两级降级永远执行不到**，
    表现为「msg_id 一过期就彻底发不出去，消息永久丢失」。

    判定改两层：① 平台原始错误码（最可靠）② 文案关键词兜底。
    """
    try:
        kind = API.last_error_kind() if API is not None else ""
    except Exception:                                        # noqa: BLE001
        kind = ""
    if kind == "passive_expired":
        return True
    e = err or ""
    return ("时间窗" in e or "过期" in e or "超时" in e or "超限" in e)


def _dup_err(err: str) -> bool:
    """是不是 msg_seq 去重撞车（40054005「消息被去重，请检查请求msgseq」）。

    平台的去重记录在服务端，本地计数落后时（换机/重装/外部脚本发过）必撞，
    这种情况可以跳到更大的 seq 自愈，不该直接失败。
    """
    e = err or ""
    return "去重" in e or "重复发送" in e or "msgseq" in e.lower() or "msg_seq" in e.lower()


def _wake_quota_err(err: str) -> bool:
    """唤醒通道的区间配额用完了（「召回消息已达区间上限」）。

    实测（2026-11-28）：`is_wakeup` 不是「30 天内随便发」，它有**区间配额**，
    一个区间内发满就拒。配额用完后再死试只是白费一次请求，所以命中后退避一段时间。
    """
    e = err or ""
    return "区间上限" in e or "召回消息" in e


# 唤醒通道退避到此时间点（进程内）。换进程会重试一次，代价只是一个失败请求。
_WAKE_COOL_UNTIL = 0.0


def sent_ts(fallback: int = 0) -> int:
    """自己发出的消息该用的时间戳。

    必须优先取**平台在发送响应里回的 timestamp**：收到的消息用的是平台时钟，
    自己发的若用本机时钟，两台时钟哪怕差几秒，`ORDER BY ts` 就会把回复
    排到用户下一条消息之后（2026-11-29 实测：1677 条里 11 处倒挂，
    全是「本机时钟发的回复」紧跟着「平台时钟的入站消息」）。
    rowid 兜底只能解决同秒并列，解决不了时间戳本身就错位的情况。
    拿不到平台时间时才退回本地时刻。
    """
    try:
        ts = int(API.last_sent_ts or 0) if API is not None else 0
    except Exception:                                        # noqa: BLE001
        ts = 0
    return ts or int(fallback or time.time())


def reply_window(k: str) -> tuple[int, int]:
    """返回 (剩余秒数, 窗口总长)。**只用于界面提示，不用于拦截发送。**

    实测（2026-11-28）：群窗口比文档的 5 分钟宽，一条 390 秒前的 msg_id 仍能发；
    而主动消息对个人主体机器人无权限。所以本地估算宁可宽松——拦错会白丢消息。
    """
    _mid, ts = ST.get_last_inbound(k) if ST else ("", 0)
    kind, _ = conv_parts(k)
    total = int(CFG.get("reply_window_group" if kind == "group" else "reply_window_c2c")
                or (300 if kind == "group" else 3600))
    if not ts:
        return 0, total
    return max(0, total - int(time.time() - ts)), total


def url_back() -> str:
    return "/" + ("?" + render.Q() if render.token() else "")


def deliver(k: str, text: str, data: bytes | None = None,
            at_openid: str = "") -> tuple[bool, str]:
    """发送统一入口（模块级，页面和后台 @ 回复线程共用）。

    data 为 None 走文本，否则先上传再发图片。
    三级降级：被动回复 → 唤醒（仅 c2c）→ 主动消息。

    实测（2026-11-28，真凭据）：
    - 被动回复：群聊窗口比文档的 5 分钟宽（390 秒前的 msg_id 仍成功）；
    - 唤醒 `is_wakeup`：**私聊可用**，用户发起过一次后 30 天内可周期性发，
      且不消耗主动消息额度 —— 私聊「随时能回」主要靠它；
    - 主动消息：**群侧无权限**（平台原话「主动消息失败, 无权限」），
      私聊侧可用（连发 6 条全成功）。
    所以降级链按会话类型分开，且本地窗口只作提示、**从不拦截**。

    `at_openid` 三条通道都带。**群里 @ 只认 markdown 消息**（msg_type=2 +
    `<qqbot-at-user id="member_openid" />`），所以只要有 @ 就整体改走 markdown。
    实测（2026-12-11）：@ 别的机器人是本项目「让凯伊 / AL_1S 干活」的唯一手段 ——
    不 @ 它们，它们在群里不会理你。
    """
    kind, peer = conv_parts(k)
    info = ""
    if data is not None:
        ok, info, err = API.upload_media(kind, peer, data, file_type=1)
        if not ok:
            return False, err or "上传失败"
    tries: list[tuple[str, str]] = []      # (通道名, 错误)
    # 注意别叫 base：下面去重自愈里 base 是「时间戳基数」，重名会把 dict 覆盖成 int
    atkw: dict = {"at_openid": at_openid} if at_openid else {}

    def send(channel: str, **kw) -> bool:
        if data is None:
            kw.update(atkw)                  # at 只对文本消息有意义
            ok, _i, err = API.send_text(kind, peer, text, **kw)
        else:
            # 图片消息不支持 @（平台侧 @ 仅 markdown 文本可用），照旧发图
            ok, _i, err = API.send_media(kind, peer, info, **kw)
        if not ok:
            tries.append((channel, err or "失败"))
        return ok

    # ① 被动回复：只要有入站 msg_id 就先试，不看本地窗口
    mid, _ts = ST.get_last_inbound(k)
    if mid:
        kw = {"msg_id": mid, "msg_seq": ST.next_seq(k, mid)}
        if send("被动", **kw):
            return True, ""
        err0 = tries[-1][1]
        if _dup_err(err0):
            # 本地计数落后于平台的去重记录 → 跳到时间戳基数重试（两次机会）
            base = int(time.time()) % 100000
            for jump in (base, base + 500):
                kw["msg_seq"] = ST.bump_seq(k, mid, jump)
                if send("被动", **kw):
                    return True, ""
                if not _dup_err(tries[-1][1]):
                    break
            err0 = tries[-1][1]
        # 非窗口类错误（内容违规等）再降级只会重复发，直接报错
        if not _window_err(err0) and not _dup_err(err0):
            return False, err0
        # 窗口过期 → 这个 msg_id 之后也永远发不出去，顺手清掉：
        # 否则每次发消息都要先拿一个必然失败的 id 去撞一次墙。
        if _window_err(err0):
            ST.clear_last_inbound(k)

    # ② 唤醒：仅私聊。不过它有区间配额，用完就退避，别每次白试
    global _WAKE_COOL_UNTIL
    if kind == "c2c" and time.time() >= _WAKE_COOL_UNTIL:
        if send("唤醒", wakeup=True):
            return True, ""
        if _wake_quota_err(tries[-1][1]):
            _WAKE_COOL_UNTIL = time.time() + int(
                CFG.get("wakeup_cooldown_sec") or 21600)

    # ③ 主动消息
    if send("主动"):
        return True, ""

    # 全失败 → 挑最有用的一条错误给用户看
    names = {"主动": 1, "唤醒": 2, "被动": 3}
    best = sorted(tries, key=lambda x: names.get(x[0], 9))[0][1]
    if kind == "group" and "无权限" in best:
        return False, "群未开「主动回复权限」，需在群设置里打开，或等对方再发一条"
    return False, best or "发送失败"


# ------------------------------------------------------ 群内 @ 自动回复（「激活」）
#
# 为什么必须异步入队：on_ws_event 跑在 botws 的 WebSocket 读循环里，
# 在里面直接发 HTTP 会卡住收包 → 心跳超时 → 掉线。所以只入队，由独立线程发。

_AT_Q: "queue.Queue[dict]" = queue.Queue(maxsize=200)
_AT_LAST: dict = {}                       # conv -> 上次回复时间，防连点刷屏
_AT_LOCK = threading.Lock()


def _md_safe(text: str) -> str:
    """清洗 markdown 特殊字符。

    回复带 @ 时必须走 msg_type=2（markdown），否则 @ 标签不渲染。但正文里的
    `# * _ ` [ ] > | ~` 会被 QQ 当格式标记，在 240px 的群里显示成一坨。
    统一降级成空格，再压掉多余空白。
    """
    out = "".join(" " if ch in "#*_`[]()~|>" else ch for ch in (text or ""))
    return " ".join(out.split())[:200]


def at_reply(msg: dict) -> None:
    """被 @ 时回一句。调用方已判定 at_me，这里只管发。"""
    k = str(msg.get("conv") or "")
    if not k:
        return
    cool = int(CFG.get("at_reply_cooldown") or 0)
    now = time.time()
    with _AT_LOCK:
        if cool > 0 and now - _AT_LAST.get(k, 0.0) < cool:
            sys.stderr.write("[at] 冷却中（%ds 内已回过），跳过\n" % cool)
            return
        _AT_LAST[k] = now
    text = _md_safe(str(CFG.get("at_reply_text") or "")) or "在"
    # 群里 @用户 要填 member_openid，消息里的 sender_id 正是它
    at = str(msg.get("sender_id") or "") if CFG.get("at_reply_mention") else ""
    ok, err = deliver(k, text, None, at_openid=at)
    sys.stderr.write("[at] %s %s → %s\n" % (
        "已回" if ok else "失败", msg.get("sender_name") or "?", err or "ok"))


def _at_worker(n: int) -> None:
    while True:
        msg = _AT_Q.get()
        try:
            at_reply(msg)
        except Exception as exc:                        # noqa: BLE001
            sys.stderr.write("[at] worker%d 异常：%s\n" % (n, exc))
        finally:
            _AT_Q.task_done()


class Handler(BaseHTTPRequestHandler):
    server_version = "BotNokia"
    sys_version = ""
    protocol_version = "HTTP/1.0"          # 老代理链路上更稳

    # ------------------------------------------------------------ 输出

    def _cookies(self) -> list[str]:
        return getattr(self, "_set_cookies", [])

    def _send(self, code: int, body: str | bytes,
              ctype: str = "text/html; charset=utf-8",
              refresh: tuple[int, str] | None = None,
              cache: str = "") -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else body
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            if cache:
                self.send_header("Cache-Control", cache)
            else:
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
            if refresh and int(refresh[0]) > 0:
                self.send_header("Refresh",
                                 "%d; url=%s" % (int(refresh[0]), refresh[1]))
            for item in self._cookies():
                self.send_header("Set-Cookie", item)
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _html(self, code: int, tpl: str, title: str, body: str,
              refresh: tuple[int, str] | None = None) -> None:
        sec, rurl = refresh if refresh else (0, "")
        page = render.fill(tpl, title, body, refresh=sec, refresh_url=rurl)
        size = len(page.encode("utf-8"))
        budget = int(CFG.get("max_page_bytes") or 15360)
        if size > budget:
            sys.stderr.write("[warn] 页面 %d 字节超过 %d 预算：%s\n"
                             % (size, budget, self.path))
        self._send(code, page, refresh=refresh)

    def _redirect(self, location: str) -> None:
        try:
            self.send_response(302)
            self.send_header("Location",
                             urllib.parse.quote(location, safe="/?=&#:+,%~"))
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            for item in self._cookies():
                self.send_header("Set-Cookie", item)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def log_message(self, fmt, *args):                 # noqa: D102
        try:
            line = fmt % args
            # t= 是访问令牌，绝不明文进日志
            line = re.sub(r"([?&](?:k|t|s)=)[^&\s\"']+", r"\1***", line)
            sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), line))
            sys.stderr.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    # ------------------------------------------------------------ 输入

    def _query(self) -> tuple[dict, str]:
        parsed = urllib.parse.urlsplit(self.path)
        return urllib.parse.parse_qs(parsed.query, keep_blank_values=True), parsed.path

    @staticmethod
    def _one(qs: dict, key: str, default: str = "") -> str:
        v = qs.get(key)
        if isinstance(v, list):
            return (v[0] if v else "") or default
        return (v or "") or default

    def _form(self) -> dict:
        try:
            length = min(max(0, int(self.headers.get("Content-Length") or 0)), 16384)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""
        return {k: (v[0] if isinstance(v, list) and v else "")
                for k, v in urllib.parse.parse_qs(
                    raw.decode("utf-8", "replace"), keep_blank_values=True).items()}

    def _add_cookie(self, name: str, value: str) -> None:
        if not hasattr(self, "_set_cookies"):
            self._set_cookies = []
        self._set_cookies.append(compat.build_cookie(name, value, COOKIE_MAX_AGE))

    def _authed(self, qs: dict | None = None, form: dict | None = None) -> bool:
        if not AUTH_TOKEN:
            return True
        cand = ""
        if qs:
            cand = self._one(qs, "t")
        if not cand and form:
            cand = str(form.get("t") or "")
        if not cand:
            cand = compat.parse_cookies(self.headers.get("Cookie")).get(COOKIE_AUTH, "")
        return bool(cand) and secrets.compare_digest(cand, AUTH_TOKEN)

    def _auth_page(self, wrong: bool = False) -> None:
        self._html(200, "auth", "进入 · " + str(CFG.get("title") or "QQ 机器人"),
                   render.auth_body(CFG, wrong))

    def _notice(self, message: str, detail: str = "", code: int = 200,
                back: str | None = None) -> None:
        self._html(code, "notice", "提示", render.notice_body(CFG, message, detail, back))

    # ------------------------------------------------------------ GET

    def do_GET(self):                                   # noqa: N802
        try:
            self._route_get()
        except Exception as exc:                        # noqa: BLE001
            sys.stderr.write("[err] GET %s %s\n" % (self.path, exc))
            try:
                self._send(500, '<!DOCTYPE html><html><body>'
                                '<p>服务器开小差了。</p></body></html>')
            except Exception:
                pass

    def _route_get(self) -> None:
        qs, path = self._query()
        if path == "/healthz":
            return self._send(200, "ok", "text/plain; charset=utf-8")
        if path == "/favicon.ico":
            return self._send(204, "", "text/plain; charset=utf-8")
        png = _EMOJI_PATH_RE.match(path)
        if png:
            return self._emoji_png(png.group(1))
        if path == "/a":
            return self._auth_page(self._one(qs, "w") == "1")
        if not self._authed(qs):
            return self._auth_page()

        if path in ("/", "/index.html"):
            return self._home(qs)
        if path == "/c":
            return self._chat(qs)
        if path == "/p":
            return self._peers(qs)
        if path == "/s":
            return self._status()
        if path == "/em":
            return self._emoji_page(qs)
        if path == "/d":
            return self._draft_add(qs)
        if path == "/st":
            return self._sticker_send(qs)
        if path == "/i":
            return self._image(qs)
        if path == "/fav":
            return self._fav_home(qs)
        if path == "/fav/v":
            return self._fav_view(qs)
        if path == "/fav/i":
            return self._fav_image(qs)
        if path == "/fav/add":
            return self._fav_add(qs)
        if path == "/fav/del":
            return self._fav_del(qs)
        return self._notice("没有这个页面。", code=404)

    # ------------------------------------------------------------ 表情与图片

    def _emoji_png(self, code: str) -> None:
        try:
            ch = "".join(chr(int(part, 16)) for part in code.split("-"))
        except ValueError:
            return self._send(404, "", "text/plain; charset=utf-8")
        if len(ch) > 12 or not emo.contains(ch):
            return self._send(404, "", "text/plain; charset=utf-8")
        data = emo.png(ch, int(CFG.get("emoji_px") or 20))
        if not data:
            return self._send(404, "", "text/plain; charset=utf-8")
        self._send(200, data, "image/png", cache="max-age=604800")

    def _image(self, qs: dict) -> None:
        key = self._one(qs, "k")
        if not re.match(r"^m[0-9a-f]{10,20}$", key or ""):
            return self._notice("图片编号不对。", back=url_back())
        if MEDIA is None or ST is None:
            return self._notice("服务没初始化。")
        if not MEDIA.have(key):
            info = ST.media_get(key)
            if not info or not info.get("url"):
                return self._notice("这张图没存下来，可能已被清理。", back=url_back())
            ok, err, w, h = MEDIA.ensure(key, str(info.get("url") or ""),
                                         kind=str(info.get("kind") or "image"))
            if not ok:
                return self._notice("图片加载失败。", err, back=url_back())
            # 无论有没有拿到尺寸都要标记：文件已落盘，state 留着 new 会让
            # 清理/预取逻辑把它当成"还没下过"，元数据就失真了。
            ST.media_mark(key, "ok", int(w or 0), int(h or 0))
        p = MEDIA.path(key)
        try:
            data = p.read_bytes()
        except OSError:
            return self._notice("图片文件读不出来。", back=url_back())
        self._send(200, data, "image/jpeg", cache="max-age=86400")

    # ------------------------------------------------------------ 收藏

    @staticmethod
    def _int_arg(qs: dict, key: str, default: int = 0) -> int:
        try:
            return int(Handler._one(qs, key, str(default)) or default)
        except (TypeError, ValueError):
            return default

    def _fav_home(self, qs: dict) -> None:
        size = max(1, int(CFG.get("fav_page_size") or 6))
        total = ST.fav_count()
        pages = max(1, int(math.ceil(total / float(size))))
        try:
            page = max(1, min(pages, int(self._one(qs, "pg", "1") or 1)))
        except ValueError:
            page = 1
        favs = ST.fav_list(size, (page - 1) * size)
        body = render.fav_list_body(CFG, favs, page, pages,
                                    info=self._one(qs, "n"))
        self._html(200, "fav", "收藏", body)

    def _fav_view(self, qs: dict) -> None:
        fid = self._int_arg(qs, "id")
        fav = ST.fav_get(fid) if (ST and fid > 0) else None
        if not fav:
            return self._notice("这条收藏不存在，可能已取消。",
                                back=render.url("/fav"))
        body = render.fav_detail_body(CFG, fav)
        self._html(200, "fav", "收藏", body)

    def _fav_image(self, qs: dict) -> None:
        """收藏图片出口：直接读 data/favorites/ 本地副本，不碰网络与媒体缓存。"""
        fid = self._int_arg(qs, "id")
        n = self._int_arg(qs, "n", -1)
        if fid <= 0 or n < 0 or ST is None or FAV_DIR is None:
            return self._send(404, "", "text/plain; charset=utf-8")
        files = ST.fav_files(fid)
        hit = next((f for f in files if int(f.get("ord") or 0) == n), None)
        name = str((hit or {}).get("name") or "")
        if not re.match(r"^f\d+-\d+\.jpg$", name):
            return self._send(404, "", "text/plain; charset=utf-8")
        try:
            data = (FAV_DIR / name).read_bytes()
        except OSError:
            return self._send(404, "", "text/plain; charset=utf-8")
        self._send(200, data, "image/jpeg", cache="max-age=86400")

    def _fav_add(self, qs: dict) -> None:
        """从会话页收藏一条消息：文字快照 + 已缓存图片副本 → 本地 favorites。"""
        k = self._one(qs, "k")
        if not _CONV_RE.match(k):
            return self._redirect("/?" + render.Q())
        try:
            pg = int(self._one(qs, "pg", "1") or 1)
        except ValueError:
            pg = 1
        fv_kw = {"fv": 1} if self._one(qs, "fv") == "1" else {}
        pg_kw = {"pg": pg} if pg > 1 else {}
        rid = self._int_arg(qs, "id")
        msg = ST.message_by_rid(rid) if (ST and rid > 0) else None
        if not msg or str(msg.get("conv") or "") != k:
            return self._redirect("/c?" + render.Q(
                k=k, e="消息不存在，可能已被清理", **fv_kw, **pg_kw))
        existing = ST.fav_find(str(msg.get("msg_id") or ""))
        if existing:
            return self._redirect("/fav/v?" + render.Q(id=existing["id"]))
        keys = [x for x in str(msg.get("media") or "").split(",") if x]
        ready: list[tuple[str, str]] = []
        for key in keys:
            if MEDIA is None or not MEDIA.have(key):
                continue
            info = ST.media_get(key) or {}
            ready.append((key, str(info.get("kind") or "image")))
        if keys and not ready:
            return self._redirect("/c?" + render.Q(
                k=k, e="图片还没加载，先点开图片或视频首帧再收藏",
                **fv_kw, **pg_kw))
        n_img = sum(1 for _key, kind in ready if kind != "video")
        snap = render.drop_pic_placeholders(
            render.md_plain(str(msg.get("text") or "")), n_img).strip()
        if not snap:
            if ready:
                snap = "[视频]" if n_img == 0 else ""
            else:
                snap = "[消息]"
        fav_id = ST.fav_create(msg, snap)
        if fav_id <= 0:
            return self._redirect("/c?" + render.Q(
                k=k, e="收藏失败", **fv_kw, **pg_kw))
        saved = _fav_copy_files(fav_id, [key for key, _kind in ready])
        if keys and not saved:
            for name in ST.fav_delete(fav_id):
                _fav_unlink(name)
            return self._redirect("/c?" + render.Q(
                k=k, e="图片缓存失效，收藏失败", **fv_kw, **pg_kw))
        return self._redirect("/c?" + render.Q(
            k=k, pg=pg if pg > 1 else None, n="已收藏", **fv_kw))

    def _fav_del(self, qs: dict) -> None:
        fid = self._int_arg(qs, "id")
        if fid <= 0 or ST is None or not ST.fav_get(fid):
            return self._redirect("/fav?" + render.Q(n="这条收藏不存在"))
        for name in ST.fav_delete(fid):
            _fav_unlink(name)
        return self._redirect("/fav?" + render.Q(n="已取消收藏"))

    def _emoji_page(self, qs: dict) -> None:
        k = self._one(qs, "k")
        if not _CONV_RE.match(k):
            return self._notice("会话编号不对。", "先打开一个会话再来选表情。")
        conv = ST.get_conv(k) or {"conv": k}
        if not conv.get("name"):
            kind, peer = conv_parts(k)
            conv["name"] = conv_label(kind, peer)
        body = render.emoji_body(CFG, conv, self._one(qs, "e"),
                                 fav_on=self._one(qs, "fv") == "1")
        self._html(200, "emoji", "表情", body)

    def _draft_add(self, qs: dict) -> None:
        k = self._one(qs, "k")
        if not _CONV_RE.match(k):
            return self._redirect("/?" + render.Q())
        code = self._one(qs, "e")
        try:
            ch = "".join(chr(int(p, 16)) for p in code.split("-")) if code else ""
        except ValueError:
            ch = ""
        if ch and emo.contains(ch):
            cur = ST.get_draft(k)
            limit = int(CFG.get("message_limit") or 500)
            ST.set_draft(k, (cur + ch)[:limit])
        fv_kw = {"fv": 1} if self._one(qs, "fv") == "1" else {}
        return self._redirect("/c?" + render.Q(k=k, au=0, **fv_kw))

    def _sticker_send(self, qs: dict) -> None:
        """点表情包：本地渲染大图 → 上传换 file_info → 以图片消息发出。"""
        k = self._one(qs, "k")
        if not _CONV_RE.match(k):
            return self._redirect("/?" + render.Q())
        fv_kw = {"fv": 1} if self._one(qs, "fv") == "1" else {}
        code = self._one(qs, "e")
        try:
            ch = "".join(chr(int(p, 16)) for p in code.split("-")) if code else ""
        except ValueError:
            ch = ""
        if not ch or not emo.contains(ch):
            return self._redirect("/em?" + render.Q(
                k=k, e="没认出这个表情", **fv_kw))
        px = int(CFG.get("sticker_px") or 128)
        data = emo.render_sticker(ch, px, int(CFG.get("image_quality") or 62) + 10)
        if not data:
            return self._redirect("/em?" + render.Q(
                k=k, e="服务端渲染失败", **fv_kw))
        t0 = int(time.time())            # 同 _send_msg：用开始时刻，别用往返结束时刻
        ok, err = self._deliver_media(k, data)
        if not ok:
            return self._redirect("/em?" + render.Q(
                k=k, e=err or "发送失败", **fv_kw))
        key = media_mod.key_for("sticker:%s:%d" % (ch, px))
        if MEDIA is not None:
            try:
                tmp = MEDIA.path(key).with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(MEDIA.path(key))
                ST.media_register(key, "", "sticker")
                ST.media_mark(key, "ok", px, px)
            except OSError:
                pass
        kind, peer = conv_parts(k)
        ST.put_message({
            "msg_id": "local-%d-%s" % (int(time.time() * 1000), secrets.token_hex(3)),
            "conv": k, "kind": kind, "peer": peer,
            "sender_id": "bot", "sender_name": "我", "is_self": 1,
            "text": "[图片]", "media": key, "ts": sent_ts(t0),
        }, unread_delta=0)
        return self._redirect("/c?" + render.Q(
            k=k, r=int(time.time()) % 100000, **fv_kw))

    # ------------------------------------------------------------ 发送（核心）

    def _deliver_text(self, k: str, text: str, at_openid: str = "") -> tuple[bool, str]:
        """发文本。三级降级：被动回复 → 唤醒（仅 c2c）→ 主动消息。

        实测（2026-11-28，真凭据）：
        - 被动回复：群聊窗口比文档的 5 分钟宽（390 秒前的 msg_id 仍成功）；
        - 唤醒 `is_wakeup`：**私聊可用**，用户发起过一次后 30 天内可周期性发，
          且不消耗主动消息额度 —— 私聊「随时能回」主要靠它；
        - 主动消息：**群侧无权限**（平台原话「主动消息失败, 无权限」），
          私聊侧可用（连发 6 条全成功）。
        所以降级链按会话类型分开，且本地窗口只作提示、**从不拦截**。
        """
        return self._deliver(k, text, None, at_openid=at_openid)

    def _deliver(self, k: str, text: str, data: bytes | None,
                 at_openid: str = "") -> tuple[bool, str]:
        """页面发消息的入口。实现在模块级 deliver()，后台 @ 回复线程也用同一份。"""
        return deliver(k, text, data, at_openid=at_openid)

    def _deliver_media(self, k: str, data: bytes) -> tuple[bool, str]:
        """发图片。与文本走同一套三级降级，只是多了一步上传。"""
        return self._deliver(k, " ", data)

    # ------------------------------------------------------------ 页面

    def _home(self, qs: dict) -> None:
        size = max(1, int(CFG.get("list_size") or 10))
        total = ST.conversation_count()
        pages = max(1, int(math.ceil(total / float(size))))
        try:
            page = max(1, min(pages, int(self._one(qs, "pg", "1") or 1)))
        except ValueError:
            page = 1
        convs = ST.conversations(size, (page - 1) * size,
                                 pin_c2c=bool(CFG.get("pin_c2c", True)))
        for c in convs:
            if not c.get("name"):
                c["name"] = conv_label(c.get("kind") or "", str(c.get("peer") or ""))
        auto_off = self._one(qs, "au") == "0"
        auto_sec = int(CFG.get("auto_refresh_list_sec") or 0)
        refresh = None
        if auto_sec > 0 and not auto_off and page == 1:
            refresh = (auto_sec, "/?" + render.Q(pg=1, r=render.stamp()))
        body = render.home_body(CFG, convs, ST.unread_total(), page, pages,
                                ST.stats(), auto_sec=auto_sec, auto_off=auto_off)
        self._html(200, "home", str(CFG.get("title") or "QQ 机器人"), body,
                   refresh=refresh)

    def _chat(self, qs: dict) -> None:
        k = self._one(qs, "k")
        if not _CONV_RE.match(k):
            return self._notice("会话编号不对。", "会话键形如 u:xxxx 或 g:xxxx。")
        kind, peer = conv_parts(k)
        ST.mark_read(k)
        conv = ST.get_conv(k) or {"conv": k, "kind": kind, "peer": peer,
                                  "name": "", "unread": 0}
        if not conv.get("name"):
            conv["name"] = conv_label(kind, peer)
        size = max(1, int(CFG.get("page_size") or 12))
        total = ST.message_count(k)
        pages = max(1, int(math.ceil(total / float(size))))
        try:
            page = max(1, min(pages, int(self._one(qs, "pg", "1") or 1)))
        except ValueError:
            page = 1
        msgs = ST.messages(k, size, (page - 1) * size)
        for m in msgs:
            keys = [x for x in str(m.get("media") or "").split(",") if x]
            if not keys:
                continue
            pics: list[dict] = []
            for key in keys:
                info = ST.media_get(key) if ST else None
                pic = {"key": key,
                       "kind": str((info or {}).get("kind") or "image"),
                       "ok": 0}
                have = bool(MEDIA and MEDIA.have(key))
                pic["ok"] = 1 if have else 0
                if have:
                    w, h = MEDIA.size(key)
                    if w and h:
                        pic["w"], pic["h"] = w, h
                pics.append(pic)
            m["pics"] = pics
        fav_ids = ST.fav_map([str(m.get("msg_id") or "") for m in msgs])
        for m in msgs:
            m["fav_id"] = fav_ids.get(str(m.get("msg_id") or ""), 0)
        left, win_total = reply_window(k)
        kind_now, _ = conv_parts(k)
        if left > 0:
            window_text = "可回复（剩 %d 分）" % max(1, left // 60)
        elif kind_now == "c2c":
            # 私聊有唤醒通道（30 天），不必等对方再发
            window_text = "可随时回复（唤醒）"
        elif ST.get_last_inbound(k)[0]:
            # 群没有唤醒通道，平台实际窗口比本地估算宽，所以只提示不劝退
            window_text = "预估窗已过，仍可试发"
        else:
            window_text = "对方还没发过消息，只能等 ta 先发"
        auto_off = self._one(qs, "au") == "0"
        fav_on = self._one(qs, "fv") == "1"
        fv_kw = {"fv": 1} if fav_on else {}
        auto_sec = int(CFG.get("auto_refresh_sec") or 0)
        refresh = None
        if auto_sec > 0 and not auto_off and page == 1:
            refresh = (auto_sec, "/c?" + render.Q(
                k=k, pg=1, r=render.stamp(), **fv_kw))
        body = render.chat_body(CFG, conv, msgs, page, pages, total,
                                err=self._one(qs, "e"),
                                info=self._one(qs, "n"),
                                auto_sec=auto_sec, auto_off=auto_off,
                                draft=ST.get_draft(k), window_text=window_text,
                                bots=(ST.bots(k) if (
                                    conv.get("kind") == "group"
                                    and CFG.get("bot_at", True)) else []),
                                fav_on=fav_on)
        self._html(200, "chat", (conv.get("name") or "会话"), body, refresh=refresh)

    def _peers(self, qs: dict) -> None:
        """官方没有通讯录接口，这里列的是「跟机器人说过话」的对象。"""
        which = self._one(qs, "w", "f")
        if which not in ("f", "g"):
            which = "f"
        kind = "group" if which == "g" else "c2c"
        items = ST.peers(kind)
        for it in items:
            if not it.get("name"):
                it["name"] = conv_label(kind, str(it.get("peer") or ""))
            it["peer"] = str(it.get("peer") or "")[-6:]
        size = max(1, int(CFG.get("contact_size") or 18))
        pages = max(1, int(math.ceil(len(items) / float(size))))
        try:
            page = max(1, min(pages, int(self._one(qs, "pg", "1") or 1)))
        except ValueError:
            page = 1
        chunk = items[(page - 1) * size: page * size]
        for it in chunk:
            it["_kind"] = "g" if kind == "group" else "p"
        body = render.peers_body(CFG, which, chunk, page, pages, self._one(qs, "e"))
        self._html(200, "contacts", "已发现的会话", body)

    def _status(self) -> None:
        ping = API.ping()
        body = render.status_body(CFG, ping, ST.stats(),
                                  ws=WS.status() if WS else None,
                                  media=MEDIA.stats() if MEDIA else None)
        self._html(200, "status", "状态", body)

    # ------------------------------------------------------------ POST

    def do_POST(self):                                  # noqa: N802
        try:
            self._route_post()
        except Exception as exc:                        # noqa: BLE001
            sys.stderr.write("[err] POST %s %s\n" % (self.path, exc))
            try:
                self._send(500, '<!DOCTYPE html><html><body>'
                                '<p>提交失败。</p></body></html>')
            except Exception:
                pass

    def _route_post(self) -> None:
        qs, path = self._query()
        form = self._form()
        if path == "/auth":
            got = str(form.get("code") or "").strip()
            if CFG.get("access_code") and secrets.compare_digest(
                    got, str(CFG.get("access_code"))):
                if AUTH_TOKEN:
                    self._add_cookie(COOKIE_AUTH, AUTH_TOKEN)
                return self._redirect("/?" + render.Q())
            return self._redirect("/a?w=1")
        if not self._authed(qs, form):
            return self._redirect("/a")
        if path == "/send":
            return self._send_msg(form)
        return self._notice("没有这个提交入口。", code=404)

    def _send_msg(self, form: dict) -> None:
        k = str(form.get("k") or "")
        if not _CONV_RE.match(k):
            return self._redirect("/?" + render.Q())
        fv_kw = {"fv": 1} if str(form.get("fv") or "") == "1" else {}
        text = compat.clean_text(form.get("text"))[:int(CFG.get("message_limit") or 500)]
        if not text:
            return self._redirect("/c?" + render.Q(k=k, e="消息是空的", **fv_kw))
        # 入库时间用「开始发送」的时刻，不用往返结束后的时刻。
        # 发送最坏要走三级降级、好几次 HTTP（实测 3 秒以上），用结束时刻会把
        # 我这条推到「对方刚回的几条」后面，页面就成了「它先说、我才说」。
        t0 = int(time.time())
        # 「发给谁」：空 = 不 @；bot:<openid> = @ 群里某个机器人（凯伊 / AL_1S）
        target = str(form.get("to") or "").strip()
        at_openid, at_name, shown = "", "", text
        if target.startswith("bot:"):
            at_openid = target[4:]
            # 白名单：只认名册里学到过的 openid。页面参数是用户可改的，
            # 不校验就等于让任何人拿这个 bot 去 @ 任意 openid。
            bot = ST.bot_get(at_openid) if (ST and CFG.get("bot_at", True)) else {}
            if not bot:
                return self._redirect("/c?" + render.Q(
                    k=k, e="这个机器人不在名册里", **fv_kw))
            at_name = bot.get("name") or ("bot" + at_openid[-4:])
            shown = ("@%s %s" % (at_name, text))[:int(CFG.get("message_limit") or 500)]
        ok, err = self._deliver_text(k, text, at_openid=at_openid)
        if not ok:
            return self._redirect("/c?" + render.Q(k=k, e=err, **fv_kw))
        kind, peer = conv_parts(k)
        ST.put_message({
            "msg_id": "local-%d-%s" % (int(time.time() * 1000), secrets.token_hex(3)),
            "conv": k, "kind": kind, "peer": peer,
            "sender_id": "bot", "sender_name": "我", "is_self": 1,
            # 页面要能看出「这条是 @ 了谁才发出去的」，否则回来一堆回复莫名其妙
            "text": compat.hard_wrap(shown), "ts": sent_ts(t0),
        }, unread_delta=0)
        ST.clear_draft(k)
        return self._redirect("/c?" + render.Q(
            k=k, r=int(time.time()) % 100000, **fv_kw))


def make_server(host: str, port: int, cfg: dict, st: Store,
                api: botapi.BotAPI) -> ThreadingHTTPServer:
    init(cfg, st, api)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    return srv


def main() -> int:
    global WS
    ap = argparse.ArgumentParser(description="bot-nokia 功能机 QQ 机器人前端")
    ap.add_argument("--host", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--config", default="")
    ap.add_argument("--no-ws", action="store_true", help="不连 WebSocket（只做页面/发送）")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                    # noqa: BLE001
        pass

    cfg = config.load(args.config or None)
    host = args.host or str(cfg.get("host") or "127.0.0.1")
    port = args.port or int(cfg.get("port") or 8600)
    data_dir = Path(str(cfg.get("data_dir") or "")) if cfg.get("data_dir") else (ROOT / "data")
    st = Store(data_dir / "bot.db")
    api = botapi.BotAPI(cfg)
    srv = make_server(host, port, cfg, st, api)

    if cfg.get("ws_enabled") and not args.no_ws:
        WS = botws.BotWS(api, cfg, on_ws_event)
        WS.start()

    # 群内 @ 回复线程：on_ws_event 只入队，真正发送在这里（两个够用，一次回复秒级）
    if cfg.get("at_reply"):
        for _i in range(2):
            threading.Thread(target=_at_worker, args=(_i,),
                             name="at-%d" % _i, daemon=True).start()

    sys.stderr.write("bot-nokia 已启动： http://%s:%d/\n" % (host, port))
    sys.stderr.write("AppID：%s  接口：%s  页面口令：%s  WebSocket：%s\n" % (
        cfg.get("appid") or "未配置", config.effective_api_base(cfg),
        "开" if cfg.get("access_code") else "关",
        "连" if WS else "关"))
    sys.stderr.write("群内 @ 自动回复：%s\n" % (
        ("开，正文「%s」%s" % (
            cfg.get("at_reply_text") or "在",
            "，@ 回提问者" if cfg.get("at_reply_mention") else ""))
        if cfg.get("at_reply") else "关"))
    if cfg.get("bot_at"):
        _names = "、".join(b.get("name") or b.get("openid", "")[-4:]
                           for b in st.bots()[:8]) or "（空，等 @ 一次自动学）"
        sys.stderr.write("群内 @ 目标机器人：开，名册 %s\n" % _names)
    if MEDIA is not None:
        sys.stderr.write("视频首帧：%s\n" % (
            ("可用（%s）" % Path(MEDIA.ffmpeg).name)
            if getattr(MEDIA, "ffmpeg", "") else "未找到 ffmpeg（视频只显示 [视频] 占位）"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if WS:
            WS.stop()
        srv.shutdown()
        srv.server_close()
        st.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
