"""emoji 与 QQ 小黄脸：把字符渲染成小 PNG，供 240px 页面用 <img> 内嵌。

为什么必须转图片
----------------
Nokia 220 4G 是 S30+，字体里没有 emoji 字形；Opera Mini 又是转码浏览器，
不会替我们补字形。保留 Unicode 字符的结果是「方框」或干脆不显示。所以服务端
用 Segoe UI Emoji（彩色 COLR/CPAL 字体）把每个 emoji 渲染成 20px PNG，
页面只发图片。

两条输入来源
------------
1. 文本里的 Unicode emoji（😀 U+1F600 这类）—— 现代 QQ 客户端发的多半是这种。
2. OneBot 的 `face` 段（QQ 自有小黄脸，只有 id 没有字符）—— 用 FACE_MAP 映射。

关于 FACE_MAP 的诚实说明
------------------------
QQ 小黄脸的 id 对照表没有官方公开文档，这里的映射按社区通用的 QQ 表情 id
顺序整理。**未逐条真机核对**，因此：
- 映射不到的 id 一律回退成 `[表情]`，不会乱猜；
- 配置 `face_map` 设 false 可整体关掉，全部回退成 `[表情]`。
"""
from __future__ import annotations

import hashlib
import io
import re
import sys
import threading
from pathlib import Path

# ---------------------------------------------------------------- 字符识别

# 只收明确的 emoji 块，避免把 ← → ✓ 这类普通符号批量转成图片。
_EMOJI_ATOM = (
    "\U0001F000-\U0001FAFF"      # 麻将/扑克/封闭区/表情/交通/补充符号
    "\u2600-\u26FF"              # 杂项符号：☀ ☁ ☎ ☕ ⚡ ⚠
    "\u2700-\u27BF"              # Dingbats：✂ ✅ ✈ ✨ ❌ ❓ ❗
    "\u2B00-\u2BFF"              # ⭐ ⬛ ⬜ ⭕
    "\u3030\u303D\u3297\u3299"
)
_EMOJI_RE = re.compile(
    "[%s]"
    "(?:\uFE0F|\U0001F3FB-\U0001F3FF)?"          # 变体选择符 / 肤色
    "(?:\u200D[%s](?:\uFE0F|\U0001F3FB-\U0001F3FF)?)*"   # ZWJ 组合（家庭、职业）
    % (_EMOJI_ATOM, _EMOJI_ATOM)
)
_EMOJI_ONE = re.compile(_EMOJI_RE.pattern)

