"""QQ 官方机器人 WebSocket 客户端（标准库自实现 RFC6455）。

为什么自己写而不是装 websockets
------------------------------
官方网关只用一个 text 帧收发 JSON，没有二进制、没有复杂扩展。项目一贯零第三方
依赖（打包即用、不用 pip），所以实现握手 + 帧编解码 + 心跳 + 断线续传即可，
约 400 行，风险可控。真出兼容问题再退回 `pip install websockets` 只改这一层。

连接是**出站**的：本机在 NAT 后面也能跑，不需要公网 IP / 域名 / 回调地址，
这是官方 Bot 相比 Webhook 模式对本项目最大的优势。

三条必须遵守的协议细节
----------------------
1. 客户端发往服务器的帧**必须加掩码**，否则服务端会直接断开。
2. 收心跳 ack（op 11）才算活着；连续两个周期没 ack 就该主动重连。
3. seq 必须在**事件处理完之后**再记录，否则断线续传会跳过没保存的事件。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse

OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA

# 不该重试的关闭码：token 无效、intents 无权限、机器人被下架/封禁
_FATAL_CLOSE = {
    4004: "访问凭据无效（检查 AppID / Secret）",
    4013: "intents 参数无效",
    4014: "intents 无权限（可能没开通群聊能力）",
    4914: "机器人已下架，只能连沙箱环境",
    4915: "机器人已被封禁",
}


def _log(msg: str) -> None:
    sys.stderr.write("[ws %s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


class _WSConn:
    """最小 WebSocket 连接：握手 + 帧收发。只支持文本帧与 ping/pong。"""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise ValueError("不是 ws/wss 地址：%s" % url)
        self.host = parts.hostname or ""
        self.port = parts.port or (443 if parts.scheme == "wss" else 80)
        self.path = parts.path or "/"
        if parts.query:
            self.path += "?" + parts.query
        self.secure = parts.scheme == "wss"
        self._wlock = threading.Lock()
        self.sock: socket.socket | None = None
        self._buf = b""
        self._closed = False
        self._connect(timeout)

    # ---------------------------------------------------------- 握手

    def _connect(self, timeout: float) -> None:
        raw = socket.create_connection((self.host, self.port), timeout=timeout)
        if self.secure:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "User-Agent: bot-nokia/1.0\r\n"
            "\r\n" % (self.path, self.host, key)
        )
        raw.sendall(req.encode("ascii"))
        raw.settimeout(timeout)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = raw.recv(4096)
            if not chunk:
                raise ConnectionError("握手时连接被关闭")
            head += chunk
            if len(head) > 65536:
                raise ConnectionError("握手响应过大")
        header, _, rest = head.partition(b"\r\n\r\n")
        lines = header.decode("latin-1").split("\r\n")
        status = lines[0] if lines else ""
        if " 101 " not in status + " ":
            raise ConnectionError("握手被拒：%s" % status[:80])
        expect = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
        ).digest()).decode("ascii")
        if not any(l.lower().startswith("sec-websocket-accept:") and
                   l.split(":", 1)[1].strip() == expect for l in lines):
            raise ConnectionError("握手校验失败（Sec-WebSocket-Accept 不匹配）")
        self._buf = rest
        # 之后用阻塞读，靠 shutdown() 打断；心跳由独立线程负责
        raw.settimeout(None)
        self.sock = raw

    # ---------------------------------------------------------- 收发

    def _need(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(4096)            # type: ignore[union-attr]
            if not chunk:
                raise ConnectionError("连接已断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv_frame(self) -> tuple[int, bytes]:
        """返回 (opcode, payload)。处理分片，把续帧拼成完整消息。"""
        frag: list[bytes] = []
        frag_op = OP_TEXT
        while True:
            b0, b1 = self._need(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._need(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._need(8))[0]
            mask = self._need(4) if masked else b""
            payload = self._need(length) if length else b""
            if masked and payload:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == OP_CLOSE:
                code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
                raise _Closed(code, payload[2:].decode("utf-8", "replace"))
            if opcode == OP_PING:
                self.send(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CONT:
                frag.append(payload)
                if fin:
                    return frag_op, b"".join(frag)
                continue
            frag_op = opcode
            if fin:
                return opcode, payload
            frag = [payload]

    def send(self, opcode: int, payload: bytes = b"") -> None:
        with self._wlock:
            if self._closed or not self.sock:
                raise ConnectionError("连接已关闭")
            header = bytearray()
            header.append(0x80 | opcode)             # FIN + opcode
            mask = os.urandom(4)
            n = len(payload)
            if n < 126:
                header.append(0x80 | n)
            elif n <= 0xFFFF:
                header.append(0x80 | 126)
                header += struct.pack(">H", n)
            else:
                header.append(0x80 | 127)
                header += struct.pack(">Q", n)
            header += mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self.send(OP_TEXT, text.encode("utf-8"))

    def close(self) -> None:
        # 先发 close 帧再置位，否则 send() 里的 _closed 检查会把 close 帧也挡掉
        try:
            if self.sock:
                self.send(OP_CLOSE, struct.pack(">H", 1000))
        except Exception:                                # noqa: BLE001
            pass
        self._closed = True
        try:
            if self.sock:
                self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:                                # noqa: BLE001
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:                                # noqa: BLE001
            pass


class _Closed(Exception):
    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__("close %s %s" % (code, reason))
        self.code = code
        self.reason = reason


class BotWS:
    """网关长连接。start() 后由守护线程自动重连，事件通过 on_event 回调。"""

    def __init__(self, api, cfg: dict, on_event) -> None:
        self.api = api
        self.cfg = cfg
        self.on_event = on_event
        self.intents = int(cfg.get("intents") or 33554432)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._conn: _WSConn | None = None
        self._session_id = ""
        self._seq: int | None = None
        self._hb = 41250.0
        self._last_ack = 0.0
        self._hb_thread: threading.Thread | None = None
        self._hb_conn: _WSConn | None = None      # 心跳线程绑定的会话连接
        self.connected = False
        self.last_event_at = 0.0
        self.event_count = 0
        self.last_error = ""
        self.connect_count = 0

    # ---------------------------------------------------------- 生命周期

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="botws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        conn = self._conn
        if conn:
            conn.close()

    def status(self) -> dict:
        return {
            "connected": self.connected,
            "intents": self.intents,
            "session": (self._session_id[:8] + "…") if self._session_id else "",
            "events": self.event_count,
            "last_event": self.last_event_at,
            "connects": self.connect_count,
            "err": self.last_error or "-",
        }

    # ---------------------------------------------------------- 主循环

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self._session()
                backoff = 1.0                      # 正常结束，重置退避
            except _Closed as exc:
                code = exc.code
                self.connected = False
                if code in _FATAL_CLOSE:
                    self.last_error = "%s（%d）" % (_FATAL_CLOSE[code], code)
                    _log("致命关闭，停止重连：%s" % self.last_error)
                    return
                self.last_error = "连接关闭 %d" % code
                _log(self.last_error)
                if code in (4006, 4007, 4008, 4009) or code >= 4900:
                    self._session_id = ""          # 会话失效，重新 identify
                if code == 4008:
                    backoff = 60.0                 # 被限速
            except Exception as exc:               # noqa: BLE001
                self.connected = False
                if self._stop.is_set():
                    break                          # 主动停机，不是故障，别写假异常
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                _log("异常：%s" % self.last_error)
            finally:
                if self._conn:
                    self._conn.close()
                    self._conn = None
            if self._stop.is_set():
                break
            time.sleep(min(backoff, 30.0))
            backoff = min(backoff * 2, 30.0)

    def _session(self) -> None:
        ok, url, err = self.api.gateway()
        if not ok:
            self.last_error = err or "取网关失败"
            raise ConnectionError(self.last_error)
        conn = _WSConn(url, timeout=15)
        self._conn = conn
        # ① HELLO
        op, payload = conn.recv_frame()
        hello = json.loads(payload.decode("utf-8", "replace")) if payload else {}
        if hello.get("op") != 10:
            raise ConnectionError("首个包不是 HELLO（op=%s）" % hello.get("op"))
        self._hb = float((hello.get("d") or {}).get("heartbeat_interval") or 41250)
        # ② IDENTIFY 或 RESUME
        token = self.api.token()
        if not token:
            raise ConnectionError(self.api.last_error or "没有可用凭据")
        if self._session_id and self._seq is not None:
            conn.send_text(json.dumps({"op": 6, "d": {
                "token": "QQBot " + token, "session_id": self._session_id,
                "seq": self._seq}}, ensure_ascii=False))
            _log("尝试 resume（session=%s… seq=%s）"
                 % (self._session_id[:8], self._seq))
        else:
            conn.send_text(json.dumps({"op": 2, "d": {
                "token": "QQBot " + token, "intents": self.intents,
                "shard": [0, 1],
                "properties": {"$os": "windows", "$browser": "bot-nokia",
                               "$device": "bot-nokia"}}}, ensure_ascii=False))
        self.connect_count += 1
        self._last_ack = time.time()
        # ③ 收事件（心跳在收到 READY/RESUMED 之后由 _handle 启动）
        while not self._stop.is_set():
            op, payload = conn.recv_frame()
            if op != OP_TEXT:
                continue
            try:
                msg = json.loads(payload.decode("utf-8", "replace"))
            except (ValueError, UnicodeError):
                continue
            self._handle(msg)

    # ---------------------------------------------------------- 心跳

    def _start_heartbeat(self) -> None:
        """每个会话一个心跳线程。

        两个必须遵守的点（都是踩过的坑）：
        1. **只能在收到 READY / RESUMED 之后启动**。旧实现把 `self.connected`
           写进循环条件，而 identify 之后 connected 还是 False，线程创建即退出，
           → 一个心跳都没发 → 平台 60 秒后直接踢掉连接（实测 11:26:14→11:27:14）。
        2. 线程绑定**本会话的连接对象**（conn is self._conn），而不是全局状态。
           否则重连后旧线程会往新连接上按旧节奏乱发。
        """
        conn = self._conn
        if conn is None:
            return
        if self._hb_conn is conn and self._hb_thread and self._hb_thread.is_alive():
            return
        self._hb_conn = conn
        self._hb_thread = threading.Thread(target=self._beat, args=(conn,),
                                           name="botws-hb", daemon=True)
        self._hb_thread.start()

    def _beat(self, conn) -> None:
        debug = bool(self.cfg.get("ws_debug"))
        while not self._stop.is_set() and conn is self._conn:
            time.sleep(self._hb / 1000.0)
            if self._stop.is_set() or conn is not self._conn:
                return
            try:
                conn.send_text(json.dumps(
                    {"op": 1, "d": self._seq}, ensure_ascii=False))
                if debug:
                    _log("心跳 d=%s" % self._seq)
            except Exception:                        # noqa: BLE001
                return
            # 两个周期没 ack → 主动断开，交给主循环重连
            if time.time() - self._last_ack > (self._hb / 1000.0) * 2.5:
                _log("心跳无响应（%.0fs 没 ack），主动重建连接"
                     % (time.time() - self._last_ack))
                try:
                    conn.close()
                except Exception:                    # noqa: BLE001
                    pass
                return

        self._hb_thread = threading.Thread(target=beat, name="botws-hb", daemon=True)
        self._hb_thread.start()

    # ---------------------------------------------------------- 分发

    def _handle(self, msg: dict) -> None:
        op = msg.get("op")
        if op == 11:                                 # 心跳 ack
            self._last_ack = time.time()
            return
        if op == 0:                                  # Dispatch
            name = str(msg.get("t") or "")
            data = msg.get("d") if isinstance(msg.get("d"), dict) else {}
            if name == "READY":
                self._session_id = str(data.get("session_id") or "")
                self.connected = True
                self.last_error = ""
                _log("已就绪（session=%s…）" % self._session_id[:8])
                self._start_heartbeat()
            elif name == "RESUMED":
                self.connected = True
                self.last_error = ""
                _log("已恢复连接")
                self._start_heartbeat()
            if name and name not in ("READY", "RESUMED"):
                self.event_count += 1
                self.last_event_at = time.time()
                try:
                    self.on_event(name, data)
                except Exception as exc:             # noqa: BLE001
                    _log("事件处理异常 %s: %s" % (name, exc))
            # seq 必须在处理完之后记录：否则断线续传会跳过尚未保存的事件
            if isinstance(msg.get("s"), int):
                self._seq = msg["s"]
            return
        if op == 7:                                  # 服务器要求重连
            _log("服务端要求重连")
            raise ConnectionError("server requested reconnect")
        if op == 9:                                  # 会话失效
            resumable = bool(msg.get("d"))
            _log("会话失效（%s）" % ("可恢复" if resumable else "需重新鉴权"))
            if not resumable:
                self._session_id = ""
                self._seq = None
            raise ConnectionError("invalid session")
