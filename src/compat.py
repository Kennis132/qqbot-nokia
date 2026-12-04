"""qq-nokia · 文本清洗 / URL / Cookie 等零依赖工具。

沿用 NokiaWeb 既有约定：
- URL 里的 & 保持裸符号（Opera Mini 4.4 不解码 &amp;）
- 去控制字符、去 BMP 外字符（S30+ 字体没字形）
- 长串硬折行，避免 240px 横向滚动
- Set-Cookie 不加 Secure（明文 HTTP 下加了不回传）
"""

from __future__ import annotations

import html as _html
import re
import time
import unicodedata

MAX_TOKEN_RUN = 40


def esc(text: str | None) -> str:
    """转义为 HTML 文本节点内容。"""
    return _html.escape(str(text) if text is not None else "", quote=False)


def esc_attr(text: str | None) -> str:
    return _html.escape(str(text) if text is not None else "", quote=True)


def url_safe(url: str) -> str:
    """整理 href：不转义 &，只处理会破坏属性的字符。"""
    u = (url or "").strip()
    u = re.sub(r"[\s\x00-\x1f]+", "", u)
    for ch, rep in (('"', "%22"), ("'", "%27"), ("<", "%3C"), (">", "%3E")):
        u = u.replace(ch, rep)
    return u


_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 保留 U+1F000–U+1FAFF（emoji 主体区），其余 BMP 外字符（CJK 扩展 B 等）S30+ 也没有
# 字形，照旧删掉。emoji 由 emoji.py 在渲染时转成小图片，不依赖手机字体。
_NONBMP = re.compile(r"[\U00010000-\U0001EFFF\U0001FB00-\U0010FFFF]")
# 零宽字符：保留 ZWNJ(200C) / ZWJ(200D) / 组合键帽(20E3)。
# 删掉 ZWJ 会把 👨‍👩‍👧 这类组合 emoji 拆成三个独立字符。
_ZW = re.compile(r"[\u200b\u200e\u200f\u2060\ufeff]")


def clean_text(text: str | None) -> str:
    """压平空白、去控制字符与无用 BMP 外字符。emoji 会保留（渲染时转图片）。"""
    t = _ZW.sub("", _NONBMP.sub("", _CTRL.sub("", text or "")))
    return re.sub(r"[ \t\r\f\v]+", " ", t).strip()


def clip(text: str | None, limit: int) -> str:
    t = (text or "").strip()
    return t if len(t) <= limit else t[: max(1, limit - 1)] + "…"


def hard_wrap(text: str, limit: int = MAX_TOKEN_RUN) -> str:
    """对超长无空白串插入硬换行，避免功能机横向滚动。"""
    out = []
    for line in (text or "").split("\n"):
        buf = ""
        for part in re.split(r"(\s+)", line):
            if len(part) > limit and not part.isspace():
                part = "\n".join(part[i:i + limit] for i in range(0, len(part), limit))
            buf += part
        out.append(buf)
    return "\n".join(out)


def fmt_time(ts: int | float | None) -> str:
    """消息时间：今天只给 HH:MM，否则 MM-DD HH:MM。"""
    try:
        t = int(ts or 0)
    except (TypeError, ValueError):
        return "--:--"
    if t <= 0:
        return "--:--"
    local = time.localtime(t)
    if time.strftime("%Y%m%d", local) == time.strftime("%Y%m%d"):
        return time.strftime("%H:%M", local)
    return time.strftime("%m-%d %H:%M", local)


def parse_cookies(header: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def build_cookie(name: str, value: str, max_age: int, path: str = "/") -> str:
    expires = time.strftime("%a, %d-%b-%Y %H:%M:%S GMT",
                             time.gmtime(time.time() + max_age))
    return "%s=%s; Path=%s; Max-Age=%d; Expires=%s" % (
        name, value, path, max_age, expires)