# ---------------------------------------------------------------- 小黄脸映射
# key 是 OneBot face 段的 id（字符串），value 是对应的 Unicode emoji。
FACE_MAP: dict[str, str] = {
    "0": "\U0001F642", "1": "\U0001F615", "2": "\U0001F60D", "3": "\U0001F633",
    "4": "\U0001F60E", "5": "\U0001F62D", "6": "\U0001F60A", "7": "\U0001F910",
    "8": "\U0001F634", "9": "\U0001F62D", "10": "\U0001F605", "11": "\U0001F620",
    "12": "\U0001F61C", "13": "\U0001F601", "14": "\U0001F631", "15": "\U0001F614",
    "16": "\U0001F60E", "17": "\U0001F613", "18": "\U0001F62B", "19": "\U0001F92E",
    "20": "\U0001F92D", "21": "\U0001F60A", "22": "\U0001F644", "23": "\U0001F624",
    "24": "\U0001F60B", "25": "\U0001F62A", "26": "\U0001F628", "27": "\U0001F630",
    "28": "\U0001F604", "29": "\U0001F60C", "30": "\U0001F4AA", "31": "\U0001F92C",
    "32": "\u2753", "33": "\U0001F92B", "34": "\U0001F635", "35": "\U0001F616",
    "36": "\U0001F61E", "37": "\U0001F480", "38": "\U0001F528", "39": "\U0001F44B",
    "40": "\U0001F605", "41": "\U0001F62A", "42": "\U0001F44F", "43": "\U0001F633",
    "44": "\U0001F60F", "45": "\U0001F624", "46": "\U0001F624", "47": "\U0001F971",
    "48": "\U0001F612", "49": "\U0001F97A", "50": "\U0001F622", "51": "\U0001F60F",
    "52": "\U0001F618", "53": "\U0001F631", "54": "\U0001F97A", "55": "\U0001F52A",
    "56": "\U0001F349", "57": "\U0001F37A", "58": "\U0001F3C0", "59": "\U0001F3D3",
    "60": "\u2615", "61": "\U0001F35A", "62": "\U0001F437", "63": "\U0001F339",
    "64": "\U0001F940", "65": "\U0001F618", "66": "\u2764\uFE0F", "67": "\U0001F494",
    "68": "\U0001F382", "69": "\u26A1", "70": "\U0001F4A3", "71": "\U0001F52A",
    "72": "\u26BD", "73": "\U0001F41E", "74": "\U0001F4A9", "75": "\U0001F319",
    "76": "\u2600\uFE0F", "77": "\U0001F381", "78": "\U0001F917", "79": "\U0001F44D",
    "80": "\U0001F44E", "81": "\U0001F91D", "82": "\u270C\uFE0F", "83": "\U0001F64F",
    "84": "\U0001F48B", "85": "\U0001F44A", "86": "\U0001F44E", "87": "\U0001F497",
    "88": "\U0001F645", "89": "\U0001F646", "90": "\U0001F491", "91": "\U0001F618",
    "92": "\U0001F57A", "93": "\U0001F976", "94": "\U0001F621", "95": "\U0001F300",
    "96": "\U0001F647", "97": "\U0001F504", "98": "\U0001F938", "99": "\U0001F44B",
    "100": "\U0001F389", "101": "\U0001F483", "102": "\U0001F618", "103": "\u2638",
    "104": "\u2638", "105": "\U0001F47F", "106": "\U0001F479", "107": "\U0001F47B",
    "108": "\U0001F480", "109": "\U0001F47D", "110": "\U0001F916", "111": "\U0001F4A9",
    "112": "\U0001F63A", "113": "\U0001F638", "114": "\U0001F639", "115": "\U0001F63B",
    "116": "\U0001F63C", "117": "\U0001F63D", "118": "\U0001F640", "119": "\U0001F63F",
    "120": "\U0001F63E", "121": "\U0001F648", "122": "\U0001F649", "123": "\U0001F64A",
    "124": "\U0001F48C", "125": "\U0001F498", "126": "\U0001F49D", "127": "\U0001F49E",
    "128": "\U0001F493", "129": "\U0001F497", "130": "\U0001F496", "131": "\U0001F499",
    "132": "\U0001F49A", "133": "\U0001F49B", "134": "\U0001F49C", "135": "\U0001F5A4",
    "136": "\U0001F494", "137": "\U0001F495", "138": "\U0001F49F", "139": "\u2763",
    "140": "\U0001F48B", "141": "\U0001F4A2", "142": "\U0001F4A5", "143": "\U0001F4AB",
    "144": "\U0001F4A6", "145": "\U0001F4A8", "146": "\U0001F573", "147": "\U0001F4AC",
    "148": "\U0001F441", "149": "\U0001F5E8", "150": "\U0001F4A4",
}

# 发送面板用的常用表情（顺序即页面顺序）。都是 Unicode，发出去对方也能正常看到。
QUICK_EMOJI = [
    "\U0001F600", "\U0001F602", "\U0001F60D", "\U0001F60E", "\U0001F622",
    "\U0001F621", "\U0001F44D", "\U0001F44F", "\U0001F64F", "\U0001F4AA",
    "\U0001F389", "\u2764\uFE0F", "\U0001F339", "\u26BD", "\u2615",
    "\U0001F437",
]

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\seguiemj.ttf",
    r"C:\Windows\Fonts\seguisym.ttf",
)

_lock = threading.Lock()
_cache: dict[str, bytes] = {}
_font = None
_ready = False
_cache_dir: Path | None = None


def hexcode(ch: str) -> str:
    """emoji → 文件名（码点用 - 连接，含 ZWJ 也能表达）。"""
    return "-".join("%x" % ord(c) for c in ch)


def enabled() -> bool:
    return _ready


def init(cache_dir: Path | str, config: dict | None = None) -> bool:
    """初始化字体与缓存目录。返回 False 表示 Pillow/字体不可用。"""
    global _font, _ready, _cache_dir
    cfg = config or {}
    _cache_dir = Path(cache_dir)
    try:
        _cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    # 字体是进程级单例：ImageFont.truetype 每次 new 都会重新解析 12MB 字体
    for cand in FONT_CANDIDATES:
        if not Path(cand).is_file():
            continue
        try:
            from PIL import ImageFont
            _font = ImageFont.truetype(cand, int(cfg.get("emoji_px") or 20) * 2)
            _ready = True
            sys.stderr.write("[emoji] 字体就绪：%s\n" % Path(cand).name)
            return True
        except Exception as exc:                            # noqa: BLE001
            sys.stderr.write("[emoji] 字体 %s 加载失败：%s\n" % (cand, exc))
    _ready = False
    sys.stderr.write("[emoji] 没有可用 emoji 字体，emoji 将保持文字形态\n")
    return False


