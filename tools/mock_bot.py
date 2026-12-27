"""离线模拟：QQ 官方机器人 OpenAPI + WebSocket 网关。

为什么要连 WS 一起模拟
--------------------
`botws.py` 是自己实现的 RFC6455，是整个方案里技术风险最高的部分。如果只测
HTTP，握手、掩码、分片、心跳、resume 这些全都验证不到，等于把风险留到真机。
所以这里提供一个**真的 WebSocket 服务端**（也是标准库实现），让 botws 完整跑一遍。

模拟的行为与真实平台的差异
------------------------
- token 永远有效（不测过期）；错误码只覆盖常用的几个
- 网关只发一次 Hello 就等 Identify，之后可被 test 主动推事件
- 不实现审核、风控、额度衰减（那些只能真机验）
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import socketserver
import struct
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APPID = "100000001"
SECRET = "mock-secret-not-real"
TOKEN = "mock-access-token-abcdefghijklmnop"

OP_CONT, OP_TEXT, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x8, 0x9, 0xA


class MockState:
    def __init__(self) -> None:
        self.mode: dict = {}          # bad_token / send_fail / no_gateway ...
        self.sent: list[dict] = []    # 发出的消息（仅成功的）
        self.attempts: list[dict] = []  # 每次发送尝试（含失败），用于断言降级顺序
        self.uploads: list[dict] = []  # 上传的文件
        self.api_calls: list[str] = []
        self.ws_clients: list = []     # 已连接的 WS 客户端
        self.ws_identify: list[dict] = []
        self.ws_beats: list[dict] = []   # 收到的心跳（op=1），用来抓"心跳根本没发"的 bug
        self._seq = 0
        self.next_path_seq = 0

    def new_msg_id(self) -> str:
        self.next_path_seq += 1
        return "MSG%05d" % self.next_path_seq


# ---------------------------------------------------------------- HTTP

def _err(code: int, message: str = "error") -> bytes:
    """业务错误：真实平台即使是失败也可能返回 HTTP 200，靠 code 区分。"""
    return json.dumps({"code": code, "message": message},
                      ensure_ascii=False).encode("utf-8")


def _ok(**fields) -> bytes:
    """成功：字段直接在顶层（与官方一致，不套 data）。"""
    return json.dumps(fields, ensure_ascii=False).encode("utf-8")


class MockHandler(BaseHTTPRequestHandler):
    server_version = "MockQQBot"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):                   # noqa: D102
        pass

    def _read(self) -> dict:
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 8 << 20)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {}
        except ValueError:
            return {}

    def _out(self, code: int, raw: bytes, ctype: str = "application/json") -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass

    def do_GET(self):                                    # noqa: N802
        st: MockState = self.server.state                # type: ignore[attr-defined]
        path = urllib.parse.urlsplit(self.path).path
        st.api_calls.append("GET " + path)
        if path == "/gateway":
            if st.mode.get("no_gateway"):
                return self._out(200, _err(100017, "机器人不存在"))
            url = "ws://127.0.0.1:%d/websocket" % self.server.ws_port  # type: ignore[attr-defined]
            return self._out(200, _ok(url=url, shards=1))
        return self._out(200, _ok(mock=True))

    def do_POST(self):                                   # noqa: N802
        st: MockState = self.server.state                # type: ignore[attr-defined]
        path = urllib.parse.urlsplit(self.path).path
        params = self._read()
        st.api_calls.append("POST " + path)

        # 取 token：注意真实平台失败也返回 200，这里刻意保持同样行为
        if path == "/app/getAppAccessToken":
            if st.mode.get("bad_token") or params.get("clientSecret") != SECRET:
                return self._out(200, _err(100016, "invalid appid or secret"))
            return self._out(200, _ok(access_token=TOKEN, expires_in="7200"))
        # 上传媒体：换 file_info
        if path.endswith("/files"):
            if st.mode.get("upload_fail"):
                return self._out(200, _err(40034001, "上传失败"))
            st.uploads.append(params)
            return self._out(200, _ok(file_info="FILEINFO_%d" % len(st.uploads)))
        # 发消息
        if path.endswith("/messages"):
            # 记录每一次尝试（含失败），用于断言降级顺序
            st.attempts.append({
                "path": path, "params": params,
                "channel": ("被动" if params.get("msg_id")
                            else "唤醒" if params.get("is_wakeup") else "主动"),
            })
            if st.mode.get("send_fail"):
                return self._out(200, _err(40054013, "超出回复时间窗"))
            # 复刻真实平台（2026-11-29 实测）：msg_id 过期时回的是
            # **40034005「回复消息msg_id已过期」**，文案里没有"时间窗"。
            # 旧代码只认"时间窗"，于是把它当成不可降级的错误直接返回，
            # 唤醒/主动两级降级永远走不到。这个模式用来钉死那条回归。
            if st.mode.get("passive_expired") and params.get("msg_id"):
                return self._out(200, _err(40034005, "回复消息msg_id已过期"))
            # 只让「弱通道」（被动/唤醒）失败，用于验证能否降级到主动
            if st.mode.get("fail_weak") and (
                    params.get("msg_id") or params.get("is_wakeup")):
                return self._out(200, _err(40054013, "超出回复时间窗"))
            if st.mode.get("dup_seq"):
                return self._out(200, _err(40054005, "duplicate msg_seq"))
            # 唤醒配额用完（实测原文）：命中后调用方应退避，不再每次白试
            if st.mode.get("wake_quota") and params.get("is_wakeup"):
                return self._out(200, _err(40034103, "消息发送失败，召回消息已达区间上限"))
            # 复刻真实去重：平台只认「这个 msg_id 用过哪些 seq」，和本地计数无关。
            # 设 dup_below_seq=N 表示 seq<=N 都已被占用（模拟换机后本地计数丢失）。
            below = st.mode.get("dup_below_seq")
            if below and params.get("msg_id"):
                try:
                    sq = int(params.get("msg_seq") or 0)
                except (TypeError, ValueError):
                    sq = 0
                if 0 < sq <= int(below):
                    return self._out(200, _err(40054005, "消息被去重，请检查请求msgseq"))
            # 复刻平台真实行为（2026-11-28 实测）：群里不带 msg_id 的主动消息无权限，
            # 私聊侧则放行。用来验证「群失败要提示、私聊要成功」这条分叉。
            if st.mode.get("no_perm_group") and "/groups/" in path \
                    and not params.get("msg_id"):
                return self._out(200, _err(40034100, "主动消息失败, 无权限"))
            st.sent.append({"path": path, "params": params})
            # 响应体格式照抄真实平台：timestamp 是 RFC3339 东八区字符串
            # （官方「发送群聊消息」响应示例）。app 用它当自己消息的 ts，
            # 这样自发的和入站的时间戳同源，排序才不会因时钟偏差错乱。
            force = st.mode.get("sent_ts")
            ts_str = (time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(int(force)))
                      if force else time.strftime("%Y-%m-%dT%H:%M:%S%z"))
            return self._out(200, _ok(id=st.new_msg_id(), timestamp=ts_str))
        return self._out(200, _err(1404, "unknown action"))


def make_server(port: int = 0, state: MockState | None = None):
    srv = ThreadingHTTPServer(("127.0.0.1", port), MockHandler)
    srv.daemon_threads = True
    srv.state = state or MockState()                     # type: ignore[attr-defined]
    return srv


# ---------------------------------------------------------------- WS

class _WSHandler(socketserver.BaseRequestHandler):
    """最小 WebSocket 服务端：握手 → 发 Hello → 等 Identify → 发 READY。"""

    def _frames(self):
        buf = b""
        sock = self.request
        while True:
            while len(buf) < 2:
                chunk = sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            b0, b1 = buf[0], buf[1]
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            ln = b1 & 0x7F
            pos = 2
            if ln == 126:
                while len(buf) < pos + 2:
                    buf += sock.recv(4096)
                ln = struct.unpack(">H", buf[pos:pos + 2])[0]
                pos += 2
            elif ln == 127:
                while len(buf) < pos + 8:
                    buf += sock.recv(4096)
                ln = struct.unpack(">Q", buf[pos:pos + 8])[0]
                pos += 8
            if masked:
                while len(buf) < pos + 4:
                    buf += sock.recv(4096)
                mask = buf[pos:pos + 4]
                pos += 4
            while len(buf) < pos + ln:
                chunk = sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            payload = buf[pos:pos + ln]
            buf = buf[pos + ln:]
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            yield opcode, payload

    def _send(self, opcode: int, payload: bytes = b"") -> None:
        # 服务端发往客户端的帧不掩码（RFC6455 要求）
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n <= 0xFFFF:
            header.append(126)
            header += struct.pack(">H", n)
        else:
            header.append(127)
            header += struct.pack(">Q", n)
        self.request.sendall(bytes(header) + payload)

    def _send_json(self, obj: dict) -> None:
        self._send(OP_TEXT, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def handle(self) -> None:                            # noqa: C901
        st: MockState = self.server.state                # type: ignore[attr-defined]
        # ---- 握手
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            raw += chunk
        head = raw.split(b"\r\n\r\n")[0].decode("latin-1")
        key = ""
        for line in head.split("\r\n")[1:]:
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        if not key:
            return
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.request.sendall((
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        # ---- Hello
        # 心跳间隔故意设短（真机 41250ms）：真机要等 60 秒才暴露"没发心跳"，
        # 这里 800ms 就能抓住，自检不必跑一分钟。
        self._send_json({"op": 10, "d": {"heartbeat_interval": 800}})
        st.ws_clients.append(self)
        try:
            for opcode, payload in self._frames():
                if opcode == OP_CLOSE:
                    return
                if opcode != OP_TEXT:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8", "replace"))
                except (ValueError, UnicodeError):
                    continue
                op = msg.get("op")
                if op == 2:                          # Identify
                    st.ws_identify.append(msg.get("d") or {})
                    self._send_json({"op": 0, "s": 1, "t": "READY",
                                     "d": {"session_id": "SESSION_MOCK_1",
                                           "user": {"id": "bot"}}})
                elif op == 6:                        # Resume
                    st.ws_identify.append({"_resume": msg.get("d") or {}})
                    self._send_json({"op": 0, "s": 2, "t": "RESUMED", "d": {}})
                elif op == 1:                        # 心跳
                    st.ws_beats.append(msg.get("d"))
                    self._send_json({"op": 11})
        except OSError:
            pass
        finally:
            try:
                st.ws_clients.remove(self)
            except ValueError:
                pass

    # 供测试主动推事件
    def push(self, name: str, data: dict, seq: int = 9) -> bool:
        try:
            self._send_json({"op": 0, "s": seq, "t": name, "d": data})
            return True
        except OSError:
            return False


class WSServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_ws_server(port: int = 0, state: MockState | None = None):
    srv = WSServer(("127.0.0.1", port), _WSHandler)
    srv.state = state or MockState()                     # type: ignore[attr-defined]
    return srv


def serve_in_thread(srv) -> threading.Thread:
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return th


# ---------------------------------------------------------------- 事件构造

def mention(openid: str, name: str = "", *, is_you: bool = False,
            bot: bool = False, scope: str = "single") -> dict:
    """构造 mentions 数组里的一项（结构照 2026-12-11 的真实事件抄）。"""
    return {"id": openid, "member_openid": openid, "username": name,
            "member_nickname": name, "is_you": bool(is_you),
            "bot": bool(bot), "scope": scope}


def event(msg_id: str, content: str, *, group: str = "", user: str = "",
          nickname: str = "", ts: str = "", attachments=None,
          mentions=None, bot: bool = False, message_type: int = 0,
          msg_elements=None, parallel_message=None) -> dict:
    """构造一条官方的消息事件体。

    `mentions` 原样塞进去，用于验证 @ 判据；`bot=True` 模拟群里别的机器人。
    实测（2026-12-11，真群）：@ 机器人时该项 `is_you=True`，@ 别的 bot 时
    `is_you=False` —— 这是唯一可靠判据，content 里的 `<@openid>` 反而不可靠。
    `message_type=102/103` + `msg_elements` 用于聊天记录/引用消息。
    """
    d = {
        "id": str(msg_id),
        "content": content,
        "timestamp": ts or time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "author": {},
        "attachments": attachments or [],
        "mentions": list(mentions or []),
        "message_type": int(message_type or 0),
    }
    if msg_elements is not None:
        d["msg_elements"] = msg_elements
    if parallel_message is not None:
        d["parallel_message"] = parallel_message
    if group:
        d["group_openid"] = group
        d["author"] = {"member_openid": user or "MEMBER_OPENID_0001",
                       "nickname": nickname or "", "username": nickname or "",
                       "member_nickname": nickname or "", "bot": bool(bot),
                       "member_role": "member"}
    else:
        d["author"] = {"user_openid": user or "USER_OPENID_0001",
                       "bot": bool(bot)}
    return d
