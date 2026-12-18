"""图片与表情包：下载、取首帧、缩图、缓存。

设计取舍
--------
- **源图绝不外发**：QQ CDN 的原图常 1~4MB、1000px+，功能机与 Opera 转码服务器
  都会先整份取回再压。所以服务端先缩到 200px 宽 JPEG（约 5~15KB）再发。
- **绝不动图是 GIF**：动图只取第一帧转 JPEG；手机端不播动画，发整份动图纯属浪费。
- **下载放后台**：上报事件入库后异步预取，用户打开会话时图已在本地。
  页面渲染只内嵌**已缓存**的图，未缓存的显示占位链接，避免把 25 秒预算耗在下载上。
- 缓存文件名 = URL 的 sha1 前 16 位：同一个文件被多次发送只下一次。
"""
from __future__ import annotations

import glob
import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_BYTES = 8 * 1024 * 1024          # 单张源图上限，超过直接放弃
TIMEOUT = 8
_OK_TYPES = ("image/", "application/octet-stream", "binary/octet-stream")


def key_for(url: str) -> str:
    return "m" + hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:15]


def find_ffmpeg(cfg: dict | None = None) -> str:
    """探测 ffmpeg。找不到返回空串（视频降级成 [视频] 占位，不影响启动）。

    顺序：配置 ffmpeg_path → 环境变量 → PATH → imageio-ffmpeg → WorkBuddy 自带。
    """
    cands: list[str] = []

    def add(p) -> None:
        if not p:
            return
        s = str(p).strip().strip('"')
        if not s:
            return
        try:
            path = Path(s)
            if path.is_file() and str(path) not in cands:
                cands.append(str(path))
        except OSError:
            pass

    cfg = cfg or {}
    add(cfg.get("ffmpeg_path"))
    for key in ("FFMPEG_PATH", "FFMPEG_BINARY", "FFMPEG"):
        add(os.environ.get(key))
    add(shutil.which("ffmpeg"))
    add(shutil.which("ffmpeg.exe"))
    try:
        import imageio_ffmpeg                            # type: ignore[import-not-found]
        add(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:                                    # noqa: BLE001
        pass
    patterns: list[str] = []
    try:
        home = Path.home()
        patterns += [
            str(home / ".workbuddy/binaries/python/envs/*/Lib/site-packages/"
                         "imageio_ffmpeg/binaries/ffmpeg*.exe"),
            str(home / ".workbuddy/binaries/python/versions/*/Lib/site-packages/"
                         "imageio_ffmpeg/binaries/ffmpeg*.exe"),
        ]
    except Exception:                                    # noqa: BLE001
        pass
    try:
        exe = Path(sys.executable).resolve()
        for p in list(exe.parents)[:5]:
            patterns.append(str(p / "envs/*/Lib/site-packages/"
                                "imageio_ffmpeg/binaries/ffmpeg*.exe"))
            patterns.append(str(p / "Lib/site-packages/"
                                "imageio_ffmpeg/binaries/ffmpeg*.exe"))
    except Exception:                                    # noqa: BLE001
        pass
    patterns += [
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
        "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg",
    ]
    for pat in patterns:
        try:
            matches = glob.glob(pat) if any(c in pat for c in "*?[") else [pat]
        except Exception:                                # noqa: BLE001
            continue
        for m in sorted(matches):
            add(m)
    return cands[0] if cands else ""


def _safe_url(url: str) -> bool:
    try:
        p = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc)


