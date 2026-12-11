"""QQ 官方机器人事件解析。

官方事件与 OneBot 的差别（决定了这块必须重写）
---------------------------------------------
| 项 | OneBot | 官方 Bot |
|---|---|---|
| 会话标识 | 真实 QQ 号 / 群号 | **openid**（拿不到真实号码） |
| 发言人 | user_id + nickname | member_openid；**昵称字段不统一**（群 @ 事件实测带
  `member_nickname` + `username`，单聊只见 `nickname`），必须三个都试 |
| 群名 | 事件里有 group_name | **完全没有群名** |
| 自身消息 | message_sent 会回灌 | 不会，机器人收不到自己发的 |
| 表情 | face 段带 id | 没有 face 段，只有文本里的 emoji |
| 图片 | 段里有 url | attachments 数组 |

因此：会话名只能退化显示 openid 短码，除非用户在页面上手动改名。
"""

from __future__ import annotations

import re
import time
from datetime import datetime

from compat import clean_text, hard_wrap

# 文本里的 @ 标记：<@!abcdef> 或 <@abcdef>
_MENTION = re.compile(r"<@!?[0-9A-Za-z_-]+>")
# 部分客户端会塞 <emoji:xx> 之类的占位
_EMOJI_TAG = re.compile(r"<emoji:[^>]*>")

_IMG_TYPES = ("image/",)
# markdown 图片：![alt](url) —— 群里别的机器人（实测 AL_1S）用 markdown 回图，
# 图不在 attachments 里，只在这个语法中。不抓出来，手机端就只剩一坨文字。
_MD_IMG = re.compile(r"!\[[^\]]*\]\(\s*(https?://[^\s)]+)\s*\)")


def parse_ts(raw) -> int:
    """官方时间戳是 ISO8601（2026-11-28T10:00:00+08:00），也可能给毫秒数。"""
    if raw is None:
        return int(time.time())
    if isinstance(raw, (int, float)):
        v = int(raw)
        # 13 位是毫秒
        return v // 1000 if v > 10 ** 11 else v
    text = str(raw).strip()
    if not text:
        return int(time.time())
    if text.isdigit():
        v = int(text)
        return v // 1000 if v > 10 ** 11 else v
    # 2026-11-28T10:00:00+08:00 / 2026-11-28T10:00:00.000+08:00 / ...Z
    cleaned = text.replace("Z", "+00:00")
    cleaned = re.sub(r"\.\d+", "", cleaned)
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(cleaned, fmt).timestamp())
        except ValueError:
            continue
    return int(time.time())


def clean_content(text: str) -> str:
    """去掉 @ 标记与 emoji 占位标签，保留正文与正文里的 Unicode emoji。"""
    t = _MENTION.sub("", _EMOJI_TAG.sub("", text or ""))
    return clean_text(t)


def _short(openid: str, n: int = 6) -> str:
    s = str(openid or "")
    return s[-n:] if len(s) > n else s


