#!/usr/bin/env python3
"""P0 探针：在写业务之前，先把方案的 4 个未知量测清楚。

为什么单独做工具而不是边写边试
------------------------------
官方文档与第三方实测有 3 处互相矛盾（API 域名、主动消息是否停投、单聊被动窗口
60 分钟还是 5 分钟）。这些如果靠"写完发现不对再改"，返工的是整个协议层。
先把它们各自压成一个明确结论，再动业务代码。

子命令
    python tools/probe.py base          两个候选 API 域名各打一次 /gateway
    python tools/probe.py ws [--sec 90] 连网关，dump 收到的事件名（验证 intents）
    python tools/probe.py send --k u:xxx --text hi
                                        发一条，打印原始返回，判断窗口/主动消息
    python tools/probe.py all           依次跑 base + ws（60 秒）

凭据从 data/config.json 读（appid / secret），不接受命令行明文，避免进历史记录。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import botapi                                          # noqa: E402
import botws                                           # noqa: E402
import config                                          # noqa: E402


def _mask(s: str, keep: int = 4) -> str:
    s = str(s or "")
    return (s[:keep] + "…") if len(s) > keep else s


def cmd_base(cfg: dict, _args) -> int:
    print("=" * 66)
    print("① API 域名：api.bot.qq.com 还是 api.sgroup.qq.com")
    print("=" * 66)
    cands = [cfg.get("api_base"), cfg.get("api_base_fallback"),
             "https://api.bot.qq.com", "https://api.sgroup.qq.com"]
    seen: list[str] = []
    winner = ""
    for base in cands:
        base = str(base or "").rstrip("/")
        if not base or base in seen:
            continue
        seen.append(base)
        probe = dict(cfg)
        probe["api_base"] = base
        probe["api_base_fallback"] = base     # 禁止自动兜底，逐个单独验
        api = botapi.BotAPI(probe)
        tok = api.token()
        if not tok:
            print("  %-32s 凭据失败：%s" % (base, api.last_error or "未知"))
            continue
        ok, url, err = api.gateway()
        print("  %-32s %s  %s" % (
            base, "OK   " if ok else "FAIL ",
            (url if ok else err)[:48]))
        if ok and not winner:
            winner = base
    print()
    if winner:
        print("结论：用 %s" % winner)
        print("      （请把 data/config.json 的 api_base 设成它）")
        return 0
    print("结论：两个域名都不通，先检查 AppID / Secret 与网络")
    return 1


def cmd_ws(cfg: dict, args) -> int:
    print("=" * 66)
    print("② intents：能否收到群消息 / 单聊消息事件")
    print("=" * 66)
    seconds = max(10, int(getattr(args, "sec", 90) or 90))
    seen: dict[str, int] = {}
    samples: dict[str, dict] = {}
    dump_path = str(getattr(args, "dump", "") or "").strip()
    dump_fh = None
    if dump_path:
        # 事件原文（含 msg_id / openid）落盘，避免屏幕截断导致后面没法复现发送
        try:
            dump_fh = open(dump_path, "a", encoding="utf-8")
        except OSError as exc:
            print("  [warn] 打不开 %s：%s（继续，只是不落盘）" % (dump_path, exc))

    def on_event(name: str, data: dict) -> None:
        seen[name] = seen.get(name, 0) + 1
        if dump_fh:
            dump_fh.write(json.dumps({"t": name, "d": data}, ensure_ascii=False) + "\n")
            dump_fh.flush()
        if name not in samples:
            samples[name] = data
            print("\n  [首个 %s]" % name)
            print("  " + json.dumps(data, ensure_ascii=False)[:600].replace("\n", "\n  "))

    api = botapi.BotAPI(cfg)
    ws = botws.BotWS(api, cfg, on_event)
    ws.start()
    print("  正在连接网关（intents=%s，监听 %d 秒）…" % (cfg.get("intents"), seconds))
    print("  请现在做这几件事，才能测出结论：")
    print("    · 私聊机器人发一句「c2c 测试」")
    print("    · 在群里 @ 机器人 发一句「群 @ 测试」")
    print("    · 在群里（不 @）发一句「群全量测试」")
    print()
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(2)
        st = ws.status()
        print("  … connected=%s events=%d err=%s" % (
            st["connected"], st["events"], st["err"]), end="\r")
        if not st["connected"] and "intents" in str(st["err"]).lower():
            break
    ws.stop()
    if dump_fh:
        dump_fh.close()
    print()
    print("\n  收到的事件：")
    if not seen:
        print("    （无）—— 检查是否已把机器人加为好友/拉进群，以及 intents 是否正确")
    for name, n in sorted(seen.items()):
        print("    %-28s %d 次" % (name, n))
    print()
    print("  判读：")
    print("    C2C_MESSAGE_CREATE         → 单聊可用")
    print("    GROUP_AT_MESSAGE_CREATE    → 群里 @ 可用")
    print("    GROUP_MESSAGE_CREATE       → 群全量消息可用（群主需开「接收全部消息」）")
    print("    只有前两个 → 群聊降级为「只处理 @」，方案 3.3 节已预留该分支")
    return 0


def cmd_send(cfg: dict, args) -> int:
    k = str(getattr(args, "k", "") or "").strip()
    text = str(getattr(args, "text", "") or "").strip() or "probe 测试"
    if not k or ":" not in k:
        print("需要 --k，形如 u:<openid> 或 g:<group_openid>")
        return 2
    kind, peer = ("group", k[2:]) if k.startswith("g:") else ("c2c", k[2:])
    print("=" * 66)
    print("③④ 主动消息 / 被动窗口")
    print("=" * 66)
    api = botapi.BotAPI(cfg)
    t0 = time.time()
    ok, mid, err = api.send_text(kind, peer, text)      # 不带 msg_id = 主动消息
    dt = time.time() - t0
    print("  发往 %s（%.0f ms）" % (k, dt * 1000))
    if ok:
        print("  主动消息：**成功**，id=%s" % mid)
        print("  结论：主动消息仍可投递，超窗口时可以用主动消息兜底")
        return 0
    print("  主动消息：失败 —— %s" % err)
    print()
    print("  判读：")
    print("    提示「超出回复时间窗」/ 额度类 → 只能被动回复（方案 3.2 的预期）")
    print("    提示 token/权限类          → 检查 AppID/Secret 或机器人是否在该会话中")
    return 1


def _last_inbound(cfg: dict, k: str) -> tuple[str, int]:
    """从库里取该会话最近一条入站 (msg_id, ts)。

    被动回复必须带真实 msg_id，凭空编一个平台会拒，测出来的结论是假的。
    """
    import sqlite3

    path = Path(str(cfg.get("data_dir") or (ROOT / "data"))) / "bot.db"
    if not path.is_file():
        return "", 0
    try:
        con = sqlite3.connect(str(path), timeout=3)
        row = con.execute("SELECT value FROM meta WHERE key=?",
                          ("inbound:" + k,)).fetchone()
        con.close()
    except sqlite3.Error:
        return "", 0
    if not row or not row[0]:
        return "", 0
    parts = str(row[0]).split("|")
    try:
        return parts[0], int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return parts[0], 0


def cmd_channels(cfg: dict, args) -> int:
    """把三条发送通道一次性全测，出对照表。

    为什么一次测三条：只测一条的话，「失败」既可能是没权限，也可能是窗口过期或
    seq 撞车，分不清就只能反复试——那是在浪费使用者时间。三条一起跑，
    哪条通、哪条断，一眼能看出来。
    """
    k = str(getattr(args, "k", "") or "").strip()
    if not k or ":" not in k:
        print("需要 --k，形如 u:<openid> 或 g:<group_openid>")
        return 2
    kind, peer = ("group", k[2:]) if k.startswith("g:") else ("c2c", k[2:])
    api = botapi.BotAPI(cfg)
    mid, ts = _last_inbound(cfg, k)
    print("=" * 66)
    print("三条发送通道对照测试 → %s（%s）" % (k, "群" if kind == "group" else "私聊"))
    print("=" * 66)
    if mid:
        print("  最近入站 msg_id：%s…（%d 秒前）" % (mid[:28], time.time() - ts))
    else:
        print("  没找到入站记录：只能测唤醒与主动两条")
    print()

    rows: list[tuple[str, str]] = []
    tag = "[%s]" % time.strftime("%H:%M:%S")

    if mid:
        ok, _i, err = api.send_text(kind, peer, "%s 被动回复测试" % tag,
                                    msg_id=mid, msg_seq=1)
        rows.append(("① 被动回复", "可用" if ok else ("失败：" + err)))
        time.sleep(1)

    if kind == "c2c":
        ok, _i, err = api.send_text(kind, peer, "%s 唤醒测试" % tag, wakeup=True)
        rows.append(("② 唤醒 is_wakeup", "可用" if ok else ("失败：" + err)))
        time.sleep(1)
    else:
        rows.append(("② 唤醒 is_wakeup", "不适用（只有私聊支持）"))

    ok, _i, err = api.send_text(kind, peer, "%s 主动消息测试" % tag)
    rows.append(("③ 主动消息", "可用" if ok else ("失败：" + err)))

    for name, res in rows:
        print("  %-18s %s" % (name, res))
    print()
    print("判读：")
    print("  私聊只要有任意一条通，就代表「随时能回」，一对一体验成立")
    print("  ② 唤醒报「召回消息已达区间上限」= 配额用完，不代表通道坏了（会自动退避）")
    print("  ③ 组的主动消息要看群有没有开「主动回复权限」：")
    print("     开了 → 可用（实测连发 3 条全成功）；没开 → 报「主动消息失败, 无权限」")
    return 0 if any(r[1] == "可用" for r in rows) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="QQ 官方 Bot P0 探针")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("base").set_defaults(fn=cmd_base)
    w = sub.add_parser("ws")
    w.add_argument("--sec", type=int, default=90)
    w.add_argument("--dump", default="",
                   help="把完整原始事件按 JSONL 追加写到该文件")
    w.set_defaults(fn=cmd_ws)
    s = sub.add_parser("send")
    s.add_argument("--k", default="")
    s.add_argument("--text", default="")
    s.set_defaults(fn=cmd_send)
    c = sub.add_parser("channels", help="一次测完 被动/唤醒/主动 三条通道")
    c.add_argument("--k", required=True)
    c.set_defaults(fn=cmd_channels)
    a = sub.add_parser("all")
    a.add_argument("--sec", type=int, default=60)
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                    # noqa: BLE001
        pass

    cfg = config.load()
    if not config.has_credentials(cfg):
        print("还没配置凭据。请在 data/config.json 里填 appid 与 secret：")
        print('  {"appid": "你的AppID", "secret": "你的AppSecret"}')
        return 2
    print("AppID：%s  接口：%s  intents=%s\n"
          % (_mask(cfg.get("appid")), config.effective_api_base(cfg), cfg.get("intents")))

    if args.cmd == "all":
        rc = cmd_base(cfg, args)
        print()
        return cmd_ws(cfg, args) if rc == 0 else rc
    return args.fn(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