class Media:
    def __init__(self, cache_dir: Path | str, config: dict | None = None) -> None:
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        cfg = config or {}
        self.max_w = max(80, min(232, int(cfg.get("image_max_width") or 200)))
        self.quality = max(40, min(90, int(cfg.get("image_quality") or 62)))
        self.max_bytes = max(256 * 1024, int(cfg.get("image_max_bytes") or MAX_BYTES))
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._pending: set[str] = set()
        self._queue_sem = threading.Semaphore(max(1, int(cfg.get("image_workers") or 2)))
        self.ffmpeg = find_ffmpeg(cfg)
        try:
            self.video_max_bytes = max(512 * 1024, int(
                cfg.get("video_max_bytes") or 16 * 1024 * 1024))
        except (TypeError, ValueError):
            self.video_max_bytes = 16 * 1024 * 1024
        try:
            self.video_timeout = max(5, int(cfg.get("video_timeout") or 20))
        except (TypeError, ValueError):
            self.video_timeout = 20
        self.ok_count = 0
        self.fail_count = 0
        self.last_error = ""

    # ------------------------------------------------------------ 缓存

    def path(self, key: str) -> Path:
        return self.dir / (re.sub(r"[^0-9a-zA-Z_-]", "", key or "x") + ".jpg")

    def have(self, key: str) -> bool:
        p = self.path(key)
        try:
            return p.is_file() and p.stat().st_size > 256
        except OSError:
            return False

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    # ------------------------------------------------------------ 下载

    def fetch(self, url: str) -> tuple[bool, bytes, str]:
        """下载原图。返回 (ok, bytes, err)。只接受 http(s)、限制大小与类型。"""
        if not _safe_url(url):
            return False, b"", "图片地址不合法"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) qq-nokia",
            "Accept": "image/*,*/*;q=0.8",
        })
        try:
            with self._opener.open(req, timeout=TIMEOUT) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and not any(ctype.startswith(t) for t in _OK_TYPES):
                    return False, b"", "不是图片（%s）" % ctype[:24]
                # 分块读并计数，避免恶意/异常的大文件把内存吃满
                buf = bytearray()
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > self.max_bytes:
                        return False, b"", "图片超过 %dKB 上限" % (self.max_bytes // 1024)
                return True, bytes(buf), ""
        except urllib.error.HTTPError as exc:
            return False, b"", "图片服务器返回 %d" % exc.code
        except urllib.error.URLError as exc:
            return False, b"", "图片下载失败：%s" % (getattr(exc, "reason", exc) or "超时")
        except TimeoutError:
            return False, b"", "图片下载超时"
        except Exception as exc:                            # noqa: BLE001
            return False, b"", "图片下载失败：%s" % type(exc).__name__

    # ------------------------------------------------------------ 缩图

    def build(self, raw: bytes) -> tuple[bool, bytes, int, int, str]:
        """原图字节 → 200px 宽 JPEG。GIF/WebP 动图只取第一帧。

        返回 (ok, jpeg, 宽, 高, err)。
        """
        try:
            import io

            from PIL import Image, ImageOps
        except Exception:                                   # noqa: BLE001
            return False, b"", 0, 0, "服务端没装 Pillow，无法缩图"
        try:
            with Image.open(io.BytesIO(raw)) as im:
                frames = int(getattr(im, "n_frames", 1) or 1)
                if frames > 1:
                    im.seek(0)                              # 动图：只取第一帧
                im = ImageOps.exif_transpose(im)
                # 透明必须先铺白底，否则 convert("RGB") 会把透明区变黑
                if im.mode in ("RGBA", "LA", "P", "PA"):
                    im = im.convert("RGBA")
                    flat = Image.new("RGB", im.size, (255, 255, 255))
                    flat.paste(im, mask=im.split()[-1])
                    im = flat
                else:
                    im = im.convert("RGB")
                if im.width > self.max_w:
                    im = im.resize(
                        (self.max_w, max(1, round(im.height * self.max_w / im.width))),
                        Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=self.quality,
                        optimize=True, progressive=False)
                data = buf.getvalue()
                if len(data) < 128:
                    return False, b"", 0, 0, "缩图结果异常"
                return True, data, im.width, im.height, ""
        except Exception as exc:                            # noqa: BLE001
            return False, b"", 0, 0, "图片格式不支持（%s）" % type(exc).__name__

    # ------------------------------------------------------------ 视频

    def fetch_video(self, url: str) -> tuple[bool, bytes, str]:
        """下载视频原文件（受 video_max_bytes 上限约束）。"""
        if not _safe_url(url):
            return False, b"", "视频地址不合法"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) qq-nokia",
            "Accept": "video/*,*/*;q=0.8",
        })
        try:
            with self._opener.open(req, timeout=TIMEOUT) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and not any(ctype.startswith(t) for t in (
                        "video/", "application/octet-stream",
                        "binary/octet-stream", "application/mp4",
                        "application/x-mpeg")):
                    return False, b"", "不是视频（%s）" % ctype[:24]
                buf = bytearray()
                while True:
                    chunk = resp.read(128 * 1024)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > self.video_max_bytes:
                        return False, b"", "视频超过 %dMB 上限" % max(
                            1, self.video_max_bytes // (1024 * 1024))
                if len(buf) < 128:
                    return False, b"", "视频文件为空"
                return True, bytes(buf), ""
        except urllib.error.HTTPError as exc:
            return False, b"", "视频服务器返回 %d" % exc.code
        except urllib.error.URLError as exc:
            return False, b"", "视频下载失败：%s" % (
                getattr(exc, "reason", exc) or "超时")
        except TimeoutError:
            return False, b"", "视频下载超时"
        except Exception as exc:                          # noqa: BLE001
            return False, b"", "视频下载失败：%s" % type(exc).__name__

    def _frame_from_video_bytes(self, raw: bytes,
                                tag: str = "video") -> tuple[bool, bytes, str]:
        """mp4 字节 → 第一帧 JPEG 字节。失败返回中文原因。"""
        if not self.ffmpeg:
            return False, b"", "服务端没找到 ffmpeg，无法提取视频首帧"
        name = re.sub(r"[^0-9a-zA-Z_-]", "", tag or "video") or "video"
        tmp = self.dir / (name + ".video.part")
        try:
            tmp.write_bytes(raw)
        except OSError as exc:
            return False, b"", "写临时视频失败：%s" % exc
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-i", str(tmp), "-frames:v", "1", "-q:v", "3",
               "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  timeout=self.video_timeout, check=False, **kw)
        except subprocess.TimeoutExpired:
            return False, b"", "视频抽帧超时（%ds）" % self.video_timeout
        except OSError as exc:
            return False, b"", "ffmpeg 启动失败：%s" % type(exc).__name__
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        if proc.returncode != 0 or not proc.stdout:
            lines = (proc.stderr or b"").decode(
                "utf-8", "replace").strip().splitlines()
            detail = lines[-1][:60] if lines else "视频里没有可解码的画面"
            return False, b"", "视频抽帧失败：%s" % detail
        return True, proc.stdout, ""

    def ensure_video(self, key: str, url: str) -> tuple[bool, str, int, int]:
        """确保缓存里有视频首帧（JPEG）；返回 (ok, err, 宽, 高)。"""
        if self.have(key):
            return True, "", 0, 0
        if not url:
            return False, "没有视频地址", 0, 0
        with self._lock_for(key):
            if self.have(key):
                return True, "", 0, 0
            if not self.ffmpeg:
                self.fail_count += 1
                self.last_error = "服务端没找到 ffmpeg，无法提取视频首帧"
                return False, self.last_error, 0, 0
            ok, raw, err = self.fetch_video(url)
            if not ok:
                self.fail_count += 1
                self.last_error = err
                return False, err, 0, 0
            ok, frame, err = self._frame_from_video_bytes(raw, key)
            if not ok:
                self.fail_count += 1
                self.last_error = err
                return False, err, 0, 0
            ok, data, w, h, err = self.build(frame)
            if not ok:
                self.fail_count += 1
                self.last_error = err
                return False, err, 0, 0
            dst = self.path(key)
            try:
                tmp = dst.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(dst)
            except OSError as exc:
                self.fail_count += 1
                self.last_error = "写缓存失败：%s" % exc
                return False, self.last_error, 0, 0
            self.ok_count += 1
            return True, "", w, h

    # ------------------------------------------------------------ 对外

    def ensure(self, key: str, url: str, kind: str = "image") -> tuple[bool, str, int, int]:
        """确保缓存存在；返回 (ok, err, 宽, 高)。同一 key 并发只做一次。"""
        if str(kind or "").lower() == "video":
            return self.ensure_video(key, url)
        if self.have(key):
            return True, "", 0, 0
        if not url:
            return False, "没有图片地址", 0, 0
        with self._lock_for(key):
            if self.have(key):
                return True, "", 0, 0
            ok, raw, err = self.fetch(url)
            if not ok:
                self.fail_count += 1
                self.last_error = err
                return False, err, 0, 0
            ok, data, w, h, err = self.build(raw)
            if not ok:
                self.fail_count += 1
                self.last_error = err
                return False, err, 0, 0
            dst = self.path(key)
            try:
                tmp = dst.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(dst)
            except OSError as exc:
                self.fail_count += 1
                self.last_error = "写缓存失败：%s" % exc
                return False, self.last_error, 0, 0
            self.ok_count += 1
            return True, "", w, h

    def size(self, key: str) -> tuple[int, int]:
        """读缓存图尺寸；没有文件返回 (0, 0)。只在页面渲染时对少量图调用。"""
        p = self.path(key)
        if not p.is_file():
            return 0, 0
        try:
            import io

            from PIL import Image
            with Image.open(io.BytesIO(p.read_bytes())) as im:
                return int(im.width), int(im.height)
        except Exception:                                   # noqa: BLE001
            return 0, 0

    def ensure_async(self, key: str, url: str, kind: str = "image") -> None:
        """后台预取。同一 key 不重复排队；并发受 semaphore 限制。"""
        if not url or self.have(key):
            return
        with self._guard:
            if key in self._pending:
                return
            self._pending.add(key)

        def _run() -> None:
            try:
                with self._queue_sem:
                    self.ensure(key, url, kind)
            finally:
                with self._guard:
                    self._pending.discard(key)
        try:
            threading.Thread(target=_run, name="media-" + key, daemon=True).start()
        except Exception:                                   # noqa: BLE001
            with self._guard:
                self._pending.discard(key)

    def stats(self) -> dict:
        try:
            files = [p for p in self.dir.glob("*.jpg") if p.is_file()]
            total = sum(p.stat().st_size for p in files)
        except OSError:
            files, total = [], 0
        return {"files": len(files), "bytes": total,
                "ok": self.ok_count, "fail": self.fail_count,
                "ffmpeg": bool(self.ffmpeg),
                "err": self.last_error or "-"}
