"""240px 零 JS 页面渲染。

- CSS 只有一份源文件，渲染时内联进 <style>，页面不发第二次请求
- 所有链接/表单自动带访问令牌 t（功能机 Cookie 不可靠，令牌跟着 URL 走）
- query 里的 & 一律裸写：Opera Mini 4.4 不解码 &amp;
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import quote

import emoji as emo
from compat import (MAX_TOKEN_RUN, clip, esc, esc_attr, fmt_time,
                    hard_wrap, url_safe)

HERE = Path(__file__).resolve().parent
TPL_DIR = HERE / "templates"
CSS_FILE = HERE / "static" / "style.css"

_TOKEN = ""
_CSS_CACHE = ""
_EMOJI_PX = 20


def set_token(token: str) -> None:
    global _TOKEN
    _TOKEN = token or ""


def token() -> str:
    return _TOKEN


def set_emoji_px(px: int) -> None:
    global _EMOJI_PX
    try:
        _EMOJI_PX = max(8, min(40, int(px)))
    except (TypeError, ValueError):
        _EMOJI_PX = 20


# ---------------------------------------------------------------- 富文本

# 群里其他机器人（实测 AL_1S）回的是 **markdown**：`***加粗***`、```html 围栏、
# `![img](url)`、`>` 引用。直接塞进 240px 页面就是一堆星号和反引号。
# 这里只做「去标记、留内容」，不做真正的 markdown 排版（功能机不需要层级）。
_MD_FENCE = re.compile(r"```[A-Za-z0-9_+-]*\n?|```")
_MD_BOLD2 = re.compile(r"\*\*\*(.+?)\*\*\*", re.S)
_MD_BOLD1 = re.compile(r"\*\*(.+?)\*\*", re.S)
_MD_ITALIC = re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", re.S)
_MD_IMG2 = re.compile(r"!\[[^\]]*\]\(\s*[^)\s]+\s*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\(\s*([^)\s]+)\s*\)")
_MD_QUOTE = re.compile(r"(?m)^\s{0,3}>\s?")
_MD_HEAD = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MD_RULE = re.compile(r"(?m)^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")

# 旧库中可能还残留的官方标记（历史入库的事件没剥干净的 face 标签、@ 提及等）。
# 带换行的 face 标签也要清掉：`[^>]*` 可以跨行，不会把后半截标签留在页面上。
_LEGACY_MARKUP = re.compile(
    r"<faceType=[^>]*>|<@!?[0-9A-Za-z_-]+>|<emoji:[^>]*>", re.I)

# 正文里的 http/https 链接。只认 ASCII URL 字符，遇到中文标点/<>/@ 等就停，
# 这样不会把 `<@openid>` 之类标记吞进链接，也不会把后面的中文句子当成 URL。
_URL_RE = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)
_URL_FRAG_RE = re.compile(
    r"^[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+$")


def md_plain(text: str) -> str:
    """把 markdown 降级成纯文本（保留文字内容，去掉标记）。

    为什么不能只在「机器人发的消息」上做：库里没存 `bot_sender` 标记，
    而 markdown 标记出现在人类消息里也无伤大雅（星号本来也不是正文）。
    """
    t = text or ""
    if not t:
        return t
    t = _MD_FENCE.sub("", t)
    t = _MD_IMG2.sub("[图片]", t)
    # markdown 链接降级为「文字 + 原始 URL」，正文渲染时 URL 仍可点开
    t = _MD_LINK.sub(r"\1 \2", t)
    t = _MD_BOLD2.sub(r"\1", t)
    t = _MD_BOLD1.sub(r"\1", t)
    t = _MD_ITALIC.sub(r"\1", t)
    t = _MD_QUOTE.sub("", t)
    t = _MD_HEAD.sub("", t)
    t = _MD_RULE.sub("", t)
    return " ".join(t.split()) if "\n" not in t else "\n".join(
        " ".join(line.split()) for line in t.split("\n"))


def _drop_pic_placeholder(text: str) -> str:
    """删掉一个 `[图片]` 占位。整行只有占位时连行一起去掉，避免留空行。"""
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if "[图片]" in ln:
            rest = ln.replace("[图片]", "", 1)
            if rest.strip():
                lines[i] = rest
            else:
                del lines[i]
            break
    return "\n".join(lines)


def drop_pic_placeholders(text: str, n: int) -> str:
    """按图片张数删掉 `[图片]` 占位（收藏快照与聊天页同一规则）。"""
    for _ in range(max(0, int(n or 0))):
        text = _drop_pic_placeholder(text)
    return text


def _unwrap_wrapped_urls(text: str) -> str:
    """把 hard_wrap 折断的 URL 拼回来。

    功能机宽度按 40 字符硬折行，入库时 URL 会被切成每行 40 字符的块。
    渲染时如果直接链接化，只能得到半截链接；这里识别「行尾正好是 40 字符
    且包含 http(s)://」的 token，把后续连续的 URL 字符块接回同一行。
    """
    lines = (text or "").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        m = re.search(r"(\S+)$", line)
        tok = m.group(1) if m else ""
        low_tok = tok.lower()
        if ("http://" in low_tok or "https://" in low_tok) \
                and len(tok) == MAX_TOKEN_RUN:
            while i < len(lines):
                nxt = lines[i]
                if not nxt or nxt[0].isspace():
                    break
                mn = re.match(r"^(\S+)(.*)$", nxt)
                if not mn:
                    break
                frag, tail = mn.group(1), mn.group(2)
                if not _URL_FRAG_RE.match(frag):
                    break
                line += frag
                if len(frag) < MAX_TOKEN_RUN:
                    if tail.strip():
                        lines[i] = tail.lstrip()
                    else:
                        i += 1
                    break
                i += 1
        out.append(line)
    return "\n".join(out)


def _chunk_html(chunk: str, budget: int, counter: list) -> str:
    """普通文本块 → HTML：emoji 换成小图片，其余转义。"""
    out: list[str] = []
    for is_em, part in emo.split_emoji(chunk or ""):
        if not is_em:
            out.append(esc(part).replace("\n", "<br>"))
            continue
        if counter[0] >= budget or not emo.enabled():
            out.append("…")
            continue
        data = emo.png(part, _EMOJI_PX)
        if not data:
            out.append(esc(part))
            continue
        out.append('<img class="em" src="/e/%s.png" width="%d" height="%d" alt="%s">'
                   % (emo.hexcode(part), _EMOJI_PX, _EMOJI_PX, esc_attr(part)))
        counter[0] += 1
    return "".join(out)


def _link_label(u: str, limit: int = 30) -> str:
    """链接文字只显示短一截；完整 URL 放 href，避免长 URL 撑破 240px 版面。"""
    return u if len(u) <= limit else u[:max(1, limit - 1)] + "…"


def _split_url_match(raw: str) -> tuple[str, str]:
    """切掉 URL 末尾的句读/引号，返回 (url, trail)。"""
    url = raw
    while url and url[-1] in ".,;:!?":
        url = url[:-1]
    for left, right in ("()", "[]", "{}"):
        while url.endswith(right) and url.count(right) > url.count(left):
            url = url[:-1]
    return url, raw[len(url):]


def text_html(text: str, budget: int = 999, used: list | None = None) -> str:
    """文本 → HTML：链接变 <a>，emoji 换成小图片，其余转义。

    budget 是整页剩余可用的 emoji 图片数，used 是跨消息累计的列表（传同一个
    对象进来，函数会把本消息用掉的量加进去）。超预算的部分退化成 `…`，
    避免一页几十张图把 Opera Mini 拖死。
    """
    counter = used if used is not None else [0]
    # 历史上入库的 face 标签 / 提及标记在显示层也清一次（旧库数据无需迁移）。
    # 先拼回被硬折行拆断的 URL，再去掉标签：标签可能和 URL 同处一个 40 字 token。
    text = _LEGACY_MARKUP.sub("", _unwrap_wrapped_urls(text or ""))
    out: list[str] = []
    pos = 0
    for m in _URL_RE.finditer(text):
        if m.start() > pos:
            out.append(_chunk_html(text[pos:m.start()], budget, counter))
        url, trail = _split_url_match(m.group(0))
        if url and len(url) > len("http://"):
            out.append('<a href="%s">%s</a>' % (
                url_safe(url), esc(_link_label(url))))
        else:
            out.append(_chunk_html(m.group(0), budget, counter))
        if trail:
            out.append(_chunk_html(trail, budget, counter))
        pos = m.end()
    if pos < len(text):
        out.append(_chunk_html(text[pos:], budget, counter))
    return "".join(out)


def emoji_icon(ch: str, px: int = 20, link: str = "", cls: str = "ep") -> str:
    """表情面板里的一个 emoji：有链接就包成 <a>，否则只是图片。"""
    if not emo.enabled():
        return '<span class="%s">%s</span>' % (cls, esc(ch))
    src = "/e/%s.png" % emo.hexcode(ch)
    if not emo.png(ch, px):
        return '<span class="%s">%s</span>' % (cls, esc(ch))
    img = '<img src="%s" width="%d" height="%d" alt="%s" border="0">' % (
        src, px, px, esc(ch))
    if link:
        return '<a class="%s" href="%s">%s</a>' % (cls, url_safe(link), img)
    return '<span class="%s">%s</span>' % (cls, img)


def _css() -> str:
    global _CSS_CACHE
    if not _CSS_CACHE:
        try:
            _CSS_CACHE = CSS_FILE.read_text(encoding="utf-8").strip().replace("\n", "")
        except OSError:
            _CSS_CACHE = "body{width:234px;padding:3px}"
    return _CSS_CACHE


# ---------------------------------------------------------------- URL

def Q(**kw) -> str:
    """拼 query，& 保持裸符号；访问令牌自动带上。"""
    parts: list[str] = []
    if _TOKEN:
        parts.append("t=" + quote(_TOKEN, safe=""))
    for key, val in kw.items():
        if val is None or val == "":
            continue
        if key in ("k",):
            parts.append("%s=%s" % (key, quote(str(val), safe=":,")))
        elif key in ("pg", "r", "w"):
            parts.append("%s=%s" % (key, quote(str(val), safe="")))
        else:
            parts.append("%s=%s" % (key, quote(str(val), safe="")))
    return "&".join(parts)


def url(path: str, **kw) -> str:
    q = Q(**kw)
    return path + ("?" + q if q else "")


def a(href: str, text: str, cls: str = "") -> str:
    c = ' class="%s"' % cls if cls else ""
    return '<a%s href="%s">%s</a>' % (c, url_safe(href), esc(text))


def fill(tpl: str, title: str, body: str,
         refresh: int = 0, refresh_url: str = "") -> str:
    """把 body 套进模板。

    refresh > 0 时插入 meta refresh（零 JS 的"自动更新"）。属性值里的 & 裸写，
    与链接同一套规则：Opera Mini 4.4 不解码 &amp;，写成实体反而会让 URL 失效。
    """
    try:
        raw = (TPL_DIR / (tpl + ".html")).read_text(encoding="utf-8")
    except OSError:
        raw = ('<!DOCTYPE html><html><head><meta charset="utf-8">{{REFRESH}}'
               '<title>{{TITLE}}</title><style>{{CSS}}</style></head>'
               '<body>{{BODY}}</body></html>')
    meta = ""
    if refresh and int(refresh) > 0:
        content = str(int(refresh))
        if refresh_url:
            content += "; url=" + refresh_url
        meta = '<meta http-equiv="refresh" content="%s">' % content
    return (raw.replace("{{REFRESH}}", meta)
                .replace("{{TITLE}}", esc(title))
                .replace("{{CSS}}", _css())
                .replace("{{BODY}}", body))


def stamp() -> str:
    """防缓存用的时间戳（也用于"刷新"链接，强制 Mini 代理不复用旧页面）。"""
    return str(int(time.time()) % 100000)


def _head(title: str, sub: str = "") -> str:
    extra = (' <span class="dim">%s</span>' % esc(sub)) if sub else ""
    return '<div class="hd">%s%s</div>' % (a(url("/"), title), extra)


def _bar(cfg: dict, unread: int = 0) -> str:
    bits = [a(url("/"), "会话"), a(url("/p"), "已发现"), a(url("/fav"), "收藏"),
            a(url("/s"), "状态")]
    if unread:
        bits.append('<span class="un">未读 %d</span>' % int(unread))
    return '<div class="bar">%s</div>' % " · ".join(bits)


def _pager(path: str, page_no: int, pages: int, **kw) -> str:
    if pages <= 1:
        return ""
    bits = []
    if page_no > 1:
        bits.append(a(url(path, pg=page_no - 1, **kw), "上一页", "nb"))
    bits.append('<span class="dim">%d/%d</span>' % (page_no, pages))
    if page_no < pages:
        bits.append(a(url(path, pg=page_no + 1, **kw), "下一页", "nb"))
    return '<div class="nav">%s</div>' % " ".join(bits)


def _stamp() -> str:
    return stamp()


# ---------------------------------------------------------------- 页面

def notice_body(cfg: dict, message: str, detail: str = "",
                back: str | None = None) -> str:
    out = [_head(cfg.get("title") or "QQ 轻聊", "提示")]
    out.append('<div class="err">%s</div>' % esc(message))
    if detail:
        out.append('<p class="dim">%s</p>' % esc(detail))
    out.append('<div class="nav">%s</div>' % a(back or url("/"), "返回"))
    return "".join(out)


def auth_body(cfg: dict, wrong: bool = False) -> str:
    out = ['<div class="hd">%s</div>' % esc(cfg.get("title") or "QQ 轻聊")]
    if wrong:
        out.append('<div class="err">口令不对，再试一次。</div>')
    out.append('<p>需要访问口令。</p>')
    # 口令页绝不能带 t：未鉴权用户能直接读 HTML，带了就等于把令牌送出去
    out.append('<form method="post" action="/auth">')
    out.append('<input type="password" class="txt" name="code" maxlength="40">')
    out.append('<input type="submit" class="btn" value="进入">')
    out.append("</form>")
    out.append('<p class="dim">口令在电脑端 data/config.json 设置；'
               '不要在 Opera Mini 代理里输长期密码。</p>')
    return "".join(out)


def home_body(cfg: dict, convs: list[dict], unread: int,
              page_no: int, pages: int, stats: dict,
              auto_sec: int = 0, auto_off: bool = False) -> str:
    title = cfg.get("title") or "QQ 机器人"
    out = [_head(title), _bar(cfg, unread)]
    if auto_sec and auto_sec > 0:
        if auto_off:
            out.append('<div class="dim">自动刷新：关 · %s</div>' % a(
                url("/", pg=page_no, au=1, r=_stamp()), "开"))
        else:
            out.append('<div class="dim">自动刷新：开（每 %d 秒）· %s</div>' % (
                int(auto_sec), a(url("/", pg=page_no, au=0), "关")))
    if not convs:
        out.append('<div class="sec">还没有会话。</div>')
        # 官方 Bot 没有通讯录接口，只能等对方先说话，文案必须说清楚
        out.append('<p class="dim">在 QQ 里把机器人加成好友、或拉进群并 @ 它，'
                   '这里就会出现会话。</p>')
        out.append('<div class="nav">%s · %s</div>' % (
            a(url("/p"), "已发现", "nb"), a(url("/s"), "看状态", "nb")))
        return "".join(out)
    for c in convs:
        name = c.get("name") or ("群" + str(c.get("peer") or "?"))
        label = clip(name, 14)
        n = int(c.get("unread") or 0)
        unread_html = ' <span class="un">(+%d)</span>' % n if n else ""
        # 私聊（一对一）靠「置顶 + conv_label 的『用户/昵称』前缀」区分，不再叠加标记
        summary = str(c.get("last_text") or "")
        if str(c.get("kind")) == "group" and c.get("last_from"):
            summary = "%s: %s" % (c["last_from"], summary)
        out.append('<div class="row"><span class="n">%s</span>%s<br>'
                   '<span class="t">%s %s</span></div>' % (
                       a(url("/c", k=c["conv"]), label), unread_html,
                       esc(fmt_time(c.get("last_ts"))),
                       esc(clip(summary, 26))))
    out.append(_pager("/", page_no, pages))
    out.append('<div class="nav">%s · <span class="dim">共 %d 条消息</span></div>' % (
        a(url("/", pg=1, r=_stamp()), "刷新"), int(stats.get("messages") or 0)))
    if auto_sec and auto_sec > 0 and not auto_off:
        out.append('<p class="dim">页面每 %d 秒自动刷新一次（翻到第 2 页后暂停）。</p>'
                   % int(auto_sec))
    else:
        out.append('<p class="dim">点「刷新」看新消息。</p>')
    return "".join(out)


def chat_body(cfg: dict, conv: dict, msgs: list[dict], page_no: int,
              pages: int, total: int, err: str = "", info: str = "",
              auto_sec: int = 0, auto_off: bool = False,
              draft: str = "", window_text: str = "",
              bots: list[dict] | None = None,
              fav_on: bool = False) -> str:
    name = conv.get("name") or conv.get("conv") or "?"
    k = conv.get("conv", "")
    out = [_head(cfg.get("title") or "QQ 机器人", clip(name, 12))]
    out.append(_bar(cfg))
    kind = "群" if conv.get("kind") == "group" else "私聊"
    out.append('<div class="sec">%s · 共 %d 条 · 第 %d/%d 页</div>' % (
        kind, total, page_no, pages))
    # 官方限制：过了被动回复窗口就发不出去，必须提前告知，别让用户白打一段字
    if window_text:
        out.append('<div class="dim">%s</div>' % esc(window_text))
    au_kw = {"au": 0} if auto_off else {}
    fv_kw = {"fv": 1} if fav_on else {}
    nav_kw = dict(au_kw)
    nav_kw.update(fv_kw)
    # 收藏开关：默认关，打开后消息旁才出现「收藏/已收藏」。
    # 切换时带上 k 与当前页码（以及 au=0），不会丢当前会话/分页位置。
    out.append('<div class="dim">收藏入口：%s · %s</div>' % (
        "开" if fav_on else "关",
        a(url("/c", k=k, pg=page_no, au=0 if auto_off else None,
              fv=0 if fav_on else 1), "关" if fav_on else "开")))
    if auto_sec and auto_sec > 0:
        if page_no > 1:
            out.append('<div class="dim">翻页浏览时不自动刷新。</div>')
        elif auto_off:
            out.append('<div class="dim">自动刷新：关 · %s</div>' % a(
                url("/c", k=k, au=1, r=_stamp(), **fv_kw), "开"))
        else:
            out.append('<div class="dim">自动刷新：开（每 %d 秒）· %s</div>' % (
                int(auto_sec), a(url("/c", k=k, au=0, **fv_kw), "关")))
    if err:
        out.append('<div class="err">%s</div>' % esc(err))
    if info:
        out.append('<div class="ok">%s</div>' % esc(info))
    if not msgs:
        out.append('<p class="dim">这一页还没有消息。可以点下面的「拉历史」'
                    '从协议端补一次，或者直接发第一条。</p>')
    budget = int(cfg.get("emoji_per_page") or 32)
    per_msg = int(cfg.get("emoji_per_msg") or 8)
    used = [0]
    for m in msgs:
        who = "我" if m.get("is_self") else (m.get("sender_name") or "?")
        cls = "me" if m.get("is_self") else ""
        remaining = max(0, min(per_msg, budget - used[0]))
        raw_text = m.get("text") or ""
        pics = m.get("pics")
        if not isinstance(pics, list):
            pics = []
        if not pics:
            key = str(m.get("media") or "")
            if key:
                for one_key in key.split(","):
                    one_key = one_key.strip()
                    if one_key:
                        pics.append({"key": one_key,
                                     "kind": m.get("pic_kind") or "image",
                                     "ok": m.get("pic_ok"),
                                     "w": m.get("pic_w"),
                                     "h": m.get("pic_h")})
        # 每条消息里的图片占位与图片一一对应；有图就别再显示 [图片] 文字占位，
        # 否则「图片」两字和图片本身重复。多图（合并转发）每张图消一个占位。
        for p in pics:
            if isinstance(p, dict) and str(p.get("kind") or "image") != "video":
                raw_text = _drop_pic_placeholder(raw_text)
        raw_text = raw_text.strip()
        body = text_html(md_plain(raw_text), budget=remaining, used=used)
        # 收藏入口：只在聊天页的收藏开关打开时出现
        rid = int(m.get("rid") or 0)
        fav_id = int(m.get("fav_id") or 0)
        fav_html = ""
        if fav_on:
            if fav_id:
                fav_html = ' · %s' % a(url("/fav/v", id=fav_id), "已收藏")
            elif rid:
                fav_html = ' · %s' % a(
                    url("/fav/add", k=k, id=rid, pg=page_no, **fv_kw), "收藏")
        out.append('<div class="msg"><span class="who %s">%s</span> '
                   '<span class="tm">%s</span><span class="t">%s</span><br>'
                   '<div class="tx">%s</div></div>' % (
                       cls, esc(clip(who, 12)),
                       esc(fmt_time(m.get("ts"))), fav_html, body))
        # 每张图都要输出：旧逻辑只渲染前 images_per_page 张，后面的图和占位
        # 一起消失，合并转发/长页聊天就会出现空白消息和缺图。
        for p in pics:
            if not isinstance(p, dict):
                continue
            pkey = str(p.get("key") or "")
            if not pkey:
                continue
            pw = int(p.get("w") or 0) or 200
            ph = int(p.get("h") or 0) or 150
            pkind = str(p.get("kind") or "image")
            is_vid = pkind == "video"
            href = url("/i", k=pkey)
            if p.get("ok"):
                out.append('<a href="%s"><img class="pic" src="%s" width="%d" '
                           'height="%d" alt="%s" border="0"></a>' % (
                               url_safe(href), url_safe(href), pw, ph,
                               "视频首帧" if is_vid else "图片"))
            else:
                out.append('<div class="dim">%s</div>' % a(
                    href, "[视频首帧·点开加载]" if is_vid else "[图片·点开加载]",
                    "nb"))
    out.append(_pager("/c", page_no, pages, k=k, **nav_kw))
    # 输入区：value 回填草稿，这样点选的表情不会丢（零 JS 无法直接写进输入框）
    out.append('<form method="post" action="%s">' % url("/send"))
    out.append('<input type="hidden" name="k" value="%s">' % esc(k))
    if fav_on:
        out.append('<input type="hidden" name="fv" value="1">')
    # 「@ 谁」选择器：零 JS 只能靠 <select>（Opera Mini 4.4 走系统原生选择框）。
    # 群里不 @ 别的机器人，它们根本不会理你 —— @AL_1S 才会出运势图。
    if bots:
        out.append('<div class="dim">@ 目标：不选＝只说给群里人看</div>')
        out.append('<select name="to" class="sel">')
        out.append('<option value="">不 @</option>')
        for b in bots[:6]:
            out.append('<option value="bot:%s">@%s</option>' % (
                esc_attr(b.get("openid") or ""),
                esc(clip(b.get("name") or "机器人", 8))))
        out.append("</select>")
    out.append('<input type="text" class="txt" name="text" maxlength="%d" size="22" '
               'value="%s">' % (int(cfg.get("message_limit") or 500),
                                esc_attr(draft)))
    out.append('<input type="submit" class="btn" value="发送">')
    out.append("</form>")
    out.append('<div class="nav">%s · %s</div>' % (
        a(url("/em", k=k, **fv_kw), "表情", "nb"),
        a(url("/c", k=k, r=_stamp(), **nav_kw), "刷新")))
    out.append('<div class="nav">%s · %s</div>' % (
        a(url("/c", k=k, r=_stamp(), **nav_kw), "看新消息"),
        a(url("/"), "会话列表")))
    out.append('<p class="dim">官方不提供历史消息接口，这里只显示接入后收到的消息。</p>')
    if draft:
        out.append('<p class="dim">输入框里已有草稿（含点选的表情）。</p>')
    if auto_sec and auto_sec > 0 and not auto_off and page_no <= 1:
        out.append('<p class="dim">要打字就点上面「关」先停自动刷新，'
                   '否则刷新会把没发出去的输入清掉。</p>')
    return "".join(out)


def emoji_body(cfg: dict, conv: dict, wrong: str = "",
               fav_on: bool = False) -> str:
    """表情面板：点 emoji 追加进草稿；点表情包直接以图片消息发出。"""
    k = conv.get("conv", "")
    fv_kw = {"fv": 1} if fav_on else {}
    out = [_head(cfg.get("title") or "QQ 轻聊", "表情")]
    out.append('<div class="sec">%s · 点一下追加到输入框</div>' % esc(
        clip(conv.get("name") or k, 14)))
    if wrong:
        out.append('<div class="err">%s</div>' % esc(wrong))
    if not emo.enabled():
        out.append('<div class="err">服务端没装 Pillow 或没有 emoji 字体，'
                   '表情只能用文字显示。</div>')
    for ch in emo.QUICK_EMOJI:
        out.append(emoji_icon(ch, 22, link=url(
            "/d", k=k, e=emo.hexcode(ch), **fv_kw)))
    out.append('<div class="sec">表情包 · 点一下作为图片发出</div>')
    px = int(cfg.get("sticker_px") or 128)
    shown = min(96, px)
    for ch in emo.QUICK_EMOJI[:8]:
        out.append(emoji_icon(ch, shown, link=url(
            "/st", k=k, e=emo.hexcode(ch), **fv_kw), cls="st"))
    out.append('<div class="nav">%s · %s</div>' % (
        a(url("/c", k=k, **fv_kw), "回会话", "nb"),
        a(url("/c", k=k, au=0, **fv_kw), "清空草稿并回会话", "nb")))
    out.append('<p class="dim">表情会先存到服务端草稿里，再回填输入框；'
               '发出去后自动清空。</p>')
    return "".join(out)


def peers_body(cfg: dict, which: str, items: list[dict],
               page_no: int, pages: int, err: str = "") -> str:
    """「已发现的会话」。官方没有通讯录接口，这里只能列跟机器人说过话的对象。"""
    out = [_head(cfg.get("title") or "QQ 机器人", "已发现"), _bar(cfg)]
    if which == "g":
        tabs = '%s | <b>群</b>' % a(url("/p", w="f"), "单聊")
    else:
        tabs = '<b>单聊</b> | %s' % a(url("/p", w="g"), "群")
    out.append('<div class="sec">%s</div>' % tabs)
    if err:
        out.append('<div class="err">%s</div>' % esc(err))
    if not items:
        out.append('<p class="dim">还没有发现任何%s。官方不提供好友/群列表接口，'
                   '只能等对方先跟机器人说话。</p>' % ("群" if which == "g" else "人"))
    for it in items:
        prefix = "g:" if which == "g" else "u:"
        out.append('<div class="row">%s <span class="dim">…%s</span></div>' % (
            a(url("/c", k=prefix + str(it.get("peer") or "")),
              clip(it.get("name") or it.get("peer") or "?", 16)),
            esc(str(it.get("peer") or ""))))
    out.append(_pager("/p", page_no, pages, w=which))
    out.append('<div class="nav">%s</div>' % a(url("/"), "回会话列表", "nb"))
    out.append('<p class="dim">官方不给真实 QQ 号/群号，只能显示 openid 末 6 位。</p>')
    return "".join(out)


def fav_list_body(cfg: dict, favs: list[dict], page_no: int, pages: int,
                  info: str = "") -> str:
    """收藏夹列表：按收藏时间倒序，每条显示发送者、时间、摘要与首图。"""
    out = [_head(cfg.get("title") or "QQ 轻聊", "收藏"), _bar(cfg)]
    if info:
        out.append('<div class="ok">%s</div>' % esc(info))
    if not favs:
        out.append('<p class="dim">还没有收藏。打开一条消息，点它旁边的「收藏」，'
                   '图片会保存到服务端本地。</p>')
        out.append('<div class="nav">%s</div>' % a(url("/"), "回会话列表", "nb"))
        return "".join(out)
    for f in favs:
        fid = f.get("id")
        who = "我" if f.get("is_self") else (f.get("sender_name") or "?")
        files = f.get("files") or []
        text = clip(str(f.get("text") or "").replace("\n", " "), 30)
        if not text:
            if files:
                text = "[视频]" if str(files[0].get("kind")) == "video" else "[图片]"
            else:
                text = "[消息]"
        out.append('<div class="row"><span class="n">%s</span> '
                   '<span class="t">%s</span><br><span class="t">%s</span> %s</div>' % (
                       a(url("/fav/v", id=fid), clip(str(who), 10)),
                       esc(fmt_time(f.get("created_ts"))),
                       esc(text),
                       a(url("/fav/v", id=fid), "查看", "nb")))
        if files:
            first = files[0]
            fw = int(first.get("w") or 0) or 200
            fh = int(first.get("h") or 0) or 150
            ihref = url("/fav/i", id=fid, n=first.get("ord"))
            vhref = url("/fav/v", id=fid)
            out.append('<a href="%s"><img class="pic" src="%s" width="%d" '
                       'height="%d" alt="%s" border="0"></a>' % (
                           url_safe(vhref), url_safe(ihref), fw, fh,
                           "视频首帧" if str(first.get("kind")) == "video" else "图片"))
            if len(files) > 1:
                out.append('<div class="dim">共 %d 张</div>' % len(files))
    out.append(_pager("/fav", page_no, pages))
    out.append('<div class="nav">%s · <span class="dim">共 %d 条</span></div>' % (
        a(url("/"), "回会话列表"), len(favs)))
    return "".join(out)


def fav_detail_body(cfg: dict, fav: dict) -> str:
    """收藏详情：完整文字快照 + 全部本地图片。"""
    out = [_head(cfg.get("title") or "QQ 轻聊", "收藏"), _bar(cfg)]
    files = fav.get("files") or []
    who = "我" if fav.get("is_self") else (fav.get("sender_name") or "?")
    out.append('<div class="msg"><span class="who %s">%s</span> '
               '<span class="tm">%s</span></div>' % (
                   "me" if fav.get("is_self") else "",
                   esc(clip(str(who), 12)),
                   esc(fmt_time(fav.get("orig_ts")))))
    text = str(fav.get("text") or "")
    if text:
        out.append('<div class="tx">%s</div>' % text_html(
            text, budget=int(cfg.get("emoji_per_page") or 32), used=[0]))
    for f in files:
        fw = int(f.get("w") or 0) or 200
        fh = int(f.get("h") or 0) or 150
        ihref = url("/fav/i", id=fav.get("id"), n=f.get("ord"))
        out.append('<a href="%s"><img class="pic" src="%s" width="%d" '
                   'height="%d" alt="%s" border="0"></a>' % (
                       url_safe(ihref), url_safe(ihref), fw, fh,
                       "视频首帧" if str(f.get("kind")) == "video" else "图片"))
    out.append('<div class="dim">收藏于 %s · 本地文件 %d 个</div>' % (
        esc(fmt_time(fav.get("created_ts"))), len(files)))
    out.append('<div class="nav">%s · %s</div>' % (
        a(url("/fav/del", id=fav.get("id")), "取消收藏", "nb"),
        a(url("/fav"), "收藏夹", "nb")))
    out.append('<div class="nav">%s</div>' % a(url("/"), "回会话列表"))
    return "".join(out)


def status_body(cfg: dict, ping: dict, stats: dict,
                ws: dict | None = None,
                media: dict | None = None) -> str:
    out = [_head(cfg.get("title") or "QQ 机器人", "状态"), _bar(cfg)]
    if ping.get("ok"):
        info = ping.get("info") or {}
        out.append('<div class="ok">凭据有效（%d ms）<br>AppID %s</div>' % (
            int(ping.get("ms") or 0), esc(clip(info.get("appid") or "?", 20))))
        out.append('<div class="dim">接口 %s</div>' %
                   esc(clip(str(info.get("api") or ""), 30)))
    else:
        out.append('<div class="err">凭据或网络有问题：%s</div>' %
                   esc(ping.get("err") or "未知错误"))

    # WebSocket 是收消息的唯一通道，连不上就等于收不到
    if ws is not None:
        out.append('<div class="sec">接收通道</div>')
        if ws.get("connected"):
            out.append('<div class="ok">已连上官方网关</div>')
        else:
            out.append('<div class="err">网关未连接：%s</div>' %
                       esc(str(ws.get("err") or "-")))
        for label, val in (
            ("已收事件", ws.get("events", 0)),
            ("最后事件", fmt_time(ws.get("last_event")) if ws.get("last_event") else "-"),
            ("连接次数", ws.get("connects", 0)),
            ("intents", ws.get("intents", "-")),
        ):
            out.append('<div class="row">%s: <span class="t">%s</span></div>' %
                       (esc(label), esc(str(val))))

    out.append('<div class="sec">本机统计</div>')
    for label, val in (
        ("消息总数", stats.get("messages", 0)),
        ("会话数", stats.get("conversations", 0)),
        ("收藏数", stats.get("favorites", 0)),
        ("未读", stats.get("unread", 0)),
        ("最后事件", stats.get("last_event", "-")),
        ("页面口令", "已启用" if cfg.get("access_code") else "未设（危险）"),
        ("运行模式", "沙箱" if cfg.get("sandbox") else "正式"),
    ):
        out.append('<div class="row">%s: <span class="t">%s</span></div>' %
                   (esc(label), esc(str(val))))
    if media is not None:
        out.append('<div class="sec">媒体缓存</div>')
        out.append('<div class="row">图片: <span class="t">%d 张 / %d KB</span></div>' % (
            int(media.get("files") or 0), int(media.get("bytes") or 0) // 1024))
        out.append('<div class="%s">视频首帧：%s</div>' % (
            "ok" if media.get("ffmpeg") else "err",
            "ffmpeg 可用" if media.get("ffmpeg") else "未找到 ffmpeg（只显示占位）"))
    if not cfg.get("access_code"):
        out.append('<p class="dim">穿透到公网前，请在 data/config.json 里设好 access_code。</p>')
    out.append('<div class="nav">%s</div>' % a(url("/s", r=_stamp()), "重新检测", "nb"))
    return "".join(out)
