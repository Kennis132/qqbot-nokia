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
# QQ 小表情的原始标签（实测群事件里出现 <faceType=6,faceId="0",ext="...">）。
# 它不是正文，功能机上会原样显示成一串乱码，必须在入库/渲染前去掉。
_FACE_TAG = re.compile(r"<faceType=[^>]*>", re.I)

_IMG_TYPES = ("image/",)
# markdown 图片：![alt](url) —— 群里别的机器人（实测 AL_1S）用 markdown 回图，
# 图不在 attachments 里，只在这个语法中。不抓出来，手机端就只剩一坨文字。
_MD_IMG = re.compile(r"!\[[^\]]*\]\(\s*(https?://[^\s)]+)\s*\)")

_IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".flv")
_VOICE_EXTS = (".silk", ".amr", ".mp3", ".wav", ".ogg", ".m4a", ".aac")

# 合并转发「聊天记录」的模板文本（官方渲染，实测见 GitHub issue）：
#   [附件1] 类型:图片 文件名:xxx.jpg 尺寸:1008x2232 大小:311.5KB URL:https://…
# 240px 页面塞不下长 URL，抽成附件并原地留 [图片]/[视频]/[文件] 占位。
_TPL_ATT_LINE = re.compile(r"^\s*\[附件\d+\]", re.I)
_TPL_URL = re.compile(r"URL:\s*(https?://\S+)", re.I)
_KIND_LABEL = {"image": "[图片]", "video": "[视频]", "voice": "[语音]", "file": "[文件]"}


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
    """去掉 @ 标记、emoji 占位与 QQ face 标签，保留正文与 Unicode emoji。"""
    t = _MENTION.sub("", _EMOJI_TAG.sub("", _FACE_TAG.sub("", text or "")))
    return clean_text(t)


def _short(openid: str, n: int = 6) -> str:
    s = str(openid or "")
    return s[-n:] if len(s) > n else s


def _cover_url(it: dict) -> str:
    """视频附件若自带封面字段就优先用封面（官方文档没写，防将来/客户端加字段）。"""
    for key in ("cover", "cover_url", "thumb", "thumb_url", "preview",
                "pic", "pic_url"):
        val = it.get(key)
        if isinstance(val, dict):
            val = val.get("url")
        if isinstance(val, str) and val.strip().startswith(("http://", "https://")):
            return val.strip()
    return ""


def classify_attachments(items) -> list[dict]:
    """把 attachments 分成图片/语音/视频/文件。返回 [{url, kind, name?}]。"""
    out: list[dict] = []
    for it in (items or []) if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        ctype = str(it.get("content_type") or "").lower()
        name = str(it.get("filename") or "")
        low = name.lower()
        if ctype.startswith(_IMG_TYPES) or low.endswith(_IMG_EXTS):
            kind = "image"
        elif "video" in ctype or low.endswith(_VIDEO_EXTS):
            kind = "video"
        elif "voice" in ctype or "audio" in ctype or low.endswith(_VOICE_EXTS):
            kind = "voice"
        else:
            kind = "file"
        rec = {"url": url, "kind": kind, "name": name}
        if kind == "video":
            cover = _cover_url(it)
            if cover and cover != url:
                rec["thumb"] = cover
        out.append(rec)
    return out


def _label_for(kind: str) -> str:
    return _KIND_LABEL.get(kind, "[图片]")


def _scan_template_attachments(text: str) -> tuple[str, list[dict]]:
    """把聊天记录模板里的 `[附件N] … URL:…` 行抽成附件，长 URL 不留正文。"""
    if "[附件" not in (text or ""):
        return text, []
    lines: list[str] = []
    atts: list[dict] = []
    for line in (text or "").splitlines():
        if _TPL_ATT_LINE.match(line):
            m = _TPL_URL.search(line)
            if m:
                url = m.group(1).rstrip(".,;)]}>，。；）).")
                if url.startswith(("http://", "https://")):
                    low = line.lower()
                    if "图片" in line or "image" in low:
                        kind = "image"
                    elif "视频" in line or "video" in low:
                        kind = "video"
                    elif "语音" in line or "voice" in low or "audio" in low:
                        kind = "voice"
                    else:
                        kind = "file"
                    atts.append({"url": url, "kind": kind, "name": ""})
                    indent = line[:len(line) - len(line.lstrip())]
                    lines.append(indent + _KIND_LABEL.get(kind, "[文件]"))
                    continue
        lines.append(line.rstrip())
    return "\n".join(lines), atts


