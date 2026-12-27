#!/usr/bin/env python3
"""bot-nokia 离线自检。

设计原则（沿用 qq-nokia 的教训）
------------------------------
1. **不用真凭据、不联网**：mock 同时提供 HTTP API 与一个真的 WebSocket 服务端，
   所以 botws 的握手/掩码/心跳/事件分发全部能在离线状态下跑到。
2. **每个断言都验"边界"**：不只测正常路径，错误码、超窗口、重复 seq、
   去重、坏 JSON 全部要覆盖。
3. 临时目录放在系统 TEMP（那里允许真删），不污染项目 data/。

    python tools/selftest.py [-v]
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(HERE))

import app                                            # noqa: E402
import botapi                                         # noqa: E402
import botws                                          # noqa: E402
import compat                                         # noqa: E402
import config                                         # noqa: E402
import events                                         # noqa: E402
import media as media_mod                             # noqa: E402
import mock_bot                                       # noqa: E402
import render                                         # noqa: E402
from operamini_probe import OPERA_MINI_UA, audit       # noqa: E402
from store import Store                               # noqa: E402

VERBOSE = "-v" in sys.argv
RESULTS: list[tuple[bool, str, str]] = []
PAGES: list[tuple[str, bytes]] = []


def ok(name: str) -> None:
    RESULTS.append((True, name, ""))
    print("  [ok  ] %s" % name)


def bad(name: str, detail: str = "") -> None:
    RESULTS.append((False, name, detail))
    print("  [失败] %s  %s" % (name, detail))


def check(name: str, cond, detail: str = "") -> bool:
    if cond:
        ok(name)
    else:
        bad(name, detail)
    return bool(cond)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def request(method: str, url: str, data=None, ctype: str = "",
            timeout: float = 15.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    headers = {"User-Agent": OPERA_MINI_UA,
               "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    body = None
    if data is not None:
        body = data if isinstance(data, bytes) else str(data).encode()
        headers["Content-Type"] = ctype or "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except Exception as exc:                              # noqa: BLE001
        return -1, {}, (type(exc).__name__ + ": " + str(exc)).encode()


def form(**kw) -> str:
    return urllib.parse.urlencode(kw)


def txt(body: bytes) -> str:
    return body.decode("utf-8", "replace")


def audit_page(label: str, body: bytes, budget: int) -> None:
    """体积 + Opera Mini 禁用清单 + 裸 & + 无 JS。"""
    PAGES.append((label, body))
    html = txt(body)
    check("%s · 体积 < %dKB" % (label, budget // 1024),
          len(body) < budget, "%d 字节" % len(body))
    violations = [f for f in audit(html) if f[0] == "违规"]
    check("%s · Opera Mini 0 违规" % label, not violations,
          "; ".join("%s(第%d行)" % (f[1], f[2]) for f in violations))
    check("%s · 无 script" % label, "<script" not in html.lower())
    check("%s · CSS 内联 234px" % label,
          "width:234px" in html and "<style>" in html)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="botnokia-selftest-"))
    print("=" * 66)
    print("bot-nokia 离线自检")
    print("=" * 66)
    print("临时目录：%s" % tmp)

    # ---------------- mock：HTTP + WS
    state = mock_bot.MockState()
    ws_srv = mock_bot.make_ws_server(0, state)
    ws_port = ws_srv.server_address[1]
    http_srv = mock_bot.make_server(0, state)
    http_srv.ws_port = ws_port                             # type: ignore[attr-defined]
    http_port = http_srv.server_address[1]
    mock_bot.serve_in_thread(ws_srv)
    mock_bot.serve_in_thread(http_srv)
    BASE_API = "http://127.0.0.1:%d" % http_port

    cfg = config.load()
    cfg.update({
        "appid": mock_bot.APPID,
        "secret": mock_bot.SECRET,
        "api_base": BASE_API,
        "api_base_fallback": BASE_API,
        "token_url": BASE_API + "/app/getAppAccessToken",
        "access_code": "selftest-code-9527",
        "intents": 33554432,
        "ws_enabled": True,
        "api_timeout": 5,
        "data_dir": str(tmp),
        "page_size": 12,
        "list_size": 10,
        "message_limit": 500,
        "max_page_bytes": 15360,
        "reply_window_group": 300,
        "reply_window_c2c": 3600,
        "emoji_px": 20,
        "emoji_per_msg": 8,
        "emoji_per_page": 32,
        "images_per_page": 6,
        "sticker_px": 128,
        "auto_refresh_sec": 45,
        "auto_refresh_list_sec": 60,
    })
    st = Store(tmp / "bot.db")
    api = botapi.BotAPI(cfg)
    srv = app.make_server("127.0.0.1", 0, cfg, st, api)
    port = srv.server_address[1]
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.15)

    BASE = "http://127.0.0.1:%d" % port
    CODE = cfg["access_code"]
    TOKEN = app.AUTH_TOKEN
    Q = "?t=" + TOKEN

    # ============================================================ A 凭据
    print("\n[A] 凭据与配置")
    tok = api.token()
    check("取到 access_token", tok == mock_bot.TOKEN, tok[:12])
    check("token 有缓存（第二次不再请求）",
          api.token() == tok and state.api_calls.count(
              "POST /app/getAppAccessToken") == 1,
          str(state.api_calls))
    bad_cfg = dict(cfg, secret="wrong-secret")
    bad_api = botapi.BotAPI(bad_cfg)
    check("错误 secret → 返回可读中文",
          bad_api.token() == "" and "AppID" in bad_api.last_error,
          bad_api.last_error)
    check("错误 secret 不会被误判成功（平台用 200 返回错误体）",
          bad_api.token() == "")
    check("has_credentials 正确", config.has_credentials(cfg)
          and not config.has_credentials(dict(cfg, secret="")))

    # ============================================================ B HTTP API
    print("\n[B] 发送与媒体")
    ok1, mid1, err1 = api.send_text("c2c", "USER_A", "主动消息")
    check("主动消息发送成功", ok1 and mid1.startswith("MSG"), err1)
    check("主动消息不带 msg_id",
          "msg_id" not in state.sent[-1]["params"], str(state.sent[-1]["params"]))
    ok2, mid2, err2 = api.send_text("group", "GROUP_A", "被动回复",
                                    msg_id="IN_MSG_1", msg_seq=3)
    check("被动回复带 msg_id 与 msg_seq",
          ok2 and state.sent[-1]["params"].get("msg_id") == "IN_MSG_1"
          and state.sent[-1]["params"].get("msg_seq") == 3,
          str(state.sent[-1]["params"]))
    check("单聊与群聊路径不同",
          "/v2/users/" in state.sent[-2]["path"]
          and "/v2/groups/" in state.sent[-1]["path"],
          state.sent[-1]["path"])
    ok3, info, err3 = api.upload_media("c2c", "USER_A", b"\xff\xd8" + b"x" * 100)
    check("上传媒体换到 file_info", ok3 and info.startswith("FILEINFO"), err3)
    check("上传用 base64 file_data",
          "file_data" in state.uploads[-1] and state.uploads[-1].get("file_type") == 1)
    ok4, _mid4, err4 = api.send_media("c2c", "USER_A", info, msg_id="IN_MSG_2", msg_seq=1)
    check("媒体以 msg_type=7 发出",
          ok4 and state.sent[-1]["params"].get("msg_type") == 7, err4)
    check("媒体消息带 media.file_info",
          (state.sent[-1]["params"].get("media") or {}).get("file_info") == info)

    state.mode["send_fail"] = True
    ok5, _m, err5 = api.send_text("c2c", "USER_A", "x")
    check("超窗口错误翻成中文", not ok5 and "时间窗" in err5, err5)
    state.mode.clear()                                   # 必须清干净，否则下一个用例被它盖住
    state.mode["dup_seq"] = True
    ok6, _m, err6 = api.send_text("c2c", "USER_A", "x", msg_id="A", msg_seq=1)
    check("重复 seq 错误翻成中文", not ok6 and "重复" in err6, err6)
    state.mode.clear()

    # 100017 是歧义码：同一 code 既是"机器人不存在"也是"频率限制"（实测 2026-11-28）。
    # 只按 code 查表会把限流误报成"机器人被下架"，排障方向会彻底跑偏。
    check("限流不被误报成机器人下架",
          botapi._err_text(100017, "接口调用超过频率限制", 40023001) == "调用太频繁，请稍后重试",
          botapi._err_text(100017, "接口调用超过频率限制", 40023001))
    check("真·机器人不存在仍给中文",
          "不存在" in botapi._err_text(100017, "机器人不存在或被下架", None),
          botapi._err_text(100017, "机器人不存在或被下架", None))
    check("英文 message 回落中文码表",
          botapi._err_text(100016, "invalid appid or secret", None) == "AppID 或 Secret 不对",
          botapi._err_text(100016, "invalid appid or secret", None))

    # ============================================================ C WS
    print("\n[C] WebSocket（自实现 RFC6455）")
    got: list[tuple[str, dict]] = []
    ws = botws.BotWS(api, cfg, lambda n, d: got.append((n, d)))
    ws.start()
    deadline = time.time() + 15
    while time.time() < deadline and not (ws.connected and state.ws_identify):
        time.sleep(0.1)
    check("WS 已连接并就绪", ws.connected, ws.last_error)
    check("发过 Identify", bool(state.ws_identify), str(state.ws_identify)[:80])
    if state.ws_identify:
        ident = state.ws_identify[-1]
        check("Identify token 前缀是 QQBot ",
              str(ident.get("token") or "").startswith("QQBot "),
              str(ident.get("token"))[:20])
        check("Identify intents 正确", ident.get("intents") == 33554432,
              str(ident.get("intents")))
        check("Identify 带 shard", ident.get("shard") == [0, 1])
    check("收到 READY 并记录了 session", bool(ws._session_id), ws._session_id)

    # 心跳必须在 READY 之后真正发出（旧 bug：线程创建即退出，一个心跳都没发，
    # 真机上表现为"连上 60 秒后必掉线"，而离线自检当时完全看不出来）
    deadline = time.time() + 6
    while time.time() < deadline and not state.ws_beats:
        time.sleep(0.1)
    check("READY 后发出心跳（op=1）", bool(state.ws_beats), "心跳数=%d" % len(state.ws_beats))
    check("心跳后连接仍存活", ws.connected and ws.connect_count == 1,
          "conns=%d err=%s" % (ws.connect_count, ws.last_error))

    # 主动推事件（走真实 WS 帧）
    pushed = False
    for _ in range(50):
        if state.ws_clients:
            pushed = state.ws_clients[0].push(
                "C2C_MESSAGE_CREATE",
                mock_bot.event("EVT1", "来自 ws 的消息", user="USER_WS_1"), seq=9)
            break
        time.sleep(0.1)
    check("mock 成功推送事件", pushed)
    deadline = time.time() + 8
    while time.time() < deadline and not got:
        time.sleep(0.1)
    check("botws 收到并分发事件", any(n == "C2C_MESSAGE_CREATE" for n, _ in got),
          str([n for n, _ in got]))
    if got:
        d = got[0][1]
        check("事件体完整（id/content/author）",
              d.get("id") and d.get("content") and d.get("author"))
    check("事件计数 > 0", ws.status()["events"] > 0)
    ws.stop()

    # 帧编解码边界：超长 payload（>125）必须走 126 长度分支
    big = "x" * 300
    ok_big = False
    try:
        ws2 = botws.BotWS(api, cfg, lambda n, d: None)
        ws2.start()
        for _ in range(100):
            if ws2.connected:
                break
            time.sleep(0.1)
        if ws2.connected and state.ws_clients:
            ok_big = state.ws_clients[0].push(
                "C2C_MESSAGE_CREATE", mock_bot.event("EVT2", big), seq=10)
        time.sleep(0.4)
        ws2.stop()
    except Exception:                                     # noqa: BLE001
        ok_big = False
    check("超长帧（>125 字节）能正常收发", ok_big)

    # ============================================================ D 事件解析
    print("\n[D] 事件解析")
    ev = mock_bot.event("M1", "<@!abc> 你好😀", user="U1")
    m = events.parse_event("C2C_MESSAGE_CREATE", ev)
    check("单聊事件 → u: 会话", m and m["conv"] == "u:U1", m and m["conv"])
    check("剥掉 @ 标记", m and "<@" not in m["text"] and "你好" in m["text"], m["text"])
    check("保留 emoji 字符", m and "😀" in m["text"])
    ev_g = mock_bot.event("M2", "群消息", group="G1", user="MB1", nickname="张三")
    mg = events.parse_event("GROUP_AT_MESSAGE_CREATE", ev_g)
    check("群事件 → g: 会话与发言人", mg and mg["conv"] == "g:G1"
          and mg["sender_name"] == "张三")
    check("群消息无群名（官方不给）", mg and mg["conv_name"] == "")
    ev_img = mock_bot.event("M3", "", user="U1", attachments=[
        {"content_type": "image/png", "url": "https://x/a.png"}])
    mi = events.parse_event("C2C_MESSAGE_CREATE", ev_img)
    check("图片附件被识别", mi and len(mi["images"]) == 1 and mi["text"] == "[图片]")
    ev_v = mock_bot.event("M4", "", user="U1", attachments=[
        {"content_type": "voice/silk", "url": "https://x/a.silk"}])
    mv = events.parse_event("C2C_MESSAGE_CREATE", ev_v)
    check("语音降级成占位", mv and "[语音]" in mv["text"], mv and mv["text"])
    check("忽略非消息事件",
          events.parse_event("GROUP_ADD_ROBOT", {"group_openid": "G1"}) is None)
    check("缺 id 返回 None",
          events.parse_event("C2C_MESSAGE_CREATE", {"content": "x"}) is None)
    check("时间戳 ISO8601 解析",
          abs(events.parse_ts("2026-11-28T10:00:00+08:00") - 1795831200) < 1,
          str(events.parse_ts("2026-11-28T10:00:00+08:00")))
    check("时间戳毫秒转秒",
          events.parse_ts(1795831200123) == 1795831200)
    check("群 @ 事件名判定",
          events.parse_event("GROUP_MESSAGE_CREATE",
                             mock_bot.event("M5", "x", group="G2")) is not None)

    # ============================================================ E 存储
    print("\n[E] 存储与去重")
    base = st.message_count()
    m_in = events.parse_event("C2C_MESSAGE_CREATE",
                              mock_bot.event("DUP1", "第一条", user="U9"))
    check("入库新消息", app.ingest(m_in) is True)
    check("重复投递被去重", app.ingest(
        events.parse_event("C2C_MESSAGE_CREATE",
                           mock_bot.event("DUP1", "第一条", user="U9"))) is False)
    check("消息数只 +1", st.message_count() == base + 1,
          "%d → %d" % (base, st.message_count()))
    mid_l, ts_l = st.get_last_inbound("u:U9")
    check("记住被动回复用的 msg_id", mid_l == "DUP1", mid_l)
    check("seq 递增且不重复", (st.next_seq("u:U9", "DUP1"), st.next_seq("u:U9", "DUP1")) == (1, 2))
    check("peers 能反推已发现对象",
          any(p["peer"] == "U9" for p in st.peers("c2c")))
    check("未读计数正确", st.unread_total() >= 1)

    # ============================================================ E2 事件归档
    print("\n[E2] 事件归档")
    cfg["event_archive"] = True
    app._ARCH_SWEPT[0] = time.time()          # 压住自动清理，免得干扰行数断言
    arch = tmp / ("events-%s.jsonl" % time.strftime("%Y%m%d"))
    try:
        if arch.exists():
            arch.unlink()
    except OSError:
        pass
    app._archive_event("C2C_MESSAGE_CREATE",
                       mock_bot.event("ARCH1", "归档测试", user="U9"))
    check("归档文件已生成", arch.is_file())
    lines = ([x for x in arch.read_text(encoding="utf-8").splitlines() if x.strip()]
             if arch.is_file() else [])
    rec = json.loads(lines[0]) if lines else {}
    check("归档记录可被 json 解析且带事件名",
          rec.get("t") == "C2C_MESSAGE_CREATE" and "d" in rec, str(rec)[:80])
    app._archive_event("GROUP_MESSAGE_CREATE",
                       mock_bot.event("ARCH2", "第二条", group="G1"))
    n2 = len([x for x in arch.read_text(encoding="utf-8").splitlines() if x.strip()])
    check("归档是追加不是覆盖", n2 == 2, "行数 %d" % n2)
    # 超长事件不能把盘写爆，截断后仍要能被解析出来
    app._archive_event("C2C_MESSAGE_CREATE", {"blob": "x" * 80000})
    tail_line = [x for x in arch.read_text(encoding="utf-8").splitlines() if x.strip()][-1]
    try:
        trunc_ok = json.loads(tail_line).get("d", {}).get("_truncated") is True
    except ValueError:
        trunc_ok = False
    check("超长事件被截断且仍可解析", trunc_ok, tail_line[:60])
    # 开关关掉时一条都不写
    before = len(arch.read_text(encoding="utf-8").splitlines())
    cfg["event_archive"] = False
    app._archive_event("C2C_MESSAGE_CREATE", {"x": 1})
    after = len(arch.read_text(encoding="utf-8").splitlines())
    check("event_archive=false 时不写盘", before == after, "%d → %d" % (before, after))
    cfg["event_archive"] = True
    # 过期清理：旧文件删、当天的留
    old = tmp / "events-20000101.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    past = time.time() - 30 * 86400
    os.utime(old, (past, past))
    app._sweep_archive()
    check("超过保留期的归档被清理", not old.exists())
    check("当天的归档不会被误删", arch.exists())

    # ============================================================ D2 群内 @
    print("\n[D2] 群内 @ 判定与自动回复")
    # 判据只能用 mentions.is_you（2026-12-11 真群实测：全量模式下 @ 机器人也走
    # GROUP_MESSAGE_CREATE，content 里的 <@openid> 会被 QQ 改写成 [@名字]，正则必漏）
    BOT_ID = "BOT_OPENID_SELF_0001"        # 假值：真实 openid 绝不入库/入文档
    OTHER_BOT = "BOT_OPENID_OTHER_0002"
    at_room = mock_bot.event(
        "ATG1", "<@%s> 你好" % BOT_ID, group="G_AT", user="U_AT", nickname="阿肯",
        mentions=[mock_bot.mention(BOT_ID, "Kenny_bot", is_you=True, bot=True)])
    m = events.parse_event("GROUP_MESSAGE_CREATE", at_room)
    check("@ 机器人 → at_me=1", m and m.get("at_me") == 1,
          str(m and m.get("at_me")))
    check("@ 时 content 里的标记被剥离", m and "<@" not in m["text"],
          m and m["text"])
    check("at_list 带 is_you 与 scope",
          bool(m) and m["at_list"][0]["is_you"] is True
          and m["at_list"][0]["scope"] == "single")

    other = mock_bot.event(
        "ATG2", "<@%s> 1" % OTHER_BOT, group="G_AT", user="U_AT",
        mentions=[mock_bot.mention(OTHER_BOT, "凯伊", is_you=False, bot=True)])
    m2 = events.parse_event("GROUP_MESSAGE_CREATE", other)
    check("@ 其他机器人 → at_me=0（不误触发）", m2 and m2.get("at_me") == 0)

    m3 = events.parse_event("GROUP_MESSAGE_CREATE",
                            mock_bot.event("ATG3", "随便说句话",
                                           group="G_AT", user="U_AT"))
    check("普通群消息 → at_me=0", m3 and m3.get("at_me") == 0)

    # 未开全量模式的群才推 GROUP_AT，此时 content 已剥离 @，只能靠事件名
    m4 = events.parse_event("GROUP_AT_MESSAGE_CREATE",
                            mock_bot.event("ATG4", "hi", group="G_AT", user="U_AT"))
    check("GROUP_AT 事件 → at_me=1（兼容分支）", m4 and m4.get("at_me") == 1)

    m5 = events.parse_event("C2C_MESSAGE_CREATE",
                            mock_bot.event("ATG5", "私聊", user="U_C"))
    check("私聊不判 at", m5 and m5.get("at_me") == 0)

    m6 = events.parse_event("GROUP_MESSAGE_CREATE",
                            mock_bot.event("ATG6", "我是另一个bot", group="G_AT",
                                           user="U_K", nickname="凯伊", bot=True))
    check("author.bot=True 被标记且不过滤",
          bool(m6) and m6.get("bot_sender") == 1 and m6["sender_name"] == "凯伊",
          str(m6 and (m6.get("bot_sender"), m6.get("sender_name"))))

    # ---- 发送层：带 at 必须走 markdown（msg_type=2），否则 @ 标签只是纯文本
    state.sent.clear()
    api.send_text("group", "G_AT", "在", msg_id="MID1", msg_seq=1,
                  at_openid=BOT_ID)
    got = state.sent[-1]["params"] if state.sent else {}
    check("带 at → msg_type=2", got.get("msg_type") == 2, str(got)[:90])
    # 实测坑：`content` + msg_type=2 会被平台回「无效 markdown content」，
    # 正文必须放在 markdown.content 里。这条断言就是钉死这个格式。
    check("带 at → 正文放 markdown.content（不是 content）",
          ('<qqbot-at-user id="%s" />' % BOT_ID) in str(got.get("markdown"))
          and "content" not in got,
          str(got)[:120])

    state.sent.clear()
    api.send_text("group", "G_AT", "普通", msg_id="MID2", msg_seq=1)
    got2 = state.sent[-1]["params"] if state.sent else {}
    check("不带 at → 仍是 msg_type=0（无回归）", got2.get("msg_type") == 0,
          str(got2)[:60])

    # ---- 触发层：入队 + 双推去重 + 总开关
    def _drain() -> None:
        while not app._AT_Q.empty():
            app._AT_Q.get_nowait()
            app._AT_Q.task_done()

    cfg["at_reply"] = True
    _drain()
    app.on_ws_event("GROUP_MESSAGE_CREATE", at_room)
    check("@ 命中 → 入队", app._AT_Q.qsize() == 1, "队列 %d" % app._AT_Q.qsize())
    app.on_ws_event("GROUP_MESSAGE_CREATE", at_room)      # 同 msg_id 重复推送
    check("同一 msg_id 双推 → 不重复入队", app._AT_Q.qsize() == 1,
          "队列 %d" % app._AT_Q.qsize())
    _drain()
    cfg["at_reply"] = False
    app.on_ws_event("GROUP_MESSAGE_CREATE", mock_bot.event(
        "ATG7", "<@%s> x" % BOT_ID, group="G_AT", user="U_AT",
        mentions=[mock_bot.mention(BOT_ID, "b", is_you=True, bot=True)]))
    check("at_reply=false → 不入队", app._AT_Q.qsize() == 0)
    cfg["at_reply"] = True

    # ---- 回复层：markdown 清洗 + 冷却
    check("markdown 特殊字符被清洗",
          app._md_safe("#标题 *粗* `code` [x](y)") == "标题 粗 code x y",
          repr(app._md_safe("#标题 *粗* `code` [x](y)")))
    cfg["at_reply_cooldown"] = 3
    app._AT_LAST.clear()
    state.sent.clear()
    app.at_reply({"conv": "g:G_AT", "sender_id": "U_AT", "sender_name": "阿肯"})
    n_first = len(state.sent)
    # 用哪条入站 msg_id 不重要（这里 last_inbound 已被后面 ATG7 顶替），
    # 要断言的是「确实走了被动通道」而不是退化成主动消息。
    check("被 @ 后确实发出（走被动通道）",
          n_first >= 1 and bool(state.sent[-1]["params"].get("msg_id")),
          "发送 %d 次，msg_id=%s" % (
              n_first,
              (state.sent[-1]["params"].get("msg_id") if state.sent else "")))
    app.at_reply({"conv": "g:G_AT", "sender_id": "U_AT", "sender_name": "阿肯"})
    check("冷却期内第二次不再发送", len(state.sent) == n_first,
          "%d → %d" % (n_first, len(state.sent)))
    last = state.sent[-1]["params"] if state.sent else {}
    check("回复正文是配置的文本", "在" in str(last.get("markdown")),
          str(last.get("markdown"))[:60])
    check("回复里 @ 回提问者",
          ('<qqbot-at-user id="U_AT" />' in str(last.get("markdown"))
           and last.get("msg_type") == 2),
          str(last)[:110])
    cfg["at_reply_cooldown"] = 0
    app._AT_LAST.clear()

    # ============================================================ D3 @ 其它机器人
    print("\n[D3] 群里 @ 目标机器人（凯伊 / AL_1S）")
    # 名册只能从真实 mentions 里学：is_you=False 且 bot=True 那一项。
    # 这样 openid 既不进配置也不进仓库，新机器人 @ 一次就认得了。
    AL = "BOT_OPENID_AL1S_0003"
    BOT_G = "g:G2"
    room = mock_bot.event(
        "ATG_B1", "<@%s> /今日运势" % AL, group="G2", user="U9", nickname="阿肯",
        mentions=[mock_bot.mention(AL, "AL_1S", is_you=False, bot=True)])
    mb = events.parse_event("GROUP_MESSAGE_CREATE", room)
    check("@ 别的 bot → at_bots 记到 openid 与名字",
          bool(mb) and len(mb.get("at_bots") or []) == 1
          and mb["at_bots"][0]["openid"] == AL
          and mb["at_bots"][0]["name"] == "AL_1S",
          str(mb and mb.get("at_bots")))
    check("@ 别的 bot 自己不算被 @", bool(mb) and mb.get("at_me") == 0)

    app.ingest(mb)
    got_bots = st.bots(BOT_G)
    check("入库后自动写进名册",
          any(b["openid"] == AL for b in got_bots), str(got_bots)[:120])
    check("名册能按 openid 反查名字", st.bot_get(AL).get("name") == "AL_1S",
          str(st.bot_get(AL)))
    check("陌生 openid 不在名册（用于白名单）", st.bot_get("NOT_A_BOT_XXXX") == {})

    # markdown 图片：AL_1S 用 ![img](url) 回图，图不在 attachments 里
    md_img = events.parse_event("GROUP_MESSAGE_CREATE", mock_bot.event(
        "ATG_B2", "![img #133px #200px](https://example.invalid/a.jpg) 结尾",
        group="G2", user="AL", nickname="AL_1S", bot=True))
    check("markdown 图片被抽成图片附件",
          bool(md_img) and len(md_img["images"]) == 1
          and md_img["images"][0]["url"].endswith("a.jpg"),
          str(md_img and md_img["images"]))
    check("正文里不再留 ![img](...) 原文",
          "![" not in str(md_img and md_img["text"]),
          str(md_img and md_img["text"])[:80])
    _md = render.md_plain("***标题***\n```html\nx\n```\n> 引用")
    check("markdown 加粗/围栏/引用被降级成纯文本",
          _md == "标题\nx\n引用", repr(_md))

    # 页面：群会话要出现「@ 目标」选择框，且选项来自名册
    s, h, b = request("GET", BASE + "/c" + Q + "&k=" + BOT_G + "&au=0")
    check("群会话页出现 @ 目标选择框", '<select name="to"' in txt(b),
          txt(b)[:160])
    check("选择框里是名册里的机器人",
          ("bot:%s" % AL) in txt(b) and "AL_1S" in txt(b), txt(b)[:160])
    s, h, b = request("GET", BASE + "/c" + Q + "&k=u:U9&au=0")
    check("私聊页不出现 @ 目标选择框", '<select name="to"' not in txt(b),
          txt(b)[:160])

    # 发送：选了目标 → 消息必须走 markdown（msg_type=2）并带 @ 标签
    st.set_last_inbound(BOT_G, "DUPG", int(time.time()))
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q,
                      form(k=BOT_G, text="/今日运势", to="bot:" + AL))
    check("选了 @ 目标 → 302 且不报错",
          s == 302 and "e=" not in h.get("Location", ""),
          h.get("Location", "")[:80])
    sent = state.sent[-1]["params"] if len(state.sent) > before else {}
    check("发给机器人 → msg_type=2（markdown）", sent.get("msg_type") == 2,
          str(sent)[:90])
    check("发给机器人 → markdown.content 带 qqbot-at-user 标签",
          ('<qqbot-at-user id="%s" />' % AL) in str(sent.get("markdown")),
          str(sent)[:130])
    check("发给机器人 → 正文原样保留（/命令不能被清洗掉）",
          "/今日运势" in str(sent.get("markdown")), str(sent)[:130])
    check("自己发的这条在页面上标明 @ 了谁",
          any(m["is_self"] and m["text"].startswith("@AL_1S")
              for m in st.messages(BOT_G, 10)),
          str([m["text"][:20] for m in st.messages(BOT_G, 5)]))

    # 白名单：页面参数是用户可改的，陌生 openid 一律拒绝
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q,
                      form(k=BOT_G, text="x", to="bot:FAKE_OPENID_9999"))
    loc = urllib.parse.unquote(h.get("Location", ""))
    check("陌生 openid → 拒绝并提示", s == 302 and "名册" in loc, loc[:90])
    check("陌生 openid → 一条都没发出去", len(state.sent) == before,
          "%d → %d" % (before, len(state.sent)))

    # 总开关：关掉后选择框和 @ 能力一起消失
    cfg["bot_at"] = False
    s, h, b = request("GET", BASE + "/c" + Q + "&k=" + BOT_G + "&au=0")
    check("bot_at=false → 不出现 @ 目标选择框", '<select name="to"' not in txt(b),
          txt(b)[:120])
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q,
                      form(k=BOT_G, text="关了就普通发", to="bot:" + AL))
    loc = urllib.parse.unquote(h.get("Location", ""))
    # 关掉开关后连伪造的 to=bot: 也不许放行 —— 否则等于留了个后门
    check("bot_at=false → 伪造 @ 请求被拒且没发出去",
          len(state.sent) == before and "名册" in loc,
          "%d → %d  %s" % (before, len(state.sent), loc[:70]))
    cfg["bot_at"] = True

    # ============================================================ H 聊天记录与视频
    print("\n[H] 合并转发聊天记录与视频首帧")
    # 官方把合并转发渲染成模板文本放在 msg_elements[].content（实测格式）：
    # === 消息 N === / [消息内容] / [发送者] / [附件1] … URL:…
    FWD_TPL = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n[消息内容] 你好\n[发送者] 甲\n"
        "[附件1] 类型:图片 文件名:a.jpg 尺寸:100x100 大小:10KB "
        "URL:https://example.invalid/a.jpg\n\n"
        "=== 消息 2 ===\n[消息内容] 在的\n[发送者] 乙"
    )
    ev_fwd = mock_bot.event(
        "FWD1", "", group="G_FWD", user="U_F", nickname="阿肯",
        message_type=102, msg_elements=[{"message_type": 102, "content": FWD_TPL}])
    mf = events.parse_event("GROUP_MESSAGE_CREATE", ev_fwd,
                            text_limit=500, forward_limit=1200)
    check("合并转发（102）模板正文被取出",
          bool(mf) and "=== 消息 1 ===" in mf["text"]
          and "你好" in mf["text"] and "在的" in mf["text"],
          str(mf and mf["text"])[:100])
    check("聊天记录里的图片从模板行抽成附件",
          bool(mf) and len(mf["images"]) == 1
          and mf["images"][0]["url"] == "https://example.invalid/a.jpg",
          str(mf and mf["images"]))
    check("聊天记录里长附件 URL 不进正文",
          bool(mf) and "example.invalid/a.jpg" not in mf["text"],
          str(mf and mf["text"])[:120])

    # 实测 2026-12-18 真事件：聊天记录（102）的模板直接放在 content 里，
    # **没有 msg_elements**；一条转发里含两张图片，模板行之间有空行。
    REAL_TPL = (
        "[Kenny的聊天记录]\n"
        "=== 消息 1 ===\n[发送者] Kenny\n"
        "[附件1] 类型:图片 文件名:a.png 尺寸:900x1200 大小:234.2KB "
        "URL:https://example.invalid/1.png\n\n"
        "=== 消息 2 ===\n[发送者] Kenny\n"
        "[附件1] 类型:图片 文件名:b.png 尺寸:1220x1732 大小:133.2KB "
        "URL:https://example.invalid/2.png\n"
    )
    ev_real = mock_bot.event(
        "FWDREAL", REAL_TPL, group="G_MULTI", user="U_F", nickname="Kenny",
        message_type=102)
    mr = events.parse_event("GROUP_MESSAGE_CREATE", ev_real,
                            text_limit=500, forward_limit=1200)
    check("聊天记录模板直接在 content 时也能解析（无 msg_elements）",
          bool(mr) and "=== 消息 1 ===" in mr["text"]
          and "=== 消息 2 ===" in mr["text"]
          and "[附件1]" not in mr["text"],
          str(mr and mr["text"])[:160])
    check("聊天记录里多张图片全部抽成附件（不只剩第一张）",
          bool(mr) and len(mr["images"]) == 2
          and [i["url"] for i in mr["images"]] ==
          ["https://example.invalid/1.png", "https://example.invalid/2.png"],
          str(mr and mr["images"]))
    check("聊天记录模板抽掉 URL 后不残留空行",
          bool(mr) and "\n\n" not in mr["text"]
          and "example.invalid" not in mr["text"],
          repr(mr and mr["text"])[:160])

    long_tpl = "=== 消息 1 ===\n[消息内容] " + ("长" * 700) + "\n[发送者] 甲"
    ev_long = mock_bot.event(
        "FWD2", "", group="G_FWD", user="U_F", message_type=102,
        msg_elements=[{"message_type": 102, "content": long_tpl}])
    ml = events.parse_event("GROUP_MESSAGE_CREATE", ev_long,
                            text_limit=500, forward_limit=1200)
    check("聊天记录按 forward_limit 放宽，不被 500 字截断",
          bool(ml) and len(ml["text"]) > 500 and "…" not in ml["text"][-2:],
          "len=%d" % len(ml["text"] if ml else ""))

    ev_nest = mock_bot.event(
        "FWD3", "", group="G_FWD", user="U_F", message_type=102,
        msg_elements=[{"message_type": 102, "content": "外层标题",
                       "msg_elements": [{"message_type": 102,
                                         "content": "内层正文"}]}])
    mn = events.parse_event("GROUP_MESSAGE_CREATE", ev_nest,
                            text_limit=500, forward_limit=1200)
    check("嵌套聊天记录（msg_elements 递归）能展开",
          bool(mn) and "外层标题" in mn["text"] and "内层正文" in mn["text"],
          str(mn and mn["text"])[:100])

    ev_quote = mock_bot.event(
        "QUOTE1", "好像破产了", group="G_FWD", user="U_F", message_type=103,
        msg_elements=[{"message_type": 103, "content": "被引用的原话"}])
    mq = events.parse_event("GROUP_MESSAGE_CREATE", ev_quote,
                            text_limit=500, forward_limit=1200)
    check("引用消息（103）正文与被引用内容都保留",
          bool(mq) and "好像破产了" in mq["text"]
          and "被引用的原话" in mq["text"] and "[引用]" in mq["text"],
          str(mq and mq["text"])[:100])

    ev_vid = mock_bot.event(
        "VID1", "", user="U_VID",
        attachments=[{"content_type": "video/mp4", "filename": "a.mp4",
                      "url": "https://example.invalid/v.mp4"}])
    mv = events.parse_event("C2C_MESSAGE_CREATE", ev_vid)
    check("视频附件识别为 video 且正文留 [视频]",
          bool(mv) and len(mv["videos"]) == 1 and "[视频]" in mv["text"]
          and len(mv["media_items"]) == 1,
          str(mv and (mv["text"], mv["videos"])))
    ev_vidc = mock_bot.event(
        "VID2", "", user="U_VID",
        attachments=[{"content_type": "video/mp4",
                      "url": "https://example.invalid/v2.mp4",
                      "cover": "https://example.invalid/c.jpg"}])
    mvc = events.parse_event("C2C_MESSAGE_CREATE", ev_vidc)
    check("视频自带封面字段时记录 thumb（优先于抽帧）",
          bool(mvc) and mvc["videos"][0].get("thumb")
          == "https://example.invalid/c.jpg",
          str(mvc and mvc["videos"]))

    M = app.MEDIA
    FF = M.ffmpeg if M else ""
    if FF and M:
        check("自动探测到 ffmpeg", bool(FF), FF)
        vpath = tmp / "selftest.mp4"
        gen = subprocess.run(
            [FF, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-f", "lavfi", "-i", "color=c=red:s=64x64:d=0.3",
             "-pix_fmt", "yuv420p", "-c:v", "libx264", "-movflags",
             "+faststart", str(vpath)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        raw_v = vpath.read_bytes() if vpath.is_file() else b""
        ok_f, frame, err_f = M._frame_from_video_bytes(raw_v, "selftestvid")
        ok_b, jpg, w_v, h_v, err_b = (M.build(frame) if ok_f else
                                      (False, b"", 0, 0, err_f))
        check("ffmpeg 从 mp4 抽出第一帧并缩成 JPEG",
              gen.returncode == 0 and ok_f and ok_b
              and jpg[:2] == b"\xff\xd8" and 0 < w_v <= cfg["image_max_width"],
              "gen=%s frame=%s build=%s %dx%d %s" % (
                  gen.returncode, ok_f, ok_b, w_v, h_v,
                  (err_f or err_b)[:60]))
    else:
        ok("本机无 ffmpeg：跳过实际解码（视频降级为占位）")

    m_no = media_mod.Media(tmp / "media_noff", dict(cfg, ffmpeg_path=""))
    m_no.ffmpeg = ""
    ok_no, err_no, _w, _h = m_no.ensure(
        "m" + "0" * 14, "https://example.invalid/v.mp4", kind="video")
    check("没 ffmpeg 时给中文提示且不崩",
          not ok_no and "ffmpeg" in err_no, err_no)

    # 视频首帧走同一套 /i 图片出口；会话页要带 alt=视频首帧
    try:
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (200, 30, 30)).save(buf, "JPEG")
        tiny_jpg = buf.getvalue()
    except Exception:                                    # noqa: BLE001
        tiny_jpg = b""
    if tiny_jpg and M:
        VKEY = media_mod.key_for("https://example.invalid/thumbvid.mp4")
        M.path(VKEY).write_bytes(tiny_jpg)
        st.media_register(VKEY, "https://example.invalid/thumbvid.mp4", "video")
        st.media_mark(VKEY, "ok", 64, 48)
        VCONV = "g:G_VIDEO"
        st.put_message({
            "msg_id": "VIDMSG1", "conv": VCONV, "kind": "group",
            "peer": "G_VIDEO", "sender_name": "甲", "text": "[视频]",
            "media": VKEY, "ts": int(time.time())}, unread_delta=0)
        s, h, b = request("GET", BASE + "/i" + Q + "&k=" + VKEY)
        check("视频首帧 /i 返回 JPEG", s == 200 and b[:2] == b"\xff\xd8",
              "status=%s len=%d" % (s, len(b)))
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + VCONV + "&au=0")
        vpage = txt(b)
        check("会话页视频消息显示首帧缩略图",
              '<img class="pic"' in vpage and 'alt="视频首帧"' in vpage,
              vpage[:160])
        check("视频消息保留 [视频] 标识", "[视频]" in vpage)
        audit_page("视频会话页", b, cfg["max_page_bytes"])

        # 合并转发里多张图片：全部登记、缓存并渲染在同一消息下
        K1 = media_mod.key_for("https://example.invalid/1.png")
        K2 = media_mod.key_for("https://example.invalid/2.png")
        M.path(K1).write_bytes(tiny_jpg)
        M.path(K2).write_bytes(tiny_jpg)
        app.ingest(mr)
        s, h, b = request("GET", BASE + "/c" + Q + "&k=g:G_MULTI&au=0")
        mpage = txt(b)
        check("合并转发多张图片全部显示缩略图",
              s == 200 and mpage.count('<img class="pic"') == 2
              and K1 in mpage and K2 in mpage, mpage[:300])
        check("多图占位 [图片] 全部被缩略图替换，不残留文字占位",
              "[图片]" not in mpage and "点开加载" not in mpage, mpage[:300])
        check("删掉占位行后聊天记录不留空行",
              "Kenny<br><br>" not in mpage, mpage[:300])
        audit_page("多图聊天记录会话页", b, cfg["max_page_bytes"])

    # 聊天记录入库后会话页可见（不只有发送者占位）
    app.ingest(mf)
    s, h, b = request("GET", BASE + "/c" + Q + "&k=g:G_FWD&au=0")
    fpage = txt(b)
    check("会话页能读到合并转发聊天记录",
          s == 200 and "你好" in fpage and "在的" in fpage, fpage[:200])
    check("会话页显示引用/转发内容而不是空占位",
          "=== 消息 1 ===" in fpage, fpage[:200])
    audit_page("聊天记录会话页", b, cfg["max_page_bytes"])

    # ============================================================ I 消息收藏
    # 设计约定：收藏 = 文字快照 + 图片副本（data/favorites/），与媒体缓存解耦；
    # 未缓存的图片不触发同步下载、不建空收藏；已收藏不重复建记录。
    print("\n[I] 消息收藏")
    if tiny_jpg and M:
        FCONV = "g:FAV0000000000000000000000000000"
        fnow = int(time.time())
        FAV_URL1 = "https://example.invalid/fav1.png"
        FAV_URL2 = "https://example.invalid/fav2.png"
        FAV_URLV = "https://example.invalid/favv.mp4"
        FAV_URLU = "https://example.invalid/nocache.png"
        FK1 = media_mod.key_for(FAV_URL1)
        FK2 = media_mod.key_for(FAV_URL2)
        FKV = media_mod.key_for(FAV_URLV)
        FKU = media_mod.key_for(FAV_URLU)
        for _k, _u, _kind in ((FK1, FAV_URL1, "image"),
                              (FK2, FAV_URL2, "image"),
                              (FKV, FAV_URLV, "video")):
            M.path(_k).write_bytes(tiny_jpg)
            st.media_register(_k, _u, _kind)
            st.media_mark(_k, "ok", 64, 48)
        st.media_register(FKU, FAV_URLU, "image")    # 已登记但故意不写缓存文件
        for _mid, _who, _text, _media, _ts in (
                ("FAVIMG1", "甲", "[图片]", FK1, fnow),
                ("FAVTXT1", "乙", "这条只收藏文字", "", fnow + 1),
                ("FAVMULTI1", "丙", "聊天记录\n[图片]中间说明\n[图片]结尾",
                 FK1 + "," + FK2, fnow + 2),
                ("FAVVID1", "丁", "[视频]", FKV, fnow + 3),
                ("FAVUNC1", "戊", "[图片]", FKU, fnow + 4)):
            st.put_message({"msg_id": _mid, "conv": FCONV, "kind": "group",
                            "peer": FCONV[2:], "sender_name": _who,
                            "sender_id": "U_FAV", "text": _text,
                            "media": _media, "ts": _ts}, unread_delta=0)
        rid_of = {m["msg_id"]: int(m["rid"]) for m in st.messages(FCONV, 20)}
        check("消息带行号 rid（收藏链接用）",
              all(rid_of.get(x) for x in ("FAVIMG1", "FAVTXT1", "FAVVID1")),
              str(rid_of))

        # 会话页默认不出现「收藏」入口；打开收藏开关后才出现
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + FCONV + "&au=0")
        offchat = txt(b)
        check("收藏开关默认关：消息旁不出现收藏入口",
              s == 200 and "/fav/add" not in offchat
              and "收藏入口：关" in offchat and "fv=1" in offchat,
              offchat[:300])
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + FCONV
                          + "&au=0&fv=1")
        favchat = txt(b)
        check("会话页每条消息带收藏入口",
              s == 200 and favchat.count("/fav/add") >= 5
              and "收藏入口：开" in favchat and "fv=0" in favchat,
              favchat[:300])
        check("收藏开关链接保留当前会话与页码",
              ("/c?" in favchat) and ("k=" + FCONV) in favchat
              and "pg=1" in favchat, favchat[:300])
        # 切到第 2 页再开关，链接必须带 pg=2 且保留 k
        old_ps = cfg.get("page_size")
        cfg["page_size"] = 2
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + FCONV
                          + "&pg=2&fv=1")
        page2chat = txt(b)
        cfg["page_size"] = old_ps
        check("收藏开关切换不丢分页位置（pg=2 保留）",
              s == 200 and ("pg=2" in page2chat)
              and ("/c?" in page2chat and ("k=" + FCONV) in page2chat),
              page2chat[:300])
        audit_page("带收藏入口的会话页", b, cfg["max_page_bytes"])

        # 收藏图片消息：副本文件落到 data/favorites/
        base_fav = st.fav_count()
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=" + FCONV
                          + "&id=%d&pg=1" % rid_of["FAVIMG1"])
        loc = urllib.parse.unquote(h.get("Location", ""))
        check("收藏图片消息 → 302 回会话页并提示",
              s == 302 and "/c?" in loc and "已收藏" in loc, loc[:100])
        f_img = st.fav_find("FAVIMG1")
        check("收藏记录已入库", bool(f_img) and int(f_img["id"]) > 0, str(f_img))
        check("收藏数 +1", st.fav_count() == base_fav + 1,
              "%d → %d" % (base_fav, st.fav_count()))
        img_id = int(f_img["id"]) if f_img else 0
        img_files = st.fav_files(img_id)
        check("图片副本复制到 data/favorites/",
              len(img_files) == 1
              and img_files[0]["name"] == "f%d-0.jpg" % img_id
              and (app.FAV_DIR / img_files[0]["name"]).is_file()
              and (app.FAV_DIR / img_files[0]["name"]).read_bytes() == tiny_jpg,
              str(img_files))
        check("收藏时记下图片尺寸",
              bool(img_files) and int(img_files[0]["w"]) == 64
              and int(img_files[0]["h"]) == 48, str(img_files[:1]))
        check("图片消息收藏快照去掉 [图片] 占位",
              bool(f_img) and "[图片]" not in str(f_img["text"]),
              repr(f_img and f_img["text"]))

        # 重复收藏同一条：不重复建记录，直接去详情
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=" + FCONV
                          + "&id=%d" % rid_of["FAVIMG1"])
        loc = urllib.parse.unquote(h.get("Location", ""))
        check("重复收藏 → 跳到已有收藏详情，不新增记录",
              s == 302 and "/fav/v?" in loc and ("id=%d" % img_id) in loc
              and st.fav_count() == base_fav + 1,
              "%s / count=%d" % (loc[:70], st.fav_count()))
        check("重复收藏不产生重复副本文件",
              len(list(app.FAV_DIR.glob("f%d-*.jpg" % img_id))) == 1,
              str(list(app.FAV_DIR.glob("f%d-*.jpg" % img_id))))

        # 会话页已收藏标记（收藏开关打开时）
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + FCONV
                          + "&au=0&fv=1")
        favchat2 = txt(b)
        check("已收藏消息显示「已收藏」并链到详情",
              "/fav/v?" in favchat2 and ("id=%d" % img_id) in favchat2
              and "已收藏" in favchat2,
              favchat2[:200])

        # 纯文字消息
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=" + FCONV
                          + "&id=%d" % rid_of["FAVTXT1"])
        f_txt = st.fav_find("FAVTXT1")
        check("纯文字消息也能收藏（文字快照，无文件）",
              bool(f_txt) and "这条只收藏文字" in str(f_txt["text"])
              and st.fav_files(int(f_txt["id"])) == [], str(f_txt))

        # 多图消息（合并转发）：全部图片一起保存
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=" + FCONV
                          + "&id=%d" % rid_of["FAVMULTI1"])
        f_multi = st.fav_find("FAVMULTI1")
        multi_id = int(f_multi["id"]) if f_multi else 0
        multi_files = st.fav_files(multi_id)
        check("多图消息全部图片一起收藏",
              len(multi_files) == 2
              and [x["name"] for x in multi_files] ==
              ["f%d-0.jpg" % multi_id, "f%d-1.jpg" % multi_id],
              str(multi_files))
        check("多图收藏快照按张数消掉 [图片] 占位",
              bool(f_multi) and "[图片]" not in str(f_multi["text"])
              and "聊天记录" in str(f_multi["text"])
              and "中间说明" in str(f_multi["text"]),
              repr(f_multi and f_multi["text"]))

        # 视频消息：保存首帧并标记 video
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=" + FCONV
                          + "&id=%d" % rid_of["FAVVID1"])
        f_vid = st.fav_find("FAVVID1")
        vid_id = int(f_vid["id"]) if f_vid else 0
        vid_files = st.fav_files(vid_id)
        check("视频消息收藏保存首帧并标记 video",
              bool(f_vid) and len(vid_files) == 1
              and vid_files[0]["kind"] == "video"
              and "[视频]" in str(f_vid["text"]), str(vid_files))

        # 图片未缓存：拒绝收藏，不留空记录
        cnt_before = st.fav_count()
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=" + FCONV
                          + "&id=%d" % rid_of["FAVUNC1"])
        loc = urllib.parse.unquote(h.get("Location", ""))
        check("图片未缓存 → 提示先点开加载，不建空收藏",
              s == 302 and "先点开" in loc and st.fav_count() == cnt_before
              and st.fav_find("FAVUNC1") is None, loc[:110])

        # 伪造：k 与消息实际会话不一致
        cnt_before = st.fav_count()
        s, h, b = request("GET", BASE + "/fav/add" + Q + "&k=u:OTHERCONV"
                          + "&id=%d" % rid_of["FAVTXT1"])
        loc = urllib.parse.unquote(h.get("Location", ""))
        check("伪造其他会话的收藏请求被拒",
              s == 302 and "不存在" in loc and st.fav_count() == cnt_before,
              loc[:100])

        # 收藏夹列表
        s, h, b = request("GET", BASE + "/fav" + Q)
        favpage = txt(b)
        check("收藏夹 200 且列出收藏",
              s == 200 and "甲" in favpage and "这条只收藏文字" in favpage
              and "丁" in favpage, favpage[:220])
        check("收藏夹按收藏时间倒序（最新在最前）",
              favpage.find("丁") >= 0 and favpage.find("甲") >= 0
              and favpage.find("丁") < favpage.find("甲"),
              "%d vs %d" % (favpage.find("丁"), favpage.find("甲")))
        check("收藏夹列表显示首图缩略图",
              ('class="pic"' in favpage) and "/fav/i?" in favpage
              and ("id=%d&n=0" % img_id) in favpage
              and "视频首帧" in favpage, favpage[:300])
        audit_page("收藏夹页", b, cfg["max_page_bytes"])

        # 分页（临时调小每页条数）
        old_fps = cfg.get("fav_page_size")
        cfg["fav_page_size"] = 2
        s, h, b = request("GET", BASE + "/fav" + Q + "&pg=1")
        p1 = txt(b)
        s2, h2, b2 = request("GET", BASE + "/fav" + Q + "&pg=2")
        p2 = txt(b2)
        cfg["fav_page_size"] = old_fps
        check("收藏夹分页：第 1 页有下一页、第 2 页有上一页",
              s == 200 and s2 == 200 and "下一页" in p1 and "上一页" in p2
              and "1/2" in p1 and "2/2" in p2, p1[:120])

        # 收藏详情
        s, h, b = request("GET", BASE + "/fav/v" + Q + "&id=%d" % img_id)
        detail = txt(b)
        check("收藏详情显示发送者与图片",
              s == 200 and "甲" in detail
              and ("id=%d&n=0" % img_id) in detail
              and 'alt="图片"' in detail, detail[:300])
        check("收藏详情有取消收藏入口",
              "/fav/del?" in detail and ("id=%d" % img_id) in detail)
        audit_page("收藏详情页", b, cfg["max_page_bytes"])

        s, h, b = request("GET", BASE + "/fav/v" + Q + "&id=%d" % multi_id)
        mdetail = txt(b)
        check("多图收藏详情同时显示两张本地图",
              mdetail.count('class="pic"') == 2
              and ("id=%d&n=1" % multi_id) in mdetail, mdetail[:300])
        check("多图收藏详情显示清理后的文字",
              "中间说明" in mdetail and "[图片]" not in mdetail, mdetail[:200])

        s, h, b = request("GET", BASE + "/fav/v" + Q + "&id=%d" % vid_id)
        vdetail = txt(b)
        check("视频收藏详情标为视频首帧",
              'alt="视频首帧"' in vdetail and "[视频]" in vdetail, vdetail[:200])

        s, h, b = request("GET", BASE + "/fav/v" + Q + "&id=%d" % int(f_txt["id"]))
        check("纯文字收藏详情显示全文",
              s == 200 and "这条只收藏文字" in txt(b), txt(b)[:160])
        s, h, b = request("GET", BASE + "/fav/v" + Q + "&id=999999")
        check("不存在的收藏 → 提示页",
              s == 200 and "不存在" in txt(b), txt(b)[:100])

        # 收藏图片出口（本地文件直出）
        s, h, b = request("GET", BASE + "/fav/i" + Q + "&id=%d&n=0" % img_id)
        check("收藏图片出口直接返回本地 JPEG",
              s == 200 and b == tiny_jpg
              and "image/jpeg" in h.get("Content-Type", ""),
              "status=%s len=%d ct=%s" % (s, len(b), h.get("Content-Type")))
        s, h, b = request("GET", BASE + "/fav/i" + Q + "&id=%d&n=9" % img_id)
        check("收藏图片序号不存在 → 404", s == 404, "status=%s" % s)
        s, h, b = request("GET", BASE + "/fav/i" + Q + "&id=999999&n=0")
        check("收藏 id 不存在 → 404", s == 404, "status=%s" % s)

        # 关键：删掉媒体缓存后，收藏图仍可读（与 data/media/ 完全解耦）
        M.path(FK2).unlink()
        st._db.execute("UPDATE media SET state='gone' WHERE key=?", (FK2,))
        st._db.commit()
        s, h, b = request("GET", BASE + "/fav/i" + Q + "&id=%d&n=1" % multi_id)
        check("媒体缓存删除后收藏图仍可读",
              s == 200 and b == tiny_jpg and not M.path(FK2).exists(),
              "status=%s len=%d" % (s, len(b)))
        s, h, b = request("GET", BASE + "/fav/v" + Q + "&id=%d" % multi_id)
        check("媒体缓存删除后多图详情仍显示全部图片",
              txt(b).count('class="pic"') == 2, txt(b)[:200])

        # 鉴权
        s, h, b = request("GET", BASE + "/fav")
        check("未带令牌访问收藏夹 → 口令页",
              s == 200 and "需要访问口令" in txt(b)
              and "/fav/add" not in txt(b), txt(b)[:120])
        s, h, b = request("GET", BASE + "/fav/i?id=%d&n=0" % img_id)
        check("未带令牌取收藏图 → 不给图片",
              b[:2] != b"\xff\xd8" and "需要访问口令" in txt(b), txt(b)[:80])

        # 取消收藏：记录与副本文件一起清掉
        s, h, b = request("GET", BASE + "/fav/del" + Q + "&id=%d" % img_id)
        loc = urllib.parse.unquote(h.get("Location", ""))
        check("取消收藏 → 302 回收藏夹并提示",
              s == 302 and "/fav" in loc and "已取消收藏" in loc, loc[:80])
        check("取消收藏后记录与副本文件都删掉",
              st.fav_find("FAVIMG1") is None
              and not (app.FAV_DIR / ("f%d-0.jpg" % img_id)).exists()
              and st.fav_count() == base_fav + 3,
              "count=%d" % st.fav_count())
        s, h, b = request("GET", BASE + "/fav/i" + Q + "&id=%d&n=0" % img_id)
        check("取消收藏后旧图片地址 404", s == 404, "status=%s" % s)
        s, h, b = request("GET", BASE + "/fav/del" + Q + "&id=999999")
        check("取消不存在的收藏不报错（302 提示）",
              s == 302 and "不存在" in urllib.parse.unquote(h.get("Location", "")),
              h.get("Location", "")[:80])
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + FCONV
                          + "&au=0&fv=1")
        after_del = txt(b)
        check("取消收藏后会话页恢复「收藏」入口（其余已收藏不变）",
              after_del.count("/fav/add") == 2
              and after_del.count("/fav/v?") == 3, after_del[:160])

        s, h, b = request("GET", BASE + "/s" + Q)
        check("状态页显示收藏数", "收藏数" in txt(b), txt(b)[:160])

    # ============================================================ J 转发修复 / 链接 / 无上限图片
    print("\n[J] 事件解析修复、正文链接与多图渲染")
    try:
        import io
        from PIL import Image
        _b = io.BytesIO()
        Image.new("RGB", (64, 48), (20, 90, 200)).save(_b, "JPEG")
        jpg_j = _b.getvalue()
    except Exception:                                    # noqa: BLE001
        jpg_j = b""

    # face 标签（含跨行拆断的）不能出现在正文/页面
    ev_face = mock_bot.event(
        "FACE1", '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0="> 你好',
        group="G_FIX", user="U_FIX", nickname="甲")
    pf = events.parse_event("GROUP_MESSAGE_CREATE", ev_face)
    check("QQ face 标签从正文剥离",
          bool(pf) and "faceType" not in pf["text"] and "你好" in pf["text"],
          str(pf and pf["text"])[:100])
    broken_face = render.text_html(
        '<faceType=6,faceId="0",ext="eyJ0ZXh0Ijoi\nIn0=">\n[引用] 内容')
    check("旧库跨行 face 标签在渲染层也被剥离",
          "faceType" not in broken_face and "In0=" not in broken_face
          and "内容" in broken_face, broken_face[:120])

    # 103 引用：只有 face 标签、没有回复正文时也要保留 [引用] 与被引内容
    ev_q0 = mock_bot.event(
        "QUOTE0", '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">',
        group="G_FIX", user="U_FIX", nickname="甲", message_type=103,
        msg_elements=[{"message_type": 103, "content": "被引用的原话"}])
    q0 = events.parse_event("GROUP_MESSAGE_CREATE", ev_q0)
    check("103 无正文时仍显示 [引用] 与被引内容",
          bool(q0) and "[引用] 被引用的原话" in q0["text"]
          and "faceType" not in q0["text"], str(q0 and q0["text"])[:100])

    # parallel_message.msg_nodes 里只有内容时也不能丢（旧代码只读 msg_elements）
    ev_pm = mock_bot.event(
        "PARA1", "回复正文", group="G_FIX", user="U_FIX", nickname="甲",
        message_type=103,
        parallel_message={"msg_nodes": [
            {"content": "并行消息里的原话", "attachments": []}]})
    pm_ev = events.parse_event("GROUP_MESSAGE_CREATE", ev_pm)
    check("parallel_message.msg_nodes 的内容被取出",
          bool(pm_ev) and "并行消息里的原话" in pm_ev["text"]
          and "[引用]" in pm_ev["text"], str(pm_ev and pm_ev["text"])[:100])
    # 同一段内容两边都有时不能重复两遍
    ev_pm2 = mock_bot.event(
        "PARA2", "回复正文", group="G_FIX", user="U_FIX", nickname="甲",
        message_type=103,
        msg_elements=[{"message_type": 103, "content": "同一段被引"}],
        parallel_message={"msg_nodes": [{"content": "同一段被引"}]})
    pm2 = events.parse_event("GROUP_MESSAGE_CREATE", ev_pm2)
    check("msg_elements 与 parallel_message 重复内容只显示一次",
          bool(pm2) and pm2["text"].count("同一段被引") == 1,
          str(pm2 and pm2["text"])[:120])

    # 10 张图的合并转发：入库不再截断到 8 个 key
    atts10 = [{"content_type": "image/jpeg", "filename": "%d.jpg" % i,
               "url": "https://example.invalid/multi/%d.jpg" % i}
              for i in range(10)]
    ev_m10 = mock_bot.event(
        "MULTI10", "", group="G_FIX", user="U_FIX", nickname="甲",
        message_type=102, attachments=atts10)
    m10 = events.parse_event("GROUP_MESSAGE_CREATE", ev_m10,
                             forward_limit=1200)
    app.ingest(m10)
    row10 = next((m for m in st.messages("g:G_FIX", 20)
                  if m.get("msg_id") == "MULTI10"), None)
    keys10 = [x for x in str((row10 or {}).get("media") or "").split(",") if x]
    check("合并转发超过 8 张图时全部入库（不截断）",
          len(keys10) == 10 and len(set(keys10)) == 10,
          "len=%d" % len(keys10))

    # 渲染不再只显示前 images_per_page=6 张图
    if jpg_j and M:
        LIMG = "g:LINK00000000000000000000000000"
        limg_keys = []
        for i in range(8):
            ku = "https://example.invalid/pageimg/%d.jpg" % i
            kk = media_mod.key_for(ku)
            M.path(kk).write_bytes(jpg_j)
            st.media_register(kk, ku, "image")
            st.media_mark(kk, "ok", 64, 48)
            limg_keys.append(kk)
        st.put_message({
            "msg_id": "LINKIMG8", "conv": LIMG, "kind": "group",
            "peer": LIMG[2:], "sender_name": "甲", "sender_id": "U_L",
            "text": "[图片]" * 8, "media": ",".join(limg_keys),
            "ts": int(time.time())}, unread_delta=0)
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + LIMG + "&au=0")
        bigpage = txt(b)
        check("同一页超过 images_per_page 张图也全部渲染",
              s == 200 and bigpage.count('<img class="pic"') == 8
              and "点开加载" not in bigpage, bigpage[:200])
        check("多图占位全部替换不残留 [图片]",
              "[图片]" not in bigpage, bigpage[:200])
        audit_page("8 张图会话页", b, cfg["max_page_bytes"])

    # 正文链接：可点击、长 URL 截断显示但 href 完整、& 保持裸符号
    URL1 = "https://example.com/a?x=1&y=2"
    lh = render.text_html("看 " + URL1 + " 结束")
    check("正文 http(s) 链接渲染为可点击 <a>",
          ('<a href="' + URL1 + '">') in lh and "</a>" in lh
          and "结束" in lh, lh[:200])
    long_url = ("https://example.com/" + "a" * 90
                + "?q=1&z=2")
    lh2 = render.text_html("长链接 " + long_url + " 完")
    check("长 URL 显示截断但 href 完整（不撑坏版面）",
          ('<a href="' + long_url + '">') in lh2
          and "…</a>" in lh2 and " " + long_url + " " not in lh2,
          lh2[:200])
    # 40 字符硬折行折断的 URL 要拼回来（真实归档 row 108 的形态）
    wrapped = ("【“可杀人是不对的”】https://www.bilibili.com/vide\n"
               "o/BV1pXm2zgEYk?vd_source=61b6b9a01fc45ed\n"
               "1f94e4a08b6f6ee1e")
    lh3 = render.text_html(wrapped)
    check("硬折行折断的 URL 拼接后仍是完整链接",
          'href="https://www.bilibili.com/video/BV1pXm2zgEYk?'
          'vd_source=61b6b9a01fc45ed1f94e4a08b6f6ee1e"' in lh3,
          lh3[:220])
    lh4 = render.text_html("<@BOT_OPENID_SELF_0001> 你好 https://example.com/x")
    check("链接渲染不把 <@openid> 提及吞进链接",
          "BOT_OPENID_SELF_0001" not in lh4
          and '<a href="https://example.com/x">' in lh4, lh4[:160])
    mdlink = render.text_html(render.md_plain("[文字](https://example.com/m)"))
    check("markdown 链接降级后 URL 仍可点击",
          '<a href="https://example.com/m">' in mdlink
          and "文字" in mdlink, mdlink[:160])
    # 带链接的消息页面 + 分页参数不受影响
    if jpg_j and M:
        LKCONV = "g:LINK00000000000000000000000000"
        st.put_message({
            "msg_id": "LINKMSG1", "conv": LKCONV, "kind": "group",
            "peer": LKCONV[2:], "sender_name": "乙", "sender_id": "U_L",
            "text": ("看 " + long_url)[:500], "ts": int(time.time())},
            unread_delta=0)
        s, h, b = request("GET", BASE + "/c" + Q + "&k=" + LKCONV
                          + "&au=0&fv=1")
        linkpage = txt(b)
        check("会话页带链接渲染且刷新/分页参数仍完整",
              s == 200 and ('<a href="' + long_url + '">') in linkpage
              and ("k=" + LKCONV) in linkpage
              and "r=" in linkpage, linkpage[:200])
        audit_page("带链接的会话页", b, cfg["max_page_bytes"])

    # ============================================================ G 记录顺序
    # 实测踩过的错位：同一秒内「我发的」和「对方刚发的」都 ts 相同，
    # 旧排序第二键是 msg_id（`local-` 小写 l vs `ROBOT1.0_` 大写 R），
    # 字典序把我发的推到对方出图之后。这里钉死为「按入库顺序」。
    print("\n[G] 聊天记录顺序")
    GKEY = "g:ORDER0000000000000000000000000"
    base = int(time.time())
    seq_ids = [("ROBOT1.0_AAA", "凯伊", 0),
               ("local-3-bbb", "我", 1),
               ("ROBOT1.0_ZZZ", "凯伊", 0)]
    for mid, who, slf in seq_ids:
        app.ST.put_message({"msg_id": mid, "conv": GKEY, "kind": "group",
                            "peer": GKEY[2:], "sender_name": who,
                            "is_self": slf, "text": mid, "ts": base},
                           unread_delta=0)
    got = [m["msg_id"] for m in app.ST.messages(GKEY, 10)]
    check("同秒 3 条按入库顺序排（不按 msg_id 字典序）",
          got == [x[0] for x in seq_ids], str(got))
    # 字典序对照：证明这条断言真能抓到旧 bug（旧规则下 local- 会挤到最前）
    by_id = [m["msg_id"] for m in reversed(app.ST._db.execute(
        "SELECT msg_id FROM messages WHERE conv=? "
        "ORDER BY ts DESC, msg_id DESC", (GKEY,)).fetchall())]
    check("旧排序键确实会把 local- 排错（反向用例）", by_id != got, str(by_id))
    p1 = [m["msg_id"] for m in app.ST.messages(GKEY, 2, 0)]
    p2 = [m["msg_id"] for m in app.ST.messages(GKEY, 2, 2)]
    check("同秒消息翻页不重复", not (set(p1) & set(p2)), "%s | %s" % (p1, p2))
    check("同秒消息翻页不漏",
          sorted(p1 + p2) == sorted([x[0] for x in seq_ids]), "%s | %s" % (p1, p2))

    # ============================================================ F 页面
    print("\n[F] 页面与发送")
    s, h, b = request("GET", BASE + "/healthz")
    check("healthz 200", s == 200 and txt(b) == "ok")
    s, h, b = request("GET", BASE + "/")
    check("无令牌 → 口令页", s == 200 and "需要访问口令" in txt(b))
    check("口令页不泄露令牌", TOKEN not in txt(b))
    s, h, b = request("POST", BASE + "/auth", form(code="wrong"))
    check("错误口令 302 回 /a", s == 302 and "/a?w=1" in h.get("Location", ""))
    s, h, b = request("POST", BASE + "/auth", form(code=CODE))
    check("正确口令 302 带令牌",
          s == 302 and ("t=" + TOKEN) in h.get("Location", ""))
    check("Set-Cookie 不加 Secure", "Secure" not in h.get("Set-Cookie", ""))

    s, h, b = request("GET", BASE + "/" + Q)
    home = txt(b)
    check("首页 200", s == 200, "status=%s" % s)
    check("首页列出会话", "U9" in home or "用户" in home, home[:160])
    check("首页有 meta 自动刷新", 'http-equiv="refresh"' in home)
    audit_page("首页", b, cfg["max_page_bytes"])

    s, h, b = request("GET", BASE + "/c" + Q + "&k=u:U9")
    chat = txt(b)
    check("会话页显示消息", "第一条" in chat)
    check("会话页显示回复窗口", "可回复" in chat or "窗口" in chat, chat[:200])
    check("会话页有发送表单", 'action="/send?t=' in chat)
    check("会话页有表情入口", "/em?" in chat)
    check("会话页说明无历史接口", "历史" in chat)
    audit_page("会话页", b, cfg["max_page_bytes"])

    s, h, b = request("GET", BASE + "/p" + Q + "&w=f")
    peers_page = txt(b)
    check("已发现页列出对象", "U9" in peers_page or "用户" in peers_page)
    check("已发现页说明 openid 与真实号码的关系",
          "openid" in peers_page and "真实" in peers_page, peers_page[:200])
    audit_page("已发现页", b, cfg["max_page_bytes"])

    s, h, b = request("GET", BASE + "/p" + Q + "&w=g")
    check("已发现-群 200", s == 200)
    audit_page("已发现群页", b, cfg["max_page_bytes"])

    s, h, b = request("GET", BASE + "/s" + Q)
    status = txt(b)
    check("状态页显示凭据有效", "凭据有效" in status, status[:160])
    check("状态页显示接口地址", "接口" in status)
    check("状态页不显示 secret", cfg["secret"] not in status)
    check("状态页不显示明文 token", mock_bot.TOKEN not in status)
    audit_page("状态页", b, cfg["max_page_bytes"])

    s, h, b = request("GET", BASE + "/e/1f600.png")
    check("emoji 图 200 PNG", s == 200 and b[:4] == b"\x89PNG")
    check("emoji 图免鉴权", TOKEN not in txt(b))
    s, h, b = request("GET", BASE + "/e/zzzz.png" + Q)
    check("非法 emoji 码 404", s == 404, "status=%s" % s)

    s, h, b = request("GET", BASE + "/em" + Q + "&k=u:U9")
    check("表情页有 emoji", "/e/1f600.png" in txt(b))
    check("表情页有表情包入口", "/st?" in txt(b))
    audit_page("表情页", b, cfg["max_page_bytes"])

    # 草稿
    st.clear_draft("u:U9")
    s, h, b = request("GET", BASE + "/d" + Q + "&k=u:U9&e=1f600")
    check("点 emoji → 302", s == 302)
    check("草稿已存", st.get_draft("u:U9") == "\U0001F600", repr(st.get_draft("u:U9")))
    s, h, b = request("GET", BASE + "/c" + Q + "&k=u:U9&au=0")
    check("草稿回填输入框", 'value="\U0001F600"' in txt(b))

    # 发送：窗口内 → 被动回复带 msg_id
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="手机回的"))
    check("发送 → 302 PRG", s == 302, "status=%s" % s)
    check("窗口内走被动回复（带 msg_id）",
          state.sent[-1]["params"].get("msg_id") == "DUP1",
          str(state.sent[-1]["params"]))
    check("msg_seq 已递增", state.sent[-1]["params"].get("msg_seq") == 3,
          str(state.sent[-1]["params"].get("msg_seq")))
    check("发送后草稿清空", st.get_draft("u:U9") == "")
    check("自己发的消息也入库",
          any(m["is_self"] and "手机回的" in m["text"] for m in st.messages("u:U9", 20)))

    # 超窗口 → 仍然先试被动（实测平台给的窗口比文档宽），失败才提示
    old = int(time.time()) - cfg["reply_window_c2c"] - 10
    st.set_last_inbound("u:U9", "DUP1", old)
    s, h, b = request("GET", BASE + "/c" + Q + "&k=u:U9")
    check("私聊超窗仍显示可随时回复（有唤醒通道）",
          "随时回复" in txt(b), txt(b)[:200])
    # 群没有唤醒通道，超窗只能如实提示
    st.set_last_inbound("g:G2", "DUPG", old)
    s, h, b = request("GET", BASE + "/c" + Q + "&k=g:G2")
    check("群超窗提示仍可试发", "仍可试发" in txt(b), txt(b)[:200])
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="窗过期仍试被动"))
    check("窗过期仍走被动回复（不许本地拦截）",
          state.sent[-1]["params"].get("msg_id") == "DUP1",
          str(state.sent[-1]["params"]))
    state.mode["send_fail"] = True
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="超窗口"))
    check("超窗口发送失败 → 302 带错误", s == 302 and "e=" in h.get("Location", ""),
          h.get("Location", "")[:60])
    check("超窗口失败给中文提示",
          "时间窗" in urllib.parse.unquote(h.get("Location", "")),
          h.get("Location", "")[:80])
    state.mode.clear()

    # ---- 三级降级（2026-11-28 真凭据实测后新增）--------------------
    # ① 窗口过期 + 私聊：被动、唤醒都失败时，必须降级到主动并最终发出
    st.set_last_inbound("u:U9", "DUP1", old)
    state.mode["fail_weak"] = True
    del state.attempts[:]
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="唤醒降级"))
    chans = [a["channel"] for a in state.attempts]
    check("窗口过期后私聊按 被动→唤醒→主动 降级",
          chans == ["被动", "唤醒", "主动"], "实际顺序 %s" % chans)
    check("降级到主动后确实发出去了", s == 302 and "e=" not in h.get("Location", ""),
          h.get("Location", "")[:60])
    state.mode.clear()

    # ①-2 回归（2026-11-29）：真实平台过期码是 40034005，文案里没有"时间窗"。
    # 旧代码只按"时间窗"判定 → 被当成不可降级错误直接 return，
    # 唤醒/主动两级永远走不到，表现为「msg_id 一过期就彻底发不出去」。
    st.set_last_inbound("u:U9", "EXPIRED1", old)
    state.mode["passive_expired"] = True
    del state.attempts[:]
    before_sent = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="过期降级"))
    chans = [a["channel"] for a in state.attempts]
    check("40034005 过期也能降级（不再卡死在被动）",
          chans[:1] == ["被动"] and len(chans) >= 2,
          "实际顺序 %s" % chans)
    check("40034005 过期后消息仍能发出",
          len(state.sent) == before_sent + 1 and "e=" not in h.get("Location", ""),
          h.get("Location", "")[:70])
    check("过期后清掉失效的入站 msg_id（免得每次白撞一次）",
          st.get_last_inbound("u:U9")[0] == "",
          "还留着 %r" % (st.get_last_inbound("u:U9")[0],))
    state.mode.clear()

    # ①-3 回归（2026-11-29）：自发消息的 ts 必须用平台响应里的 timestamp。
    # 实测 1677 条里有 11 处「入库更晚但时间戳更早」，全是本机时钟发的回复
    # 紧跟着平台时钟的入站消息；rowid 兜底救不了（ts 本身就不相等）。
    fixed_ts = int(time.time()) - 100000
    st.set_last_inbound("u:TSX", "", 0)
    state.mode["sent_ts"] = fixed_ts
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:TSX", text="时间戳来源"))
    got = [m for m in st.messages("u:TSX", 5) if m["is_self"]]
    check("自发消息用平台 timestamp 而不是本机时钟",
          bool(got) and int(got[-1]["ts"]) == fixed_ts,
          "期望 %d，实际 %s" % (fixed_ts, got[-1]["ts"] if got else "无"))
    state.mode.clear()

    # ② 私聊无入站 → 直接走唤醒（is_wakeup=True），这是「随时能回」的关键
    st.set_last_inbound("u:FRESH", "", 0)
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:FRESH", text="唤醒直达"))
    check("私聊无入站 → 走唤醒通道",
          len(state.sent) == before + 1
          and state.sent[-1]["params"].get("is_wakeup") is True
          and "msg_id" not in state.sent[-1]["params"],
          str(state.sent[-1]["params"]) if state.sent else "没有发出任何请求")

    # ③ 群主动无权限 → 如实给中文提示，不许把「无权限」透成平台原文
    st.set_last_inbound("g:G1", "", 0)
    state.mode["no_perm_group"] = True
    s, h, b = request("POST", BASE + "/send" + Q, form(k="g:G1", text="群主动"))
    loc = urllib.parse.unquote(h.get("Location", ""))
    check("群主动无权限 → 提示去群设置开权限",
          s == 302 and "主动回复权限" in loc, loc[:100])
    check("群不会误用唤醒通道（is_wakeup 只对 c2c）",
          all("is_wakeup" not in x["params"] for x in state.sent if "/groups/" in x["path"]),
          "有群请求带上了 is_wakeup")
    state.mode.clear()

    # ④ 非窗口类错误（seq 冲突）绝不降级，否则会重复发出去
    st.set_last_inbound("u:U9", "DUP1", int(time.time()))
    state.mode["dup_seq"] = True
    before = len(state.sent)
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="seq 冲突"))
    state.mode.clear()
    check("seq 冲突时不降级重发（防重复消息）",
          len(state.sent) == before, "多发了 %d 条" % (len(state.sent) - before))

    # ⑤ 本地 seq 落后于平台（换机/重装/外部脚本发过）→ 必须自愈，不能直接失败
    st.set_last_inbound("u:U9", "FRESH9", int(time.time()))
    st.meta_set("seq:u:U9:FRESH9", "0")        # 本地从 1 开始，而平台说 <=100 全被占用
    state.mode["dup_below_seq"] = 100
    del state.attempts[:]
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="换机自愈"))
    passive = [a for a in state.attempts if a["channel"] == "被动"]
    state.mode.clear()
    check("去重撞车后跳到更大的 msg_seq 重试",
          len(passive) >= 2
          and int(passive[-1]["params"].get("msg_seq") or 0) > 100,
          "被动尝试 %d 次，seq=%s" % (
              len(passive), [a["params"].get("msg_seq") for a in passive]))
    check("去重自愈后消息确实发出", "e=" not in h.get("Location", ""),
          h.get("Location", "")[:70])

    # ⑥ 唤醒配额用完（「召回消息已达区间上限」）→ 必须退避，不能每次都白试一次
    app._WAKE_COOL_UNTIL = 0.0
    st.meta_set("inbound:u:U9", "")             # 无入站 → 直接走唤醒
    state.mode["wake_quota"] = True
    del state.attempts[:]
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="唤醒配额"))
    first = [a["channel"] for a in state.attempts]
    check("唤醒配额用完仍能靠主动消息发出",
          "e=" not in h.get("Location", "") and "主动" in first,
          "通道顺序 %s / %s" % (first, h.get("Location", "")[:50]))
    check("唤醒配额错误被识别并进入退避",
          app._WAKE_COOL_UNTIL > time.time(), "cool_until=%s" % app._WAKE_COOL_UNTIL)
    del state.attempts[:]
    s, h, b = request("POST", BASE + "/send" + Q, form(k="u:U9", text="退避后"))
    second = [a["channel"] for a in state.attempts]
    check("退避生效：第二次不再试唤醒",
          "唤醒" not in second, "通道顺序 %s" % second)
    state.mode.clear()
    app._WAKE_COOL_UNTIL = 0.0                  # 复位，别影响后续用例

    # 表情包：上传 + 发出
    st.set_last_inbound("u:U9", "DUP1", int(time.time()))
    before_up = len(state.uploads)
    s, h, b = request("GET", BASE + "/st" + Q + "&k=u:U9&e=1f389")
    check("发表情包 → 302", s == 302, "status=%s" % s)
    check("先上传再发送", len(state.uploads) > before_up)
    check("最后一条是 msg_type=7",
          state.sent[-1]["params"].get("msg_type") == 7,
          str(state.sent[-1]["params"])[:80])

    # ============================================================ G 收尾
    print("\n" + "=" * 66)
    passed = sum(1 for r in RESULTS if r[0])
    failed = [r for r in RESULTS if not r[0]]
    print("断言合计：%d 项，通过 %d，失败 %d" % (len(RESULTS), passed, len(failed)))
    print("页面样本：%d 个，最大 %d 字节"
          % (len(PAGES), max((len(x) for _, x in PAGES), default=0)))
    if failed:
        print("\n失败明细：")
        for _, name, detail in failed:
            print("  - %s  %s" % (name, detail))
    print("=" * 66)
    print("合格" if not failed else "不合格")
    print("临时目录保留（未做删除）：%s" % tmp)

    try:
        srv.shutdown()
        http_srv.shutdown()
        ws_srv.shutdown()
        for x in (srv, http_srv, ws_srv):
            x.server_close()
        st.close()
    except Exception:                                     # noqa: BLE001
        pass
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