def _render(ch: str, px: int) -> bytes:
    """渲染单个 emoji 为透明 PNG。超采样 2 倍再缩小，边缘更干净。"""
    from PIL import Image, ImageDraw
    if _font is None:
        raise RuntimeError("emoji 字体未初始化")
    box = px * 2
    img = Image.new("RGBA", (box, box), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.text((0, 0), ch, font=_font, embedded_color=True)
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    # 统一成正方形，避免不同 emoji 基线差异导致行高跳动
    side = max(img.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
    canvas = canvas.resize((px, px), Image.LANCZOS)
    buf = io.BytesIO()
    canvas.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def png(ch: str, px: int = 20) -> bytes | None:
    """取 emoji 的 PNG 字节；已缓存则直接返回。不可用时返回 None。"""
    if not _ready or not ch:
        return None
    key = "%s@%d" % (hexcode(ch), px)
    hit = _cache.get(key)
    if hit:
        return hit
    with _lock:
        hit = _cache.get(key)
        if hit:
            return hit
        dst = None
        if _cache_dir is not None:
            dst = _cache_dir / (key.replace("@", "_") + ".png")
            try:
                if dst.is_file() and dst.stat().st_size > 60:
                    data = dst.read_bytes()
                    _cache[key] = data
                    return data
            except OSError:
                dst = None
        try:
            data = _render(ch, max(8, min(48, int(px))))
        except Exception as exc:                            # noqa: BLE001
            sys.stderr.write("[emoji] 渲染 %r 失败：%s\n" % (ch, exc))
            return None
        # 注释：不用链式 join 做「字体缓存」以外的判断，保持可读
        if dst is not None:
            try:
                tmp = dst.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(dst)
            except OSError:
                pass
        _cache[key] = data
        return data


def render_sticker(ch: str, px: int = 128, quality: int = 82) -> bytes | None:
    """把 emoji 渲染成大图，用于「发图片」：白底 JPEG，适配 QQ 图片消息。"""
    if not ch:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:                                       # noqa: BLE001
        return None
    font_path = next((c for c in FONT_CANDIDATES if Path(c).is_file()), "")
    if not font_path:
        return None
    try:
        font = ImageFont.truetype(font_path, int(px) * 2)
        img = Image.new("RGBA", (px * 2, px * 2), (0, 0, 0, 0))
        ImageDraw.Draw(img).text((0, 0), ch, font=font, embedded_color=True)
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        side = max(img.size)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
        canvas = canvas.resize((int(px), int(px)), Image.LANCZOS)
        flat = Image.new("RGB", canvas.size, (255, 255, 255))
        flat.paste(canvas, mask=canvas.split()[-1])
        buf = io.BytesIO()
        flat.save(buf, "JPEG", quality=int(quality), optimize=True, progressive=False)
        return buf.getvalue()
    except Exception as exc:                                # noqa: BLE001
        sys.stderr.write("[emoji] 贴纸渲染失败：%s\n" % exc)
        return None


# ---------------------------------------------------------------- 文本处理

def face_to_emoji(seg_data: dict, use_map: bool = True) -> str:
    """OneBot face 段 → emoji 字符；映射不到返回空串（调用方回退占位）。"""
    if not use_map:
        return ""
    fid = str((seg_data or {}).get("id") or "").strip()
    if not fid:
        return ""
    return FACE_MAP.get(fid, "")


def split_emoji(text: str) -> list[tuple[bool, str]]:
    """把文本切成 [(是否emoji, 片段)]，供渲染层逐段处理。"""
    out: list[tuple[bool, str]] = []
    pos = 0
    for m in _EMOJI_RE.finditer(text or ""):
        if m.start() > pos:
            out.append((False, text[pos:m.start()]))
        out.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text or ""):
        out.append((False, text[pos:]))
    return out


def contains(text: str) -> bool:
    return bool(text) and _EMOJI_ONE.search(text) is not None


def strip(text: str) -> str:
    """去掉 emoji（摘要行、文件名等场景用，避免占位符宽窄不一致）。"""
    return _EMOJI_RE.sub("", text or "")


def count(text: str) -> int:
    return len(_EMOJI_RE.findall(text or ""))


def digest(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:16]
