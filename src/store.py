"""bot-nokia 消息与会话存储（SQLite，标准库）。

设计要点
- 一个连接 + 一把 RLock：ThreadingHTTPServer 的多线程共用一个连接时不会踩到
  "SQLite objects created in a thread can only be used in that same thread"。
- 消息以 message_id 为唯一键；官方 Bot 同一条消息**可能重复投递**，
  靠这个主键天然去重。
- 会话表是物化视图：列表页只读它，不做 JOIN，页体积和耗时都可控。
- **被动回复靠 last_inbound**：官方要求回复时带 msg_id，而窗口只有
  群 5 分钟 / 单聊 60 分钟。所以每条入站消息都要记住 (msg_id, ts)，
  发送时据此判断「还能不能被动回」。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    msg_id      TEXT PRIMARY KEY,
    conv        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    peer        TEXT NOT NULL,
    sender_id   TEXT DEFAULT '',
    sender_name TEXT DEFAULT '',
    is_self     INTEGER DEFAULT 0,
    text        TEXT NOT NULL,
    media       TEXT DEFAULT '',
    ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv_ts ON messages(conv, ts, msg_id);

CREATE TABLE IF NOT EXISTS media (
    key     TEXT PRIMARY KEY,
    url     TEXT DEFAULT '',
    kind    TEXT DEFAULT '',
    state   TEXT DEFAULT 'new',
    w       INTEGER DEFAULT 0,
    h       INTEGER DEFAULT 0,
    ts      INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conversations (
    conv       TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    peer       TEXT NOT NULL,
    name       TEXT DEFAULT '',
    unread     INTEGER DEFAULT 0,
    last_ts    INTEGER DEFAULT 0,
    last_text  TEXT DEFAULT '',
    last_from  TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_conv_last ON conversations(last_ts DESC);

CREATE TABLE IF NOT EXISTS contacts (
    kind    TEXT NOT NULL,
    peer    TEXT NOT NULL,
    name    TEXT DEFAULT '',
    updated INTEGER DEFAULT 0,
    PRIMARY KEY (kind, peer)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT DEFAULT ''
);

-- 群内其它机器人的名册：**自动学习**，不写进配置/仓库。
-- 来源是真实事件 mentions[] 里 bot=True 的那一项（openid + 名字）。
-- 为什么要落库而不是配置：openid 属于群成员标识，进仓库就是泄露；
-- 而且新机器人进群后无需改配置，@ 一次就学会了。
CREATE TABLE IF NOT EXISTS bots (
    openid   TEXT PRIMARY KEY,
    name     TEXT DEFAULT '',
    conv     TEXT DEFAULT '',
    cnt      INTEGER DEFAULT 1,
    seen     INTEGER DEFAULT 0
);

-- 消息收藏：把某条消息（文字快照 + 图片副本）固定保存到服务端本地。
-- 图片副本放 data/favorites/，与 data/media/ 完全分开 —— 媒体缓存清理、
-- 或 QQ 临时图片链接过期后，收藏里的图仍然可读。
CREATE TABLE IF NOT EXISTS favorites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id      TEXT NOT NULL UNIQUE,
    conv        TEXT DEFAULT '',
    sender_name TEXT DEFAULT '',
    is_self     INTEGER DEFAULT 0,
    orig_ts     INTEGER DEFAULT 0,
    text        TEXT DEFAULT '',
    created_ts  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fav_created ON favorites(created_ts DESC, id DESC);

CREATE TABLE IF NOT EXISTS favorite_files (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    fav_id  INTEGER NOT NULL,
    ord     INTEGER DEFAULT 0,
    name    TEXT NOT NULL,
    kind    TEXT DEFAULT 'image',
    w       INTEGER DEFAULT 0,
    h       INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_favfile_fav ON favorite_files(fav_id, ord);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(p), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            self._migrate()
            self._db.commit()

    def _migrate(self) -> None:
        """给已有库补列，再补依赖新列的索引。

        顺序很关键：`CREATE TABLE IF NOT EXISTS` 不会给老表加列，
        而 `CREATE INDEX ... ON messages(media)` 在列还不存在时会直接抛
        `no such column: media`。所以索引不能写在 _SCHEMA 里，
        必须等补列之后再建。
        """
        try:
            cols = {str(r["name"]) for r in
                    self._db.execute("PRAGMA table_info(messages)").fetchall()}
        except sqlite3.Error:
            return
        if "media" not in cols:
            try:
                self._db.execute(
                    "ALTER TABLE messages ADD COLUMN media TEXT DEFAULT ''")
            except sqlite3.Error:
                pass
        # ev = 触发这条消息的事件名。@ 消息与群全量消息都能入库，
        # 只有事件名能区分它们，否则「群里没 @ 到底收不收得到」永远查不清。
        if "ev" not in cols:
            try:
                self._db.execute(
                    "ALTER TABLE messages ADD COLUMN ev TEXT DEFAULT ''")
            except sqlite3.Error:
                pass
        try:
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_msg_media ON messages(media)")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ------------------------------------------------------------ 消息

    def has(self, msg_id: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT 1 FROM messages WHERE msg_id=?",
                                   (str(msg_id),)).fetchone()
            return row is not None

    def put_message(self, msg: dict, unread_delta: int = 0) -> bool:
        """写一条消息。返回 True 表示确实是新消息（未被去重）。

        同时把会话摘要更新掉。unread_delta 由调用方决定：
        实时上报 +1，历史补拉 0，自己发的 0。
        """
        mid = str(msg.get("msg_id") or "").strip()
        if not mid:
            return False
        conv = str(msg.get("conv") or "")
        if not conv:
            return False
        try:
            ts = int(msg.get("ts") or time.time())
        except (TypeError, ValueError):
            ts = int(time.time())
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO messages"
                "(msg_id,conv,kind,peer,sender_id,sender_name,is_self,text,media,ts,ev) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (mid, conv, str(msg.get("kind") or "private"),
                 str(msg.get("peer") or ""), str(msg.get("sender_id") or ""),
                 str(msg.get("sender_name") or ""),
                 1 if msg.get("is_self") else 0,
                 str(msg.get("text") or ""), str(msg.get("media") or ""), ts,
                 str(msg.get("ev") or "")),
            )
            inserted = cur.rowcount > 0
            if inserted:
                self._bump_conv(
                    conv=conv,
                    kind=str(msg.get("kind") or "private"),
                    peer=str(msg.get("peer") or ""),
                    name=str(msg.get("conv_name") or ""),
                    last_ts=ts,
                    last_text=str(msg.get("text") or ""),
                    last_from=str(msg.get("sender_name") or ""),
                    unread_delta=int(unread_delta or 0),
                )
            else:
                # 老库里这条消息可能是升级前存的：那时只存了 `[图片]` 占位，
                # media 为空。重拉历史时把 media 回填上去，否则图片永远显示不出来。
                new_media = str(msg.get("media") or "")
                if new_media:
                    self._db.execute(
                        "UPDATE messages SET media=? WHERE msg_id=? "
                        "AND (media IS NULL OR media='')",
                        (new_media, mid))
            self._db.commit()
            return inserted

    def _bump_conv(self, conv: str, kind: str, peer: str, name: str,
                   last_ts: int, last_text: str, last_from: str,
                   unread_delta: int) -> None:
        """调用方已持锁。只在新消息时间不早于现有摘要时覆盖摘要。"""
        # 私聊会话名用对方昵称：官方没有通讯录接口，第一次说话时的昵称就是唯一来源。
        # 群聊绝不能这么干——群消息的 sender 是群成员，不是群名。
        if not name and kind == "c2c" and last_from and last_from != "我":
            name = last_from
        row = self._db.execute("SELECT * FROM conversations WHERE conv=?",
                               (conv,)).fetchone()
        if row is None:
            self._db.execute(
                "INSERT INTO conversations"
                "(conv,kind,peer,name,unread,last_ts,last_text,last_from) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (conv, kind, peer, name, max(0, unread_delta), last_ts,
                 last_text, last_from),
            )
            return
        new_unread = max(0, int(row["unread"] or 0) + unread_delta)
        # 会话名要稳定：私聊里不同消息的 sender.nickname 可能不一样，
        # 让新消息覆盖旧名会把「阿明」变成「群友10001」。只有通讯录刷新
        # 走 set_conv_name() 显式改名。
        new_name = row["name"] or name or ""
        if int(last_ts or 0) >= int(row["last_ts"] or 0):
            self._db.execute(
                "UPDATE conversations SET name=?,unread=?,last_ts=?,last_text=?,"
                "last_from=? WHERE conv=?",
                (new_name, new_unread, last_ts, last_text, last_from, conv),
            )
        else:
            self._db.execute(
                "UPDATE conversations SET name=?,unread=? WHERE conv=?",
                (new_name, new_unread, conv),
            )

    def set_conv_name(self, conv: str, name: str) -> None:
        if not conv or not name:
            return
        with self._lock:
            row = self._db.execute("SELECT name FROM conversations WHERE conv=?",
                                   (conv,)).fetchone()
            if row is None:
                kind, peer = conv.split(":", 1) if ":" in conv else ("private", conv)
                self._db.execute(
                    "INSERT OR IGNORE INTO conversations"
                    "(conv,kind,peer,name,unread,last_ts,last_text,last_from) "
                    "VALUES(?,?,?,?,0,0,'','')",
                    (conv, "private" if kind == "p" else "group", peer, name),
                )
            else:
                self._db.execute("UPDATE conversations SET name=? WHERE conv=?",
                                 (name, conv))
            self._db.commit()

    def get_conv(self, conv: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM conversations WHERE conv=?",
                                   (conv,)).fetchone()
            return dict(row) if row else None

    def mark_read(self, conv: str) -> None:
        with self._lock:
            self._db.execute("UPDATE conversations SET unread=0 WHERE conv=?",
                             (conv,))
            self._db.commit()

    def messages(self, conv: str, limit: int, offset: int = 0) -> list[dict]:
        """取最近一页，返回时间正序（旧在上、新在下）。

        二级排序键必须是 `rowid`（入库顺序），**不能是 `msg_id`**：
        msg_id 是随机字符串，字典序与时间毫无关系 —— 入站是
        `ROBOT1.0_…`（大写 R 开头），本地发送是 `local-…`（小写 l 开头），
        `msg_id DESC` 会让 `local-` 永远排在 `ROBOT` 前面，
        同秒内「我发的消息」和「对方刚发的消息」必然错位（实测 2026-12-11）。
        rowid 自增且反映真实到达顺序，同秒多条也稳定，OFFSET 翻页不重复不漏。
        """
        limit = max(1, min(50, int(limit)))
        offset = max(0, int(offset))
        with self._lock:
            rows = self._db.execute(
                "SELECT rowid AS rid, * FROM messages WHERE conv=? "
                "ORDER BY ts DESC, messages.rowid DESC LIMIT ? OFFSET ?",
                (conv, limit, offset),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def message_by_rid(self, rid: int) -> dict | None:
        """按消息行号取一条（会话页收藏链接带的就是这个 rid）。"""
        with self._lock:
            row = self._db.execute(
                "SELECT rowid AS rid, * FROM messages WHERE rowid=?",
                (int(rid),)).fetchone()
        return dict(row) if row else None

    def message_count(self, conv: str | None = None) -> int:
        with self._lock:
            if conv:
                row = self._db.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE conv=?", (conv,)).fetchone()
            else:
                row = self._db.execute("SELECT COUNT(*) AS n FROM messages").fetchone()
            return int(row["n"])

    # ------------------------------------------------------------ 会话列表

    def conversations(self, limit: int, offset: int = 0,
                      pin_c2c: bool = True) -> list[dict]:
        """会话列表。pin_c2c=True 时私聊（一对一）整体置顶。

        为什么置顶：官方 Bot 的「优质一对一」就是私聊——它有唤醒通道（30 天可回），
        群里则受 @ 触发与主动消息无权限的限制。所以私聊是主入口，不该被群消息压下去。
        """
        limit = max(1, min(30, int(limit)))
        order = ("ORDER BY CASE kind WHEN 'c2c' THEN 0 ELSE 1 END, last_ts DESC, conv"
                 if pin_c2c else "ORDER BY last_ts DESC, conv")
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM conversations %s LIMIT ? OFFSET ?" % order,
                (limit, max(0, int(offset))),
            ).fetchall()
        return [dict(r) for r in rows]

    def conversation_count(self) -> int:
        with self._lock:
            return int(self._db.execute(
                "SELECT COUNT(*) AS n FROM conversations").fetchone()["n"])

    def unread_total(self) -> int:
        with self._lock:
            return int(self._db.execute(
                "SELECT COALESCE(SUM(unread),0) AS n FROM conversations"
            ).fetchone()["n"])

    # ------------------------------------------------------------ 通讯录

    def set_contacts(self, kind: str, items: list[dict]) -> None:
        now = int(time.time())
        with self._lock:
            self._db.execute("DELETE FROM contacts WHERE kind=?", (kind,))
            self._db.executemany(
                "INSERT OR REPLACE INTO contacts(kind,peer,name,updated) VALUES(?,?,?,?)",
                [(kind, str(x.get("peer") or ""), str(x.get("name") or ""), now)
                 for x in items if str(x.get("peer") or "")],
            )
            self._db.commit()

    def contacts(self, kind: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM contacts WHERE kind=? ORDER BY name, peer", (kind,)
            ).fetchall()
        return [dict(r) for r in rows]

    def peers(self, kind: str) -> list[dict]:
        """「已发现的会话」：官方没有通讯录接口，只能从会话表反推。

        kind 传 "group" / "c2c"。返回 [{peer, name}]，按名字排序。
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT peer, name FROM conversations WHERE kind=? "
                "ORDER BY name, peer", (str(kind),)).fetchall()
        return [{"peer": str(r["peer"] or ""), "name": str(r["name"] or "")}
                for r in rows if r["peer"]]

    def contact_name(self, kind: str, peer: str) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT name FROM contacts WHERE kind=? AND peer=?",
                (kind, str(peer)),
            ).fetchone()
        return (row["name"] if row else "") or ""

    # ------------------------------------------------------------ 图片

    def media_register(self, key: str, url: str, kind: str = "image") -> None:
        """登记一个待下载的图片。已登记过就不覆盖（避免重复入队）。"""
        if not key:
            return
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO media(key,url,kind,state,w,h,ts) "
                "VALUES(?,?,?,'new',0,0,?)",
                (key, str(url or ""), kind, int(time.time())),
            )
            self._db.commit()

    def media_get(self, key: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM media WHERE key=?",
                                   (key,)).fetchone()
        return dict(row) if row else None

    def media_mark(self, key: str, state: str, w: int = 0, h: int = 0) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE media SET state=?,w=?,h=? WHERE key=?",
                (str(state), int(w or 0), int(h or 0), key))
            self._db.commit()

    def media_counts(self) -> dict:
        with self._lock:
            rows = self._db.execute(
                "SELECT state, COUNT(*) AS n FROM media GROUP BY state").fetchall()
        out = {"new": 0, "ok": 0, "fail": 0}
        for r in rows:
            out[str(r["state"])] = int(r["n"])
        out["total"] = sum(int(r["n"]) for r in rows)
        return out

    # ------------------------------------------------------------ 被动回复
    # 官方 Bot 的回复必须带 msg_id（被动）或走主动消息（额度有限、多数机器人
    # 已被停投）。所以「这个会话最近一条入站消息」必须持久化，不能只放内存
    # —— 服务重启后 5 分钟内还可以继续被动回复。

    def set_last_inbound(self, conv: str, msg_id: str, ts: int) -> None:
        if not conv or not msg_id:
            return
        self.meta_set("inbound:" + conv, "%s|%d" % (msg_id, int(ts or 0)))

    def get_last_inbound(self, conv: str) -> tuple[str, int]:
        """返回 (msg_id, ts)；没有则 ("", 0)。"""
        raw = self.meta_get("inbound:" + str(conv or ""), "")
        if not raw or "|" not in raw:
            return "", 0
        mid, _, ts = raw.rpartition("|")
        try:
            return mid, int(ts)
        except ValueError:
            return mid, 0

    def clear_last_inbound(self, conv: str) -> None:
        """丢掉已过期的入站 msg_id。

        被动回复窗口过了以后这个 msg_id 永远发不出去；留着只会让每次发送
        都先撞一次 40034005 再降级——多一次无谓请求、多一条错误日志。
        """
        if not conv:
            return
        self.meta_del("inbound:" + str(conv))

    def next_seq(self, conv: str, msg_id: str) -> int:
        """同一 msg_id 的多次回复必须用不同 msg_seq，否则平台返回 40054005。"""
        key = "seq:%s:%s" % (conv, msg_id)
        with self._lock:
            try:
                cur = int(self.meta_get(key, "0") or 0)
            except ValueError:
                cur = 0
            nxt = cur + 1
            self.meta_set(key, str(nxt))
            return nxt

    def bump_seq(self, conv: str, msg_id: str, floor_value: int) -> int:
        """把 next_seq 的下限抬到 floor_value，返回下一次该用的值。

        用途：平台的 msg_seq 去重记录在**服务端**，本地计数可能落后于它
        （换机、重装、或用外部脚本发过）。一旦撞上 40054005，本地凭空猜不出来，
        只能跳到一个大到不可能撞的基数重试。
        """
        key = "seq:%s:%s" % (conv, msg_id)
        with self._lock:
            try:
                cur = int(self.meta_get(key, "0") or 0)
            except ValueError:
                cur = 0
            start = max(cur, int(floor_value or 0))
            self.meta_set(key, str(start + 1))
            return start + 1

    # ------------------------------------------------------------ 草稿
    # 零 JS 无法把点选的 emoji 塞进输入框，所以点表情时先存服务端，
    # 渲染时作为 input 的 value 回填。发出去后清掉。

    def get_draft(self, conv: str) -> str:
        return self.meta_get("draft:" + str(conv or ""), "")

    def set_draft(self, conv: str, text: str) -> None:
        if not conv:
            return
        self.meta_set("draft:" + conv, (text or "")[:500])

    def clear_draft(self, conv: str) -> None:
        if not conv:
            return
        with self._lock:
            self._db.execute("DELETE FROM meta WHERE key=?", ("draft:" + conv,))
            self._db.commit()

    # ------------------------------------------------------------ meta

    def meta_get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key=?",
                                   (key,)).fetchone()
        return (row["value"] if row else default) or default

    def meta_set(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._db.commit()

    def meta_del(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM meta WHERE key=?", (key,))
            self._db.commit()

    # ------------------------------------------------------------ bots

    def bot_learn(self, openid: str, name: str, conv: str = "") -> None:
        """把「事件里出现过的另一个机器人」记进名册。

        只从真实 mentions 里学，不猜：官方三元组 (member_openid, bot=True, is_you=False)
        已经是权威判据。名字优先用最新一次出现的（群昵称会改）。
        """
        oid = str(openid or "").strip()
        if not oid:
            return
        with self._lock:
            self._db.execute(
                "INSERT INTO bots(openid,name,conv,cnt,seen) VALUES(?,?,?,1,?) "
                "ON CONFLICT(openid) DO UPDATE SET "
                "name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE bots.name END,"
                "conv=CASE WHEN excluded.conv<>'' THEN excluded.conv ELSE bots.conv END,"
                "cnt=bots.cnt+1, seen=excluded.seen",
                (oid, str(name or "")[:16], str(conv or ""), int(time.time())),
            )
            self._db.commit()

    def bots(self, conv: str = "") -> list[dict]:
        """名册，按出现次数倒序。conv 非空时只返回该群见过的。"""
        sql = "SELECT openid,name,conv,cnt,seen FROM bots"
        args: tuple = ()
        if conv:
            sql += " WHERE conv=? OR conv=''"
            args = (str(conv),)
        sql += " ORDER BY cnt DESC, seen DESC"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [{"openid": str(r["openid"]), "name": str(r["name"] or ""),
                 "conv": str(r["conv"] or ""), "cnt": int(r["cnt"] or 0)}
                for r in rows]

    def bot_get(self, openid: str) -> dict:
        with self._lock:
            row = self._db.execute(
                "SELECT openid,name,conv,cnt FROM bots WHERE openid=?",
                (str(openid or ""),)).fetchone()
        if not row:
            return {}
        return {"openid": str(row["openid"]), "name": str(row["name"] or ""),
                "conv": str(row["conv"] or ""), "cnt": int(row["cnt"] or 0)}

    # ------------------------------------------------------------ 收藏

    def fav_find(self, msg_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM favorites WHERE msg_id=?", (str(msg_id or ""),)
            ).fetchone()
        return dict(row) if row else None

    def fav_create(self, msg: dict, text: str) -> int:
        """新建收藏记录，返回收藏 id；同一条消息（msg_id 唯一）不重复建。"""
        mid = str(msg.get("msg_id") or "")
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO favorites"
                "(msg_id,conv,sender_name,is_self,orig_ts,text,created_ts) "
                "VALUES(?,?,?,?,?,?,?)",
                (mid, str(msg.get("conv") or ""),
                 str(msg.get("sender_name") or ""),
                 1 if msg.get("is_self") else 0,
                 int(msg.get("ts") or 0), str(text or ""), int(time.time())),
            )
            row = self._db.execute(
                "SELECT id FROM favorites WHERE msg_id=?", (mid,)).fetchone()
            self._db.commit()
        return int(row["id"]) if row else 0

    def fav_add_file(self, fav_id: int, ordinal: int, name: str,
                     kind: str, w: int = 0, h: int = 0) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO favorite_files(fav_id,ord,name,kind,w,h) "
                "VALUES(?,?,?,?,?,?)",
                (int(fav_id), int(ordinal), str(name), str(kind or "image"),
                 int(w or 0), int(h or 0)))
            self._db.commit()

    def fav_files(self, fav_id: int) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM favorite_files WHERE fav_id=? "
                "ORDER BY ord ASC, id ASC", (int(fav_id),)).fetchall()
        return [dict(r) for r in rows]

    def fav_get(self, fav_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM favorites WHERE id=?", (int(fav_id),)).fetchone()
            if not row:
                return None
            files = self._db.execute(
                "SELECT * FROM favorite_files WHERE fav_id=? "
                "ORDER BY ord ASC, id ASC", (int(fav_id),)).fetchall()
        out = dict(row)
        out["files"] = [dict(r) for r in files]
        return out

    def fav_list(self, limit: int, offset: int = 0) -> list[dict]:
        """收藏列表，按收藏时间倒序。每条带 files（供列表显示首图/详情）。"""
        limit = max(1, min(30, int(limit)))
        offset = max(0, int(offset))
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM favorites ORDER BY created_ts DESC, id DESC "
                "LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            out: list[dict] = []
            for r in rows:
                d = dict(r)
                fs = self._db.execute(
                    "SELECT * FROM favorite_files WHERE fav_id=? "
                    "ORDER BY ord ASC, id ASC", (int(r["id"]),)).fetchall()
                d["files"] = [dict(x) for x in fs]
                out.append(d)
        return out

    def fav_count(self) -> int:
        with self._lock:
            return int(self._db.execute(
                "SELECT COUNT(*) AS n FROM favorites").fetchone()["n"])

    def fav_map(self, msg_ids: list[str]) -> dict[str, int]:
        """msg_id → 收藏 id。会话页据此显示「已收藏」而不是「收藏」。"""
        ids = [str(x) for x in (msg_ids or []) if str(x)]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        with self._lock:
            rows = self._db.execute(
                "SELECT id, msg_id FROM favorites WHERE msg_id IN (%s)" % marks,
                tuple(ids)).fetchall()
        return {str(r["msg_id"]): int(r["id"]) for r in rows}

    def fav_delete(self, fav_id: int) -> list[str]:
        """删除收藏记录与文件索引，返回要清理的文件名列表。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT name FROM favorite_files WHERE fav_id=?",
                (int(fav_id),)).fetchall()
            names = [str(r["name"]) for r in rows]
            self._db.execute("DELETE FROM favorite_files WHERE fav_id=?",
                             (int(fav_id),))
            self._db.execute("DELETE FROM favorites WHERE id=?", (int(fav_id),))
            self._db.commit()
        return names

    def stats(self) -> dict:
        with self._lock:
            msg = int(self._db.execute(
                "SELECT COUNT(*) AS n FROM messages").fetchone()["n"])
            favs = int(self._db.execute(
                "SELECT COUNT(*) AS n FROM favorites").fetchone()["n"])
        return {
            "messages": msg,
            "conversations": self.conversation_count(),
            "unread": self.unread_total(),
            "favorites": favs,
            "last_event": self.meta_get("last_event", "-"),
            "self_id": self.meta_get("self_id", ""),
        }
