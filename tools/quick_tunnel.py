#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NokiaWeb Quick Tunnel 启动器（cloudflared 免账号模式）

把本机服务临时暴露到公网 HTTPS，供 Nokia 220 4G 上的 Opera Mini 访问。
不需要 Cloudflare 账号，不需要自有域名，不需要域名 NS 指向 Cloudflare。

做四件事：
  1. 清掉上次遗留的 quick tunnel 进程
     —— 只认两种来源：本脚本写的 pidfile、固定 metrics 端口上的监听者；
        因此绝不会误伤 Windows 服务方式运行的 token 隧道
  2. 启动 cloudflared quick tunnel
  3. 从输出里抓出 https://xxx.trycloudflare.com 域名，
     写入 data/tunnel_url.txt、复制到剪贴板
  4. 验一次公网可达性，确认链路真的通了

用法：
    python tools/quick_tunnel.py                  # 默认 http://127.0.0.1:8500
    python tools/quick_tunnel.py --port 8080
    python tools/quick_tunnel.py --url http://127.0.0.1:9000
    python tools/quick_tunnel.py --no-verify      # 跳过公网可达性验证
    python tools/quick_tunnel.py --metrics-port 20301   # 换一个"认人"端口

停止：在本窗口按 Ctrl+C

注意：quick tunnel 的域名每次启动都会变化，这是 Cloudflare 免费模式的固有限制。
"""

from __future__ import annotations

import argparse
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
URL_FILE = DATA_DIR / "tunnel_url.txt"
LOG_FILE = DATA_DIR / "tunnel.log"
PID_FILE = DATA_DIR / "tunnel.pid"

# quick tunnel 的域名形如 https://three-words-here.trycloudflare.com
TUNNEL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com")

CF_CANDIDATES = (
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
)

# 固定 metrics 端口，用来精确识别"我们自己启动的"隧道进程。
# 不固定的话 cloudflared 会在 20241-20245 里动态挑一个，而 20241 已被
# Windows 服务方式运行的 token 隧道占用，容易混淆，也导致无法按端口认人。
#
# 每个项目必须用各自不同的 metrics 端口：清理逻辑是按这个端口"认人"的，
# 与 gallery-nokia（20299）共用就会把那条正常运行的隧道一起杀掉。
DEFAULT_METRICS_PORT = 20300


def log(msg: str = "") -> None:
    """同时输出到控制台和 data/tunnel.log（日志便于事后排错）。"""
    print(msg, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError:
        pass


def find_cloudflared() -> str | None:
    for cand in CF_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return shutil.which("cloudflared")


def _is_cloudflared_pid(pid: int) -> bool:
    """确认该 PID 确实是 cloudflared，避免误杀被复用的 PID。"""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="gbk", errors="replace", timeout=10,
        ).stdout or ""
        return "cloudflared" in out.lower()
    except Exception:
        return False


def _terminate(pid: int) -> str:
    """终止进程，返回实际生效的方式名；全部失败返回空串。

    优先 taskkill（规范路径）。某些受限环境会拒绝访问，此时退回
    Windows API 强杀——这条路在实测的受限环境里是有效的。
    """
    try:
        r = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=15)
        if r.returncode == 0:
            return "taskkill"
    except Exception:
        pass
    try:
        import ctypes
        PROCESS_TERMINATE = 0x0001
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            ok = k32.TerminateProcess(handle, 1)
            k32.CloseHandle(handle)
            if ok:
                return "TerminateProcess"
    except Exception:
        pass
    return ""


def _pids_listening_on(port: int) -> list[int]:
    """从 netstat 里找出正在监听指定端口的 PID。"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             encoding="gbk", errors="replace", timeout=20).stdout or ""
    except Exception:
        return []
    pattern = re.compile(rf"[:\]]{port}\s+\S+\s+LISTENING\s+(\d+)", re.IGNORECASE)
    pids: list[int] = []
    for line in out.splitlines():
        m = pattern.search(line)
        if m:
            pid = int(m.group(1))
            if pid not in pids:
                pids.append(pid)
    return pids


