# -*- coding: utf-8 -*-
"""配色 / 字体 / 缓存 / Cookie 字段"""

# ---------- 配色 ----------
BG_MAIN = "#1e272e"
BG_PANEL = "#2c3e50"
BG_CARD = "#34495e"
BG_INPUT = "#22313f"
BG_BORDER = "#3d566e"
FG_MAIN = "#ecf0f1"
FG_SUB = "#95a5a6"
FG_DIM = "#6e7681"
ACCENT = "#1abc9c"
BTN_PRIMARY = "#2ecc71"
BTN_PRIMARY_HOVER = "#27ae60"
BTN_DANGER = "#e74c3c"
BTN_DANGER_HOVER = "#c0392b"
BTN_NEUTRAL = "#7f8c8d"
BTN_NEUTRAL_HOVER = "#95a5a6"
BTN_INFO = "#3498db"
BTN_INFO_HOVER = "#2980b9"
BTN_WARN = "#f39c12"
WARN = "#f1c40f"

# ★ 风控验证状态颜色
RISK_WARN = "#e67e22"
RISK_OK = "#2ecc71"
RISK_ERR = "#e74c3c"

# ---------- 字体 ----------
FONT_TITLE = ("Microsoft YaHei UI", 16, "bold")
FONT_HEAD = ("Microsoft YaHei UI", 11, "bold")
FONT_BODY = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_TINY = ("Microsoft YaHei UI", 8)
FONT_BTN = ("Microsoft YaHei UI", 10, "bold")
FONT_MONO = ("Consolas", 10)

# ---------- 缓存 ----------
_COUNTRY_LIST_CACHE = {"common": [], "others": [], "loaded": False}
_MEDAL_CACHE = {"items": None, "loaded": False, "loading": False}

# 上次读取浏览器 cookie 失败原因
_LAST_COOKIE_READ_ERROR = {"msg": "", "app_bound": False}

# ---------- 登录需要的 cookie 字段 ----------
BILI_COOKIE_NAMES = (
    "SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5",
    "buvid3", "buvid4", "buvid_fp", "b_nut", "bili_ticket",
    "bili_ticket_expires", "sid", "fingerprint", "LIVE_BUVID",
    "CURRENT_FNVAL", "CURRENT_QUALITY",
)


def _fmt_cid(code, name):
    return f"+{code}  {name}"