def _merge_atts(*groups) -> list[dict]:
    """按 URL 去重并按首次出现顺序合并附件。"""
    out: list[dict] = []
    seen: set[str] = set()
    for group in groups:
        for a in group or []:
            if not isinstance(a, dict):
                continue
            url = str(a.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            out.append(a)
    return out


def _append_text(parts: list[str], text: str) -> None:
    """追加文本片段，去掉包含关系（官方模板常父子重复下发同一段）。"""
    s = (text or "").strip()
    if not s:
        return
    for i, old in enumerate(parts):
        if s in old:
            return
        if old in s:
            parts[i] = s
            return
    parts.append(s)


def _collect_elements(items, depth: int = 0) -> tuple[list[str], list[dict]]:
    """递归解析 msg_elements（102 聊天记录 / 103 引用消息 / 嵌套转发）。

    官方把合并转发渲染成模板文本放在 `content` 里（=== 消息 N === / [消息内容] /
    [发送者] / --- 第N条 ---），并可能递归嵌套 `msg_elements`。模板文本原样保留，
    只把内含的长附件 URL 抽出来走媒体管线。
    """
    texts: list[str] = []
    atts: list[dict] = []
    if not isinstance(items, list) or depth > 5:
        return texts, atts
    for el in items:
        if not isinstance(el, dict):
            continue
        el_raw = str(el.get("content") or "")
        # 元素正文里的 markdown 图片也抽出来（别的机器人引用/转发时常见）
        for url in _MD_IMG.findall(el_raw):
            if all(a.get("url") != url for a in atts):
                atts.append({"url": url, "kind": "image", "name": ""})
        content, inline = _scan_template_attachments(
            clean_content(_MD_IMG.sub(" ", el_raw)))
        atts.extend(inline)
        atts.extend(classify_attachments(el.get("attachments")))
        _append_text(texts, content)
        nested = el.get("msg_elements")
        if isinstance(nested, list) and nested:
            n_texts, n_atts = _collect_elements(nested, depth + 1)
            for t in n_texts:
                _append_text(texts, t)
            atts.extend(n_atts)
        # 元素里偶尔还嵌一层 parallel_message（与顶层同构，含 msg_nodes）
        pm = el.get("parallel_message")
        if isinstance(pm, dict):
            p_texts, p_atts = _collect_parallel(pm, depth + 1)
            for t in p_texts:
                _append_text(texts, t)
            atts.extend(p_atts)
    return texts, atts


def _collect_parallel(pm, depth: int = 0) -> tuple[list[str], list[dict]]:
    """解析 parallel_message（官方引用/合并转发的并行消息体，节点在 msg_nodes）。

    实测 2026-12-25 的 103 引用事件：同一段被引正文既出现在
    msg_elements[0].content，也出现在 parallel_message.msg_nodes[0].content；
    `_append_text` 会按包含关系去重，不会显示两遍。只认 msg_elements 时，
    如果某类事件把内容只放在 parallel_message 里就会整条丢失。
    """
    if not isinstance(pm, dict) or depth > 5:
        return [], []
    nodes = pm.get("msg_nodes")
    if not isinstance(nodes, list) or not nodes:
        return [], []
    return _collect_elements(nodes, depth)


def _join_texts(a: str, b: str) -> str:
    a, b = (a or "").strip(), (b or "").strip()
    if not a:
        return b
    if not b or b in a:
        return a
    if a in b:
        return b
    return a + "\n" + b


def _tidy_template(text: str) -> str:
    """压掉模板缩进与空行，240px 屏幕没余量。"""
    return "\n".join(ln.strip() for ln in (text or "").splitlines() if ln.strip())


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


def parse_event(name: str, data: dict, text_limit: int = 500,
                forward_limit: int = 0) -> dict | None:
    """把 WS 事件规范化成 store.put_message 能吃的结构。

    只处理会产生消息的事件；入群/好友变更等返回 None（但调用方可能另外处理）。
    102=聊天记录（合并转发）/ 103=引用消息 的内容在 msg_elements 里，必须递归取，
    否则页面上就只剩一个空占位（实测模板文本见 _collect_elements）。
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
    try:
        mtype = int(data.get("message_type") or 0)
    except (TypeError, ValueError):
        mtype = 0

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

    raw_content = str(data.get("content") or "")
    text = clean_content(raw_content)
    text, base_inline = _scan_template_attachments(text)
    if mtype == 102:
        # 实测 2026-12-18：聊天记录（102）的模板**直接在 content 里**，不一定带
        # msg_elements。模板行抽掉 URL 后残留空行，240px 屏幕会被撑出一堆空白。
        text = _tidy_template(text)
    atts = classify_attachments(data.get("attachments"))
    all_atts = _merge_atts(atts, base_inline)
    # markdown 图片（别的机器人常用）：抽成图片附件，正文里留 [图片] 占位
    for url in _MD_IMG.findall(raw_content):
        if all(a.get("url") != url for a in all_atts):
            all_atts.append({"url": url, "kind": "image", "name": ""})
    text = _MD_IMG.sub(" ", text)

    # 合并转发 / 引用消息：内容在 msg_elements（递归）或 parallel_message 的
    # msg_nodes 里，可能含模板文本与附件。两处都要取，再按文本去重。
    elem_texts, elem_atts = _collect_elements(data.get("msg_elements"))
    p_texts, p_atts = _collect_parallel(data.get("parallel_message"))
    for t in p_texts:
        _append_text(elem_texts, t)
    elem_atts = _merge_atts(elem_atts, p_atts)
    all_atts = _merge_atts(all_atts, elem_atts)
    elem_text = _tidy_template("\n".join(elem_texts))
    if elem_text:
        if mtype == 102:
            text = _join_texts(text, elem_text)
            if "聊天记录" not in text[:30]:
                text = "[聊天记录]\n" + text
        elif mtype == 103:
            # 引用：先显示回复正文，再附被引用内容；没正文时也要标明这是引用
            # （实测 103 可能只有 face 标签 + 被引内容，face 去掉后正文为空）。
            if not text.strip():
                text = "[引用] " + elem_text
            elif elem_text not in text:
                text = text + "\n[引用] " + elem_text
            else:
                text = _join_texts(text, elem_text)
        else:
            text = _join_texts(text, elem_text)

    media_items = [a for a in all_atts if a["kind"] in ("image", "video")]
    images = [a for a in media_items if a["kind"] == "image"]
    videos = [a for a in media_items if a["kind"] == "video"]
    # 非图片/视频附件在正文里留占位
    for a in all_atts:
        if a["kind"] in ("image", "video"):
            continue
        label = _label_for(a["kind"])
        if label not in text:
            text = (text + " " + label).strip()
    # 图片/视频也留一个占位（模板文本里已带 [图片] 就不重复）
    if images and "[图片]" not in text:
        text = (text + " [图片]").strip() if text.strip() else "[图片]"
    if videos and "[视频]" not in text:
        text = (text + " [视频]").strip() if text.strip() else "[视频]"
    if not text:
        text = "[消息]"
    limit = max(1, int(text_limit or 500))
    if mtype in (102, 103):
        fl = int(forward_limit or 0)
        if fl > 0:
            limit = max(limit, fl)
    if len(text) > limit:
        text = text[:max(1, limit - 1)] + "…"
    text = hard_wrap(text)
    if len(text) > limit:
        text = text[:max(1, limit - 1)] + "…"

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
        "videos": videos,
        "media_items": media_items,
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