def cleanup_old_tunnels(metrics_port: int = DEFAULT_METRICS_PORT) -> int:
    """清掉遗留的 quick tunnel 进程，返回清掉的数量。

    只认两种来源（本项目的 pidfile、本项目的 metrics 端口），因此绝不会误伤
    Windows 服务方式运行的 token 隧道（默认 20241），也不会误伤其它项目
    （例如 gallery-nokia 用的 20299）。
    """
    targets: list[tuple[int, str]] = []

    # 来源一：上次运行留下的 pidfile（由本脚本自己写，记录的是 cloudflared 的 PID）
    if PID_FILE.exists():
        try:
            targets.append((int(PID_FILE.read_text(encoding="utf-8").strip()), "pidfile"))
        except (ValueError, OSError):
            pass
        try:
            PID_FILE.unlink()
        except OSError:
            pass

    # 来源二：本项目的固定 metrics 端口上的监听者
    for pid in _pids_listening_on(metrics_port):
        if all(pid != p for p, _ in targets):
            targets.append((pid, f"metrics 端口 {metrics_port}"))

    killed = 0
    for pid, src in targets:
        if not _is_cloudflared_pid(pid):
            if src == "pidfile":
                log(f"      pidfile 记录的 PID {pid} 已不存在或不是 cloudflared，忽略。")
            continue
        how = _terminate(pid)
        if how:
            log(f"      已终止遗留隧道 PID {pid}（来源：{src}，方式：{how}）。")
        else:
            log(f"      [警告] 无法终止 PID {pid}，请手动结束该 cloudflared 进程。")
        killed += 1

    return killed


