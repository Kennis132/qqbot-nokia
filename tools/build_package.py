#!/usr/bin/env python3
"""bot-nokia 发布包构建。

硬规则
1. 包内**不含 data/**（config.json 里有 appid / secret，bot.db 是聊天记录），
   只放 config.example.json。
2. 构建完反向扫描整个产物，确认本机凭据（appid / secret / access_code）没混进去；
   不通过就不生成 zip 并返回非零。
3. **不做任何删除**：输出目录带时间戳，天然不与旧产物冲突；
   凭据命中时保留目录供人工核查，只是不生成 zip。
   沙箱环境下 Python 的 os.remove / rmtree 会被拦，把这些入口从流程里拿掉最稳。

    python tools/build_package.py
    python tools/build_package.py --no-zip
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "bot-nokia"
ROOT_FILES = ["start.bat", "tunnel.bat", "README.md", "config.example.json"]


def secrets_from_local_config() -> list[str]:
    out: list[str] = []
    try:
        cfg = json.loads((ROOT / "data" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    for key in ("appid", "secret", "access_code"):
        val = str(cfg.get(key) or "").strip()
        if len(val) >= 6:                     # 太短的串误报率高
            out.append(val)
    return out


def collect() -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for folder, pattern in (("src", "*.py"), ("tools", "*.py"),
                            ("src/templates", "*.html"), ("src/static", "*.css"),
                            ("docs", "*.md")):
        for p in sorted((ROOT / folder).glob(pattern)):
            items.append((p, str(p.relative_to(ROOT)).replace("\\", "/")))
    for name in ROOT_FILES:
        p = ROOT / name
        if p.is_file():
            items.append((p, name))
        else:
            print("  [跳过] 缺失：%s" % name)
    return items


def scan(files: list[tuple[Path, str]], secrets: list[str]) -> list[str]:
    hits: list[str] = []
    if not secrets:
        return hits
    for src, rel in files:
        try:
            blob = src.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        for s in secrets:
            if s in blob:
                hits.append("%s 含凭据片段（长度 %d）" % (rel, len(s)))
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 bot-nokia 发布包")
    ap.add_argument("--out", default="", help="输出目录（默认 dist/）")
    ap.add_argument("--no-zip", action="store_true", help="只生成目录，不压缩")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                     # noqa: BLE001
        pass

    out_dir = Path(args.out).resolve() if args.out else (ROOT / "dist")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    pkg = out_dir / ("%s-%s" % (PKG_NAME, stamp))
    pkg.mkdir(parents=True, exist_ok=True)

    items = collect()
    written: list[tuple[Path, str]] = []
    for src, rel in items:
        dst = pkg / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        written.append((dst, rel))
    print("  已复制 %d 个文件 → %s" % (len(written), pkg))

    secrets = secrets_from_local_config()
    hits = scan(written, secrets)
    if hits:
        print("\n  [失败] 产物里发现本机凭据，未生成 zip：")
        for h in hits:
            print("    - %s" % h)
        print("  产物目录保留供核查：%s" % pkg)
        return 2
    print("  凭据扫描：%s" % ("通过（本机未配置凭据）" if not secrets
                            else "通过（%d 个敏感串均未出现）" % len(secrets)))

    if not args.no_zip:
        zpath = out_dir / ("%s-%s.zip" % (PKG_NAME, stamp))
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            for f, rel in written:
                # 包内路径按磁盘真实位置推导，避免 rel 与实际不符导致文件散落
                zf.write(f, Path(PKG_NAME) / Path(f).relative_to(pkg))
        print("  已打包 %s（%d 个文件 / %d KB）"
              % (zpath.name, len(written), zpath.stat().st_size // 1024))

    print("\n  完成。目标机解压后：复制 config.example.json 成 data/config.json，"
          "填 appid / secret，再双击 start.bat")
    return 0


if __name__ == "__main__":
    sys.exit(main())