def classify_attachments(items) -> list[dict]:
    """把 attachments 分成图片/语音/视频/文件。返回 [{url, kind}]。"""
    out: list[dict] = []
    for it in (items or []) if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        ctype = str(it.get("content_type") or "").lower()
        if ctype.startswith(_IMG_TYPES) or str(it.get("filename") or "").lower().endswith(
                (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")):
            kind = "image"
        elif "voice" in ctype or "audio" in ctype:
            kind = "voice"
        elif "video" in ctype:
            kind = "video"
        else:
            kind = "file"
        out.append({"url": url, "kind": kind, "name": str(it.get("filename") or "")})
    return out


def _label_for(kind: str) -> str:
    return {"voice": "[语音]", "video": "[视频]", "file": "[文件]"}.get(kind, "[图片]")


def _display_name(author: dict) -> str:
    """取发言人显示名。官方在不同事件里给的字段不一样，按实测优先级兜底：

    GROUP_AT_MESSAGE_CREATE 实测（2026-11-28）带 member_nickname + username；
    单聊事件目前只见 nickname。三个都试，取到哪个算哪个。
    """
    for key in ("nickname", "member_nickname", "username"):
        val = str(author.get(key) or "").strip()
        if val:
            return val
    return ""


def mentions_of(data: dict) -> list[dict]:
    """把 mentions 规范化。**这是判断「有没有 @ 机器人」的唯一可靠判据。**

    实测（2026-12-11，真群真事件）：
    - 群开了「接收全部消息」后，连 @ 机器人都走 `GROUP_MESSAGE_CREATE`，
      `GROUP_AT_MESSAGE_CREATE` 根本不出现 → 不能只认事件名；
    - content 里保留 `<@openid>` 原文（文档说 GROUP_AT 会剥前缀，全量事件不剥）；
    - QQ 偶尔把 `<@openid>` 改写成纯文本 `[@名字]` → **正则必漏**；
    - `mentions[].is_you` 精确到布尔，@ 别的 bot 时是 False，不会误触发。
    所以判定顺序：mentions.is_you ＞ 事件名；不解析 content。
    """
    out: list[dict] = []
    raw = data.get("mentions") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return out
    for m in raw:
        if not isinstance(m, dict):
            continue
        out.append({
            "openid": str(m.get("member_openid") or m.get("id") or ""),
            "name": clean_text(str(m.get("member_nickname")
                                   or m.get("username") or ""))[:16],
            "is_you": bool(m.get("is_you")),
            "bot": bool(m.get("bot")),
            "scope": str(m.get("scope") or ""),      # all / single
        })
    return out


def parse_event(name: str, data: dict, text_limit: int = 500) -> dict | None:
    """把 WS 事件规范化成 store.put_message 能吃的结构。

    只处理会产生消息的事件；入群/好友变更等返回 None（但调用方可能另外处理）。
    """
    if not isinstance(data, dict):
        return None
    ev = str(name or "")
    if ev not in ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE",
                  "GROUP_MESSAGE_CREATE"):
        return None
    msg_id = str(data.get("id") or "").strip()
    if not msg_id:
        return None
    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    ts = parse_ts(data.get("timestamp"))
    at_list = mentions_of(data)

    if ev.startswith("GROUP"):
        gid = str(data.get("group_openid") or "").strip()
        if not gid:
            return None
        kind, peer, conv = "group", gid, "g:" + gid
        sender_id = str(author.get("member_openid") or author.get("id") or "")
        nick = _display_name(author)
        sender_name = nick or ("群友" + _short(sender_id, 4))
        conv_name = ""                       # 官方不给群名，留空由页面回退
    else:
        uid = str(author.get("user_openid") or author.get("id") or "").strip()
        if not uid:
            return None
        kind, peer, conv = "c2c", uid, "u:" + uid
        sender_id = uid
        nick = _display_name(author)
        sender_name = nick or ("用户" + _short(uid, 4))
        conv_name = ""

    text = clean_content(str(data.get("content") or ""))
    atts = classify_attachments(data.get("attachments"))
    images = [a for a in atts if a["kind"] == "image"]
    # markdown 图片（别的机器人常用）：抽成图片附件，正文里留 [图片] 占位
    for url in _MD_IMG.findall(str(data.get("content") or "")):
        if all(a.get("url") != url for a in images):
            images.append({"url": url, "kind": "image"})
    text = _MD_IMG.sub(" ", text)
    # 非图片附件在正文里留占位；图片交给渲染层出图
    extra = [_label_for(a["kind"]) for a in atts if a["kind"] != "image"]
    if images:
        text = (text + " [图片]").strip() if text.strip() else "[图片]"
    if extra:
        text = (text + " " + "".join(extra)).strip()
    if not text:
        text = "[消息]"
    if len(text) > text_limit:
        text = text[:max(1, text_limit - 1)] + "…"
    text = hard_wrap(text)
    if len(text) > text_limit:
        text = text[:max(1, text_limit - 1)] + "…"

    return {
        "msg_id": msg_id,
        "conv": conv,
        "conv_name": conv_name,
        "kind": kind,
        "peer": peer,
        "sender_id": sender_id,
        "sender_name": clean_text(sender_name)[:16] or "?",
        "is_self": 0,                        # 机器人收不到自己发的消息
        "text": text,
        "images": images,
        "ts": ts,
        "ev": str(name or ""),               # 事件名：区分 @ 触发与群全量
        # @ 判定：群场景下 mentions.is_you 最可靠（实测），事件名只作兼容兜底。
        # 未开全量模式的群才会推 GROUP_AT_MESSAGE_CREATE，此时 content 已被剥离 @。
        "at_me": 1 if (ev.startswith("GROUP") and (
            ev == "GROUP_AT_MESSAGE_CREATE"
            or any(m["is_you"] for m in at_list))) else 0,
        "at_list": at_list,
        # 群里**别的**机器人（is_you=False 且 bot=True）。调用方据此自动学名册，
        # 这样「@凯伊 / @AL_1S」的目标 openid 不用写进配置、更不用进仓库。
        "at_bots": [{"openid": m["openid"], "name": m["name"]}
                    for m in at_list if m["bot"] and not m["is_you"]],
        # 群里其他机器人（实测 author.bot=True）。只标记、不过滤。
        "bot_sender": 1 if author.get("bot") else 0,
    }


def is_pingable(name: str, data: dict) -> bool:
    """判断这条事件是否值得提示（入群、加好友）。"""
    if str(name) in ("GROUP_ADD_ROBOT", "FRIEND_ADD"):
        return True
    return False


def conv_of_event(name: str, data: dict) -> str:
    """从事件里推导会话键，入群/加好友事件用。"""
    if not isinstance(data, dict):
        return ""
    gid = str(data.get("group_openid") or "").strip()
    if gid:
        return "g:" + gid
    uid = str(data.get("openid") or data.get("user_openid") or "").strip()
    if uid:
        return "u:" + uid
    return ""
