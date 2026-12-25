"""bot-nokia 配置读取。

约定：默认项写在 DEFAULTS；本机凭据（appid / secret / access_code）只放
data/config.json，不进代码、不入文档、不进发布包、不打日志。
config.example.json 是给别人的空白模板。
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "data" / "config.json"

DEFAULTS: dict = {
    "host": "127.0.0.1",
    "port": 8600,                # 与 qq-nokia 的 8500 错开，两者可并存
    "title": "QQ 机器人",
    "access_code": "",           # 页面访问口令；空 = 不启用（仅限本机）
    # ---- 官方 Bot 凭据（data/config.json，绝不外传）----
    "appid": "",
    "secret": "",
    # ---- 接口地址 ----
    # 注意：官方文档写 api.sgroup.qq.com，2026-11 有第三方实测称已统一到
    # api.bot.qq.com。P0 探针会两个都打一次确认，别硬编码信一个。
    "api_base": "https://api.bot.qq.com",
    "api_base_fallback": "https://api.sgroup.qq.com",
    "token_url": "https://bots.qq.com/app/getAppAccessToken",
    "sandbox": False,            # true 走 sandbox.api.sgroup.qq.com，只收沙箱事件
    # intents 位掩码：1<<25 = 33554432 = GROUP_AND_C2C_EVENT（群 + 单聊）
    "intents": 33554432,
    "ws_enabled": True,          # 关掉则只做主动发送/手动刷新，不收实时事件
    # ---- 业务参数 ----
    "api_timeout": 8,            # 单次外部 API 超时（秒）
    "hard_timeout": 25,          # 一次页面请求的外部调用总预算（秒）
    "page_size": 12,             # 会话页每页消息数
    "list_size": 10,             # 首页每页会话数
    "message_limit": 500,        # 单条消息最大字符数
    # 合并转发「聊天记录」常带整段模板文本（=== 消息 N === / [消息内容]…），
    # 500 字会把后半段直接截掉；单独放宽，普通消息仍受 message_limit 约束。
    "forward_limit": 1200,
    "max_page_bytes": 15 * 1024,
    # ---- 被动回复窗口（秒）----
    # 只用于界面提示，**从不用来拦截发送**。实测（2026-11-28）：
    # 群窗口比文档的 5 分钟宽（390 秒前的 msg_id 仍成功）；
    # 私聊另有唤醒通道（is_wakeup，30 天）与主动消息，基本随时可回。
    "reply_window_group": 300,
    "reply_window_c2c": 3600,
    # 一对一优先：私聊会话整体置顶（私聊有唤醒通道，是主入口）
    "pin_c2c": True,
    # 唤醒通道配额用完后的退避秒数（实测「召回消息已达区间上限」会持续一段时间）
    "wakeup_cooldown_sec": 21600,
    # ---- 零 JS 自动更新（HTTP Refresh 头 + meta 双通道）----
    # 只在第 1 页生效；URL 加 au=0 可临时关掉（打字时用，避免刷新清空输入框）。
    "auto_refresh_sec": 45,
    "auto_refresh_list_sec": 60,
    # ---- emoji：服务端用 Segoe UI Emoji 渲染成小 PNG，手机端只收图片 ----
    "emoji_px": 20,
    "emoji_per_msg": 8,
    "emoji_per_page": 32,
    # ---- 图片：服务端下载并缩到 200px 宽 JPEG（动图取第一帧）----
    "image_max_width": 200,
    "image_quality": 62,
    "image_max_bytes": 8 * 1024 * 1024,
    "image_workers": 2,
    "images_per_page": 6,
    "sticker_px": 128,
    # ---- 视频：官方附件只有 video/mp4（无封面字段），服务端用 ffmpeg 抽第一帧 ----
    # 若附件里另有 cover/thumb/preview 字段则优先用封面（见 events.classify_attachments）。
    # ffmpeg_path 留空时自动探测：PATH → FFMPEG_PATH → imageio-ffmpeg 自带二进制。
    "video_max_bytes": 16 * 1024 * 1024,
    "video_timeout": 20,
    "ffmpeg_path": "",
    # ---- 事件归档：把收到的原始事件按天追加到 data/events-YYYYMMDD.jsonl ----
    # 官方没有历史消息接口，归档是唯一能事后复盘的东西；关掉不影响收发。
    "event_archive": True,
    "event_archive_days": 7,
    # ---- 消息收藏：收藏时把图片副本存到 data/favorites/，不依赖媒体缓存 ----
    "fav_page_size": 6,          # 收藏列表每页条数
    # ---- 群内 @ 自动回复（「激活」）----
    # 实测（2026-12-11，真群）：群开了「接收全部消息」后，@ 机器人的消息走
    # GROUP_MESSAGE_CREATE，唯一可靠判据是 mentions[].is_you（@ 别的 bot 时为 False）。
    # 回复用入站 msg_id 走被动通道；回复里 @ 提问者需 markdown 消息（msg_type=2）。
    "at_reply": True,             # 总开关：群里 @ 到机器人就自动回一句
    "at_reply_text": "在",        # 回复正文（会先清洗 markdown 特殊字符）
    "at_reply_mention": True,     # 回复里 @ 回提问者（需 markdown，可能触发平台审核更严）
    "at_reply_cooldown": 3,       # 同一会话最短间隔秒，防连点刷屏
    # 群里**主动** @ 别的机器人（凯伊 / AL_1S）：页面上多一个「@ 目标」选择框。
    # 名册不在这里配 —— openid 属于群成员标识，落库自动学习（表 bots），
    # 这样既不会进仓库，新机器人 @ 一次就认得了。
    "bot_at": True,
    # 数据目录：默认 <项目>/data。自检用它把 emoji/图片缓存指到临时目录。
    "data_dir": "",
}

_INT_KEYS = ("port", "intents", "api_timeout", "hard_timeout", "page_size",
             "list_size", "message_limit", "forward_limit", "max_page_bytes",
             "reply_window_group", "reply_window_c2c", "wakeup_cooldown_sec",
             "auto_refresh_sec", "auto_refresh_list_sec",
             "emoji_px", "emoji_per_msg", "emoji_per_page",
             "image_max_width", "image_quality", "image_max_bytes",
             "image_workers", "images_per_page", "sticker_px",
             "video_max_bytes", "video_timeout",
             "event_archive_days", "fav_page_size", "at_reply_cooldown")

_STR_KEYS = ("access_code", "appid", "secret", "api_base", "api_base_fallback",
             "token_url", "data_dir", "title", "host", "at_reply_text",
             "ffmpeg_path")


def load(path: str | Path | None = None) -> dict:
    """读配置并合并默认值。坏 JSON 不崩，退回默认值并打日志。"""
    cfg = copy.deepcopy(DEFAULTS)
    target = Path(path) if path else CONFIG_FILE
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
        except (OSError, ValueError) as exc:
            sys.stderr.write("[cfg] 读 %s 失败，用默认值：%s\n" % (target, exc))
    for key in _INT_KEYS:
        try:
            cfg[key] = int(cfg[key])
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    for key in _STR_KEYS:
        cfg[key] = str(cfg.get(key) or "").strip()
    # JSON 的 true/false 不能被 int() 吃掉，单独兜布尔项
    for key in ("sandbox", "ws_enabled", "pin_c2c", "event_archive",
                "at_reply", "at_reply_mention", "bot_at"):
        val = cfg.get(key)
        cfg[key] = (str(val).lower() in ("1", "true", "yes", "on")
                    if isinstance(val, str) else bool(val))
    cfg["api_base"] = cfg["api_base"].rstrip("/")
    cfg["api_base_fallback"] = cfg["api_base_fallback"].rstrip("/")
    cfg["token_url"] = cfg["token_url"].rstrip("/")
    return cfg


def effective_api_base(cfg: dict) -> str:
    """沙箱模式优先；否则用 api_base，探针发现不通时由调用方切 fallback。"""
    if cfg.get("sandbox"):
        return "https://sandbox.api.sgroup.qq.com"
    return str(cfg.get("api_base") or DEFAULTS["api_base"])


def has_credentials(cfg: dict) -> bool:
    return bool(str(cfg.get("appid") or "").strip()
                and str(cfg.get("secret") or "").strip())