def check_local(port: int) -> tuple[bool, str]:
    """确认本地服务是否在跑。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/",
                                     headers={"User-Agent": "NokiaWeb-Tunnel/1.0"})
        with opener.open(req, timeout=5) as r:
            return True, f"HTTP {r.status}，页面 {len(r.read())} 字节"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"


def resolve_edge_ip(host: str, tries: int = 6, gap: int = 4) -> str | None:
    """解析 trycloudflare 域名到边缘 IP。

    为什么要费这个劲：域名是刚创建的，Windows DNS 客户端会缓存负结果，
    socket.getaddrinfo 往往要过一会儿才通；而 Cloudflare 自己的 NS 其实已经生效了。
    所以先试系统解析，失败就退回 nslookup 直接问 DNS 服务器。
    """
    for i in range(tries):
        try:
            return socket.getaddrinfo(host, 443, socket.AF_INET)[0][4][0]
        except Exception:
            pass
        try:
            r = subprocess.run(["nslookup", host], capture_output=True, text=True,
                               encoding="gbk", errors="replace", timeout=15)
            ips = re.findall(r"(?:\d{1,3}\.){3}\d{1,3}", r.stdout or "")
            if ips:
                return ips[-1]
        except Exception:
            pass
        if i < tries - 1:
            log(f"      …等待 DNS 生效（{i + 1}/{tries}）")
            time.sleep(gap)
    return None


def verify_public(url: str) -> tuple[bool | None, str]:
    """从本机验一次公网链路，返回 (是否成功, 描述)。None 表示本机解析受限、无法判定。

    有意直连边缘 IP 并自带 Host 头与 SNI，绕开本机 DNS 缓存问题。
    """
    host = url.split("//", 1)[1].rstrip("/")
    ip = resolve_edge_ip(host)
    if not ip:
        return None, "本机 DNS 暂时解析不出该域名"
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((ip, 443), timeout=20) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                req = (
                    f"GET / HTTP/1.1\r\nHost: {host}\r\n"
                    "User-Agent: NokiaWeb-Tunnel/1.0\r\nConnection: close\r\n\r\n"
                )
                tls.sendall(req.encode())
                buf = []
                while True:
                    chunk = tls.recv(8192)
                    if not chunk:
                        break
                    buf.append(chunk)
        raw = b"".join(buf).decode("utf-8", "replace")
        head, _, body = raw.partition("\r\n\r\n")
        status = head.splitlines()[0] if head else "无响应"
        return True, f"{status}（边缘 IP {ip}，正文 {len(body.encode())} 字节）"
    except Exception as exc:
        return False, f"直连 {ip} 失败：{type(exc).__name__}: {getattr(exc, 'reason', exc)}"


def copy_to_clipboard(text: str) -> bool:
    try:
        subprocess.run("clip", input=text, text=True, shell=True,
                       capture_output=True, timeout=10, check=False)
        return True
    except Exception:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="NokiaWeb Quick Tunnel 启动器")
    parser.add_argument("--port", type=int, default=8500, help="本地服务端口（默认 8500）")
    parser.add_argument("--url", default="", help="直接指定本地源地址，覆盖 --port")
    parser.add_argument("--no-verify", action="store_true", help="跳过公网可达性验证")
    parser.add_argument("--metrics-port", type=int, default=DEFAULT_METRICS_PORT,
                        help="cloudflared metrics 端口，用于识别本项目隧道（默认 %d）"
                             % DEFAULT_METRICS_PORT)
    args = parser.parse_args()

    try:                                       # Windows 控制台中文输出
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    origin = args.url or f"http://127.0.0.1:{args.port}"

    log("=" * 60)
    log("  NokiaWeb Quick Tunnel")
    log(f"  本地源： {origin}")
    log("=" * 60)
    log()

    cf = find_cloudflared()
    if not cf:
        log("[错误] 找不到 cloudflared.exe。")
        log("       已查找：C:\\Program Files (x86)\\cloudflared\\cloudflared.exe")
        log("                C:\\Program Files\\cloudflared\\cloudflared.exe")
        log("                以及 PATH 中的 cloudflared")
        log()
        return 1

    log(f"[1/4] 清理遗留的隧道进程…")
    n = cleanup_old_tunnels(args.metrics_port)
    log(f"      清理完成（终止 {n} 个）。")
    log()

    log(f"[2/4] 检查本地服务是否在跑…")
    ok, detail = check_local(args.port)
    if ok:
        log(f"      本地服务正常：{detail}")
    else:
        log(f"      [警告] 本地 {origin} 不可达：{detail}")
        log("             隧道仍会启动，但访问时会报 502。")
        log("             请先运行 start.bat 把服务起起来。")
    log()

    log("[3/4] 启动隧道，等待分配域名…")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    args_cf = [cf, "tunnel", "--url", origin, "--no-autoupdate",
               "--metrics", f"127.0.0.1:{args.metrics_port}"]

    proc = subprocess.Popen(
        args_cf, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    # 自己写 pidfile：cloudflared 的 --pidfile 实测写出的 PID 与真实进程不符，
    # 而 Popen 给的 PID 是确定的，下次启动才能准确清掉。
    try:
        PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    except OSError:
        pass

    url = None
    deadline = time.time() + 60
    try:
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            log("      | " + line.rstrip())
            if url is None:
                m = TUNNEL_RE.search(line)
                if m:
                    url = m.group(0)
                    break
    except KeyboardInterrupt:
        log("\n已被用户中断。")
        _shutdown(proc)
        return 130

    if not url:
        log()
        log("[错误] 60 秒内没拿到域名，隧道启动失败。")
        _shutdown(proc)
        return 1

    # 落盘 + 剪贴板
    try:
        URL_FILE.write_text(url + "\n", encoding="utf-8")
    except OSError:
        pass
    in_clip = copy_to_clipboard(url)

    log()
    log("=" * 60)
    log("  公网地址（有效期 = 本窗口存活期间）")
    log()
    log(f"    {url}")
    log()
    log(f"  已写入：{URL_FILE.relative_to(ROOT_DIR)}")
    if in_clip:
        log("  已复制到剪贴板，可直接粘贴。")
    log("=" * 60)

    if not args.no_verify:
        log()
        log("[4/4] 验证公网可达性…")
        vok, vdetail = verify_public(url)
        if vok is True:
            log(f"      公网已通：{vdetail}")
            log("      在电脑浏览器打开该地址，应该看到 QQ 会话列表（设了口令则是口令页）。")
        elif vok is None:
            log(f"      无法从本机判定：{vdetail}")
            log("      这是本机 DNS 缓存导致的，不影响 Opera Mini（它从海外解析）。")
            log("      直接让 Nokia 真机试即可，或在电脑浏览器里手动打开确认。")
        else:
            log(f"      [警告] 验证失败：{vdetail}")
            log("      tunnel 已建立但本机连不上边缘，常见原因是本机代理/防火墙。")
            log("      请先用电脑浏览器试一次；若也打不开再考虑排查网络。")
    else:
        log()
        log("[4/4] 已跳过公网验证。")

    log()
    log("-" * 60)
    log("  Nokia 220 4G 上的操作顺序：")
    log(f"    1. Opera Mini 打开  {url}")
    log("    2. 首次进入会看到带 t= 的地址，正常现象，把它存成书签即可")
    log("    3. 之后靠书签进入，不用再输域名（地址用完即失效）")
    log()
    log("  提醒：地址是公开的，任何人都能打开；长期挂在公网前，")
    log("        请在 data/config.json 里同时设置 access_code 与 event_key。")
    log("-" * 60)
    log()
    log("隧道运行中… 按 Ctrl+C 停止。")
    log()

    # 持续转发日志，直到退出
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            log("      | " + line.rstrip())
    except KeyboardInterrupt:
        log("\n正在停止隧道…")
    finally:
        _shutdown(proc)

    log("隧道已停止。")
    return 0


def _shutdown(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    for f in (PID_FILE,):
        try:
            f.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
