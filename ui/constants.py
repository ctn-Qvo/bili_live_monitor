# -*- coding: utf-8 -*-
"""UI 常量 - 固定尺寸，不动态变化"""

# ============================================================
#  窗口尺寸（固定，禁止动态变化）
# ============================================================
WINDOW_W = 1420
WINDOW_H = 960
WINDOW_RESIZABLE = False

MAIN_W = 1400
MAIN_H = 940

LEFT_W = 260
MID_W = 824
RIGHT_W = 300
GAP = 8

# ============================================================
#  颜色
# ============================================================
BG_ROOT = "#0d1117"
BG_PANEL = "#161b22"
BG_CARD = "#21262d"
BG_INPUT = "#0d1117"
BG_HOVER = "#30363d"
BORDER = "#30363d"
FG_MAIN = "#e6edf3"
FG_SUB = "#8b949e"
FG_DIM = "#6e7681"
ACCENT = "#2dd4bf"
ACCENT_HOVER = "#26b8a4"
SUCCESS = "#3fb950"
WARN = "#d29922"
DANGER = "#f85149"
INFO = "#58a6ff"
PURPLE = "#bc8cff"

# ============================================================
#  字体
# ============================================================
FONT_TITLE = ("Microsoft YaHei UI", 12, "bold")
FONT_HEAD = ("Microsoft YaHei UI", 10, "bold")
FONT_BODY = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_TINY = ("Microsoft YaHei UI", 8)
FONT_TS = ("Consolas", 9)
FONT_PK = ("Microsoft YaHei UI", 11, "bold")
FONT_PK_BIG = ("Microsoft YaHei UI", 14, "bold")
FONT_WATCHED_BIG = ("Microsoft YaHei UI", 26, "bold")
FONT_PAGE_BTN = ("Microsoft YaHei UI", 11, "bold")
FONT_PAGE_INFO = ("Microsoft YaHei UI", 11, "bold")
FONT_TOOLBAR_LBL = ("Microsoft YaHei UI", 10, "bold")

# ============================================================
#  事件样式
# ============================================================
EVENT_COLORS = {
    "white": FG_MAIN, "green": SUCCESS, "yellow": WARN,
    "cyan": ACCENT, "magenta": PURPLE, "red": DANGER,
    "blue": INFO, "dim": FG_DIM,
}

TOP_KEYS = ["连接", "直播", "人气", "在线", "弹幕", "礼物", "SC"]

# ============================================================
#  播放器选项
# ============================================================
QUALITY_OPTIONS = [
    ("原画", 10000), ("蓝光", 400), ("超清", 250),
    ("高清", 150), ("流畅", 80),
]
PLATFORM_OPTIONS = [
    ("HTTP-FLV (web)", "web"),
    ("HLS / M3U8 (h5)", "h5"),
]

# ============================================================
#  PK 面板
# ============================================================
PK_STALE_TIMEOUT = 300.0

# ============================================================
#  播放按钮样式
# ============================================================
PLAY_BTN_BG = SUCCESS
PLAY_BTN_FG = "#0d1117"
PLAY_BTN_ACTIVE_BG = "#31a04c"
PLAY_BTN_ACTIVE_FG = "#0d1117"
STOP_BTN_BG = DANGER
STOP_BTN_FG = "#ffffff"
STOP_BTN_ACTIVE_BG = "#c0392b"
STOP_BTN_ACTIVE_FG = "#ffffff"
PLAY_BTN_TEXT = "播放"
STOP_BTN_TEXT = "停止"

# ============================================================
#  其他
# ============================================================
DANMU_MAX_LEN = 40
EMOTE_PAGE_SIZE = 5

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
       "AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/120.0 Safari/537.36")

_AREA_MEM_CACHE = {}

_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

# 队列 / 缓存阈值
POLL_BATCH = 200           # 单次 poll 最多消费事件数
POLL_INTERVAL_MS = 80      # 轮询间隔
QUEUE_WARN_THRESHOLD = 2000  # 队列堆积告警阈值
MAX_EVENT_LINES = 800      # 弹幕最大保留行
MAX_INTERACT_LINES = 500   # 互动最大保留行
AVATAR_MAX = 400           # UI 头像缓存上限
AVATAR_CLEAN_INTERVAL = 300.0  # 头像清理间隔
RANK_MIN_INTERVAL = 0.5    # 高能榜最小刷新间隔