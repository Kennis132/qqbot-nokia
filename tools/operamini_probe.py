#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""operamini_probe.py · Opera Mini 兼容性探测工具（可复用）

以 Opera Mini Native 的 User-Agent 抓取页面，输出状态 / 耗时 / 体积 / 重定向链，
并按「Opera Mini 禁用特性清单」审计返回的 HTML，直接指出违规项与行号。

用法：
    python operamini_probe.py http://127.0.0.1:8000/
    python operamini_probe.py http://127.0.0.1:8000/ --raw        # 额外打印 HTML
    python operamini_probe.py ..\\src\\templates\\chat.html     # 审计本地文件，不发请求
    python operamini_probe.py http://127.0.0.1:8000/ --lang zh-CN

退出码：0 = 无违规；1 = 存在违规（可用于 CI）
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

OPERA_MINI_UA = (
    "Opera/9.80 (SpreadTrum; Opera Mini/4.4.34891/191.396; U; zh-CN) "
    "Presto/2.12.423 Version/12.16"
)

MAX_PAGE_BYTES = 15 * 1024

# (级别, 正则, 说明)  级别：违规 / 警告 / 提示
RULES = [
    ("违规", r"<script\b", "含有 JavaScript，Mini 上只有约 2 秒预算且冻结后失效"),
    ("违规", r"border-radius", "圆角不被渲染"),
    ("违规", r"(linear|radial)-gradient|gradient\(", "渐变不被渲染，白字白底会看不见文字"),
    ("违规", r"@keyframes|\banimation\s*:", "动画不被渲染"),
    ("违规", r"\btransition\s*:", "过渡不被渲染"),
    ("违规", r"box-shadow", "阴影不被渲染"),
    ("违规", r"\bline-height\b", "line-height 不受支持，垂直定位会失效"),
    ("违规", r"position\s*:\s*fixed", "固定定位不可靠"),
    ("违规", r"@font-face", "web 字体不会被下载"),
    ("违规", r"overflow(-[xy])?\s*:\s*(scroll|auto)", "页面只有 body 一个滚动区，其余会被截断"),
    ("违规", r"\btransform\s*:", "变换不被渲染"),
    ("违规", r"<(iframe|frameset|frame)\b", "frames 被压平、iframe 内容会被截断"),
    ("警告", r"<canvas\b", "Canvas 不可用"),
    ("警告", r"<img\b", "图片会被代理重压缩并可能缩放"),
    ("警告", r"<(video|audio)\b", "媒体播放通常交给设备播放器，链路不可靠"),
    ("警告", r"font-family", "font-family 设置不生效，每页只用一种字体"),
    ("警告", r"border\s*:[^;]*\b(dashed|dotted)\b", "虚线/点线会被渲染成实线"),
    ("警告", r"<link[^>]+stylesheet", "外部样式表多一次请求往返，建议内联"),
    ("警告", r"<script[^>]+src=", "外部脚本不可用"),
    ("提示", r"<table\b", "表格可能出现横向滚动条，确认宽度不超过 240px"),
    ("提示", r'name="viewport"', "已声明 viewport（Mini 不依赖它，但保留无害）"),
]

COMPILED = [(lvl, re.compile(pat, re.I), desc, pat) for lvl, pat, desc in RULES]


class _RedirectTracker(urllib.request.HTTPRedirectHandler):
    def __init__(self) -> None:
        super().__init__()
        self.chain: list[tuple[int, str, str]] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.chain.append((code, req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, lang: str = "zh-CN", xff: str = "10.0.0.1") -> tuple[bytes, dict, int, float, list]:
    tracker = _RedirectTracker()
    opener = urllib.request.build_opener(tracker)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": OPERA_MINI_UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": lang,
            "X-Forwarded-For": xff,          # 模拟 Opera 代理传来的真实客户端 IP
            "X-OperaMini-Features": "advanced, folding, secure",
        },
    )
    started = time.perf_counter()
    with opener.open(req, timeout=30) as resp:
        raw = resp.read()
        elapsed = time.perf_counter() - started
        return raw, dict(resp.headers), resp.status, elapsed, tracker.chain


def audit(text: str) -> list[tuple[str, str, int, str]]:
    findings = []
    lines = text.split("\n")
    for level, pattern, desc, _src in COMPILED:
        hit_line = 0
        snippet = ""
        for idx, line in enumerate(lines, 1):
            if pattern.search(line):
                hit_line = idx
                snippet = line.strip()[:90]
                break
        if hit_line:
            findings.append((level, desc, hit_line, snippet))
    return findings


def report(url_or_path: str, raw_flag: bool, lang: str) -> int:
    is_url = url_or_path.lower().startswith(("http://", "https://"))
    print("=" * 62)
    print("Opera Mini 兼容性探测")
    print("=" * 62)
    print(f"目标   : {url_or_path}")
    print(f"类型   : {'远程请求' if is_url else '本地文件审计'}")
    if is_url:
        print(f"UA     : {OPERA_MINI_UA}")

    if is_url:
        try:
            raw, headers, status, elapsed, chain = fetch(url_or_path, lang=lang)
        except urllib.error.HTTPError as exc:
            print(f"\n[失败] HTTP {exc.code} {exc.reason}")
            return 1
        except Exception as exc:                                  # noqa: BLE001
            print(f"\n[失败] {type(exc).__name__}: {exc}")
            return 1
        text = raw.decode("utf-8", "replace")
        print(f"\n状态   : {status}")
        print(f"耗时   : {elapsed:.3f} 秒")
        print(f"体积   : {len(raw)} 字节 ({len(raw)/1024:.1f} KB)")
        if chain:
            print("\n重定向链：")
            for code, src, dst in chain:
                print(f"  {code}  {src}\n       -> {dst}")
        print("\n响应头：")
        for key in ("Content-Type", "Content-Length", "Cache-Control", "Location", "Server"):
            if key in headers:
                print(f"  {key}: {headers[key]}")
    else:
        path = Path(url_or_path)
        if not path.exists():
            print(f"\n[失败] 文件不存在：{path}")
            return 1
        raw = path.read_bytes()
        text = raw.decode("utf-8", "replace")
        print(f"体积   : {len(raw)} 字节 ({len(raw)/1024:.1f} KB)")

    findings = audit(text)
    errors = [f for f in findings if f[0] == "违规"]
    warns = [f for f in findings if f[0] == "警告"]
    infos = [f for f in findings if f[0] == "提示"]

    print("\n" + "-" * 62)
    print("审计结果")
    print("-" * 62)
    if not findings:
        print("未发现任何已知问题。")
    for label, group in (("违规", errors), ("警告", warns), ("提示", infos)):
        for _lvl, desc, line, snippet in group:
            print(f"[{label}] 第 {line} 行 · {desc}")
            if snippet:
                print(f"         {snippet}")

    if is_url and len(raw) > MAX_PAGE_BYTES:
        errors.append(("违规", f"页面体积超过 {MAX_PAGE_BYTES//1024}KB 预算", 0, ""))
        print(f"[违规] 体积 {len(raw)/1024:.1f}KB 超过 {MAX_PAGE_BYTES//1024}KB 预算，"
              "功能机上每次刷新都要重传")

    print("\n" + "-" * 62)
    print(f"结论：违规 {len(errors)} · 警告 {len(warns)} · 提示 {len(infos)}")
    print("合格" if not errors else "不合格：请先处理全部「违规」项")
    print("-" * 62)

    if raw_flag:
        print("\n原始内容：\n")
        print(text)
    return 1 if errors else 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="Opera Mini 兼容性探测")
    parser.add_argument("target", help="URL 或本地 HTML 文件路径")
    parser.add_argument("--raw", action="store_true", help="打印完整 HTML")
    parser.add_argument("--lang", default="zh-CN", help="Accept-Language（默认 zh-CN）")
    args = parser.parse_args()
    return report(args.target, args.raw, args.lang)


if __name__ == "__main__":
    raise SystemExit(main())
