# -*- coding: utf-8 -*-
"""TkUI 主窗口 - 组合所有 Mixin + 防卡队列 + 按钮永不截断

分区显示修复（本版）：
- 分区映射表加载失败改为无限重试（8s/16s/32s/60s 封顶），不再 3 次放弃。
- 房间分区请求改为周期巡检（每 10 秒扫一遍），任何缺数据房间都会被补拉。
- 单房间分区请求增加双接口兜底：Room/get_info 失败自动换 getInfoByRoom。
- 分区信息允许"补缺"：只有 id 或只有 name 时，新到值会填入空位。
- 胶囊在完全无数据时显示"加载中…"，而不是" —"，避免启动瞬时误解。
- 卡片区域显示三级回退：完整路径 → 短名 → "分区 id"，绝不留空。
"""
import json
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

import account
import avatar_cache
import live_area
import live_player
from logger import log, log_err

try:
    from auth import login_bridge
except Exception:
    login_bridge = None

from .constants import (
    WINDOW_W, WINDOW_H, LEFT_W, GAP,
    BG_ROOT, BG_PANEL, BG_CARD, BG_INPUT, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT, SUCCESS, WARN, DANGER, INFO, PURPLE,
    FONT_TITLE, FONT_HEAD, FONT_BODY, FONT_SMALL, FONT_TINY, FONT_TS,
    EVENT_COLORS, TOP_KEYS, DANMU_MAX_LEN, PK_STALE_TIMEOUT,
    POLL_BATCH, POLL_INTERVAL_MS, QUEUE_WARN_THRESHOLD,
    MAX_EVENT_LINES, MAX_INTERACT_LINES,
    AVATAR_MAX, AVATAR_CLEAN_INTERVAL, RANK_MIN_INTERVAL,
)
from .helpers import (
    _empty_pk_state, _is_interact_msg, _norm_color, _pick_text_color,
    widget_alive, bind_mousewheel_recursive, safe_config,
)
from .widgets import make_capsule, make_scrolled_canvas
from .user_dialog import UserDetailDialog
from .emote_panel import EmotePanelMixin
from .pk_panel import PKPanelMixin
from .room_manager import RoomManagerMixin
from .live_dialog import LiveDialogMixin


class TkUI(EmotePanelMixin, PKPanelMixin, RoomManagerMixin, LiveDialogMixin):
    # 分区巡检周期（毫秒）
    AREA_SCAN_INTERVAL_MS = 10000
    # 分区映射加载失败后的重试间隔（毫秒，指数退避，封顶 60s）
    AREA_MAP_RETRY_BASE_MS = 8000
    AREA_MAP_RETRY_MAX_MS = 60000

    def __init__(self, root, room_ids, send_cb, account_cb,
                 add_room_cb=None, remove_room_cb=None,
                 refresh_pk_cb=None, login_bridge_=None,
                 get_engine_cb=None, like_report_cb=None,
                 on_account_changed_cb=None, switch_account_cb=None,
                 logout_account_cb=None, send_emoticon_cb=None,
                 list_emoticons_cb=None):
        self.root = root
        self.room_ids = list(room_ids)
        self.current_room = self.room_ids[0] if self.room_ids else 0
        self.send_cb = send_cb
        self.account_cb = account_cb
        self.add_room_cb = add_room_cb
        self.remove_room_cb = remove_room_cb
        self.refresh_pk_cb = refresh_pk_cb
        self.get_engine_cb = get_engine_cb
        self.like_report_cb = like_report_cb
        self.on_account_changed_cb = on_account_changed_cb
        self.switch_account_cb = switch_account_cb
        self.logout_account_cb = logout_account_cb
        self.send_emoticon_cb = send_emoticon_cb
        self.list_emoticons_cb = list_emoticons_cb
        self.login_bridge = login_bridge_ or login_bridge

        self.q = queue.Queue(maxsize=5000)
        self.avatar_done = queue.Queue()
        self.avatar_requests = queue.Queue()
        self.avatar_cache = {}
        self.avatar_pending = set()
        self._avatar_lru = {}
        self._avatar_last_clean = 0.0
        self.max_event_lines = MAX_EVENT_LINES
        self.max_interact_lines = MAX_INTERACT_LINES

        self._queue_dropped_count = 0
        self._last_queue_warn = 0.0
        self._last_poll_at = time.time()

        self._account_face_url = None
        self._account_avatar_photo = None
        self._header_avatar_photo = None
        self._pk_avatar_refs = {}
        self._medal_tags = {}

        self._emote_panel = None
        self._emote_panel_nb = None
        self._emote_panel_search = None
        self._emote_panel_emotes = []
        self._emote_image_refs = {}
        self._emote_cover_refs = {}
        self._emote_cover_urls = {}
        self._emote_total_lbl = None
        self._emote_loaded_tabs = set()
        self._emote_tab_widgets = {}
        self._emote_pending_after = {}
        self._emote_page = 0
        self._emote_filtered = []
        self._emote_page_info_lbl = None
        self._emote_prev_btn = None
        self._emote_next_btn = None

        self.room_cards = {}
        self.capsule_labels = {}
        self.list_inner = None
        self._room_mgr_window = None
        self._pk_bar_last_w = None
        self._pk_bar_last_payload = None
        self._rank_render_key = None
        self._rank_render_ts = 0.0
        self.RANK_MIN_INTERVAL = RANK_MIN_INTERVAL
        self._rebuilding_event = False
        self._rebuilding_interact = False

        self._live_dialog = None
        self._live_canvas = None
        self._live_status_lbl = None
        self._live_play_btn = None
        self._live_quality_var = None
        self._live_platform_var = None
        self._live_room_lbl = None
        self._live_player = None
        self._live_last_url = None
        self._live_line_var = None
        self._live_line_combo = None
        self._live_line_urls = []
        self._render_after_id = None

        self._area_mgr = live_area.LiveAreaManager()
        self._area_loaded = False
        self.area_capsule = None
        self.area_val_label = None
        self._area_fetch_requested = set()
        self._area_map_retry = 0
        self._area_scan_started = False

        self._interact_window = None
        self._interact_text = None
        self._interact_room_lbl = None
        self._interact_room_id = 0
        self._user_detail_windows = []

        self.watched_val_label = None
        self.rank_inner = None
        self.rank_count_label = None
        self._rank_canvas = None
        self._rank_sb = None

        self.rooms_state = {}
        for rid in self.room_ids:
            self.rooms_state[rid] = self._new_room_state(rid)

        self._build()
        self._refresh_all_room_cards()
        self._refresh_main_panel()
        self._start_avatar_worker()

        # ★ 允许最大化/拉伸，并强制最小尺寸防按钮截断
        try:
            self.root.resizable(True, True)
            self.root.geometry(f"{WINDOW_W}x{WINDOW_H}")
            self.root.minsize(1380, 780)
        except Exception:
            pass

        self.root.after(POLL_INTERVAL_MS, self._poll)
        self.root.after(5000, self._pk_timeout_check)
        self._ensure_area_loaded(force=True)
        # 首次触发 + 之后每 10 秒周期巡检，确保分区数据最终能到齐
        self.root.after(300, self._fetch_all_rooms_area)

    @staticmethod
    def _new_room_state(rid):
        return {
            "title": "等待连接...", "anchor_name": "", "anchor_face": "",
            "anchor_uid": 0, "area_id": 0, "area_name": "",
            "status": {
                "连接": "在线", "直播": "未知", "人气": 0, "在线": 0,
                "排名": 0, "粉丝": 0, "弹幕": 0, "礼物": 0,
                "SC": 0, "动画": "无", "watched": 0,
            },
            "event_buffer": [], "interact_buffer": [], "rank_list": [],
            "pk": _empty_pk_state(),
            "pk_manual_open": False, "pk_last_update": 0.0,
        }

    def _root_alive(self):
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _widget_alive(self, w):
        return widget_alive(w)

    def _build(self):
        self._refresh_title()
        self.root.configure(bg=BG_ROOT)
        main = tk.Frame(self.root, bg=BG_ROOT)
        main.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        main.grid_columnconfigure(0, weight=0, minsize=LEFT_W)
        main.grid_columnconfigure(1, weight=1)
        main.grid_columnconfigure(2, weight=0, minsize=300)
        main.grid_rowconfigure(0, weight=1)
        self._build_left(main)
        self._build_middle(main)
        self._build_right(main)

    def _refresh_title(self):
        if len(self.room_ids) == 0:
            t = "Bilibili 直播监控"
        elif len(self.room_ids) == 1:
            t = f"Bilibili 直播监控 · 房间 {self.room_ids[0]}"
        else:
            t = f"Bilibili 直播监控 · {len(self.room_ids)} 个房间"
        try:
            self.root.title(t)
        except Exception:
            pass

    def _build_left(self, parent):
        left = tk.Frame(parent, bg=BG_PANEL, highlightthickness=1,
                        highlightbackground=BORDER)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, GAP))
        left.grid_propagate(False)
        left.grid_rowconfigure(1, weight=1)
        left.grid_columnconfigure(0, weight=1)

        header = tk.Frame(left, bg=BG_PANEL)
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 10))
        tk.Label(header, text="直播间", fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_TITLE, anchor=tk.W).pack(side=tk.LEFT)
        self.room_count_label = tk.Label(
            header, text=f"{len(self.room_ids)}",
            fg=FG_DIM, bg=BG_PANEL, font=FONT_SMALL)
        self.room_count_label.pack(side=tk.RIGHT)

        list_wrap = tk.Frame(left, bg=BG_PANEL)
        list_wrap.grid(row=1, column=0, sticky="nsew")
        list_wrap.grid_rowconfigure(0, weight=1)
        list_wrap.grid_columnconfigure(0, weight=1)

        canvas = tk.Canvas(list_wrap, bg=BG_PANEL,
                           highlightthickness=0, bd=0)
        sb = tk.Scrollbar(list_wrap, orient=tk.VERTICAL,
                          command=canvas.yview, bg=BG_PANEL,
                          troughcolor=BG_PANEL, activebackground=BG_HOVER,
                          bd=0, highlightthickness=0, width=8, relief=tk.FLAT)
        self.list_inner = tk.Frame(canvas, bg=BG_PANEL)
        self.list_inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.list_inner,
                             anchor=tk.NW, width=LEFT_W - 20)
        canvas.configure(yscrollcommand=sb.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        for rid in self.room_ids:
            self._build_room_card(self.list_inner, rid)

        try:
            bind_mousewheel_recursive(canvas, self.list_inner)
        except Exception:
            pass

        bottom = tk.Frame(left, bg=BG_PANEL)
        bottom.grid(row=2, column=0, sticky="ew", padx=12, pady=12)
        tk.Frame(bottom, bg=BORDER, height=1).pack(fill=tk.X, pady=(0, 12))
        tk.Button(bottom, text="房间管理", command=self._open_room_manager,
                  bg=BG_CARD, fg=ACCENT, activebackground=BG_HOVER,
                  activeforeground=ACCENT, font=FONT_BODY,
                  relief=tk.FLAT, bd=0, padx=12, pady=8,
                  anchor=tk.W, cursor="hand2").pack(fill=tk.X)

    def _build_room_card(self, parent, rid):
        state = self.rooms_state[rid]
        is_cur = (rid == self.current_room)
        card_bg = BG_CARD if is_cur else BG_PANEL
        bar_bg = ACCENT if is_cur else BG_PANEL

        card = tk.Frame(parent, bg=card_bg, cursor="hand2")
        card.pack(fill=tk.X, padx=6, pady=2)

        bar = tk.Frame(card, bg=bar_bg, width=3)
        bar.pack(side=tk.LEFT, fill=tk.Y)
        bar.pack_propagate(False)

        inner = tk.Frame(card, bg=card_bg)
        inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True,
                   padx=10, pady=8)

        row1 = tk.Frame(inner, bg=card_bg)
        row1.pack(fill=tk.X)

        avatar_wrap = tk.Frame(row1, bg=card_bg, width=36, height=36,
                               cursor="hand2")
        avatar_wrap.pack(side=tk.LEFT)
        avatar_wrap.pack_propagate(False)
        avatar = tk.Label(avatar_wrap, bg=card_bg, text="", bd=0,
                          relief=tk.FLAT, anchor=tk.CENTER, cursor="hand2")
        avatar.pack(fill=tk.BOTH, expand=True)
        avatar.bind("<Button-1>",
                    lambda e, r=rid: self._show_anchor_detail(r))
        avatar_wrap.bind("<Button-1>",
                          lambda e, r=rid: self._show_anchor_detail(r))

        text_col = tk.Frame(row1, bg=card_bg)
        text_col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))

        name = tk.Label(text_col, text=state["anchor_name"] or f"房间 {rid}",
                        fg=FG_MAIN, bg=card_bg, font=FONT_HEAD,
                        anchor=tk.W, justify=tk.LEFT, wraplength=140)
        name.pack(fill=tk.X)

        sub = tk.Label(text_col, text=f"房间号 {rid}", fg=FG_DIM,
                       bg=card_bg, font=FONT_TINY, anchor=tk.W)
        sub.pack(fill=tk.X, pady=(2, 0))

        dot = tk.Canvas(row1, width=10, height=10, bg=card_bg,
                        highlightthickness=0, bd=0)
        dot.pack(side=tk.RIGHT, anchor=tk.N, padx=(4, 0), pady=4)
        dot.create_oval(2, 2, 8, 8, fill=FG_DIM, outline="", tags="dot")

        row2 = tk.Frame(inner, bg=card_bg)
        row2.pack(fill=tk.X, pady=(6, 0))
        stat = tk.Label(row2, text="", fg=FG_SUB, bg=card_bg,
                        font=FONT_TINY, anchor=tk.W)
        stat.pack(side=tk.LEFT)

        row_area = tk.Frame(inner, bg=card_bg)
        row_area.pack(fill=tk.X, pady=(2, 0))
        area_lbl = tk.Label(row_area, text="", fg=ACCENT, bg=card_bg,
                             font=FONT_TINY, anchor=tk.W,
                             justify=tk.LEFT, wraplength=210)
        area_lbl.pack(fill=tk.X, anchor=tk.W)

        pk_row = tk.Frame(inner, bg=card_bg)
        pk_label = tk.Label(pk_row, text="", fg=DANGER, bg=card_bg,
                            font=FONT_TINY, anchor=tk.W,
                            justify=tk.LEFT, wraplength=210)
        pk_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.room_cards[rid] = {
            "card": card, "bar": bar, "inner": inner, "row1": row1,
            "avatar": avatar, "avatar_wrap": avatar_wrap, "name": name,
            "sub": sub, "dot": dot, "row2": row2, "stat": stat,
            "row_area": row_area, "area": area_lbl,
            "pk_row": pk_row, "pk_label": pk_label,
        }
        for w in (card, bar, inner, row1, name, sub, dot, row2, stat,
                  row_area, area_lbl):
            w.bind("<Button-1>", lambda e, r=rid: self._switch_room(r))
        self._update_room_card_status(rid)

    def _validate_entry(self, new_text):
        try:
            return len(new_text) <= DANMU_MAX_LEN
        except Exception:
            return True

    # ============================================================
    #  ★ 中间区域（grid 布局，按钮永不截断）
    # ============================================================
    def _build_middle(self, parent):
        mid = tk.Frame(parent, bg=BG_ROOT)
        mid.grid(row=0, column=1, sticky="nsew")
        mid.grid_rowconfigure(2, weight=1)
        mid.grid_columnconfigure(0, weight=1)

        header = tk.Frame(mid, bg=BG_PANEL, highlightthickness=1,
                          highlightbackground=BORDER)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        # ---- 标题栏：3 列 grid（头像 | 标题 | 按钮组）----
        title_row = tk.Frame(header, bg=BG_PANEL)
        title_row.pack(fill=tk.X, padx=18, pady=(14, 10))
        title_row.grid_columnconfigure(0, weight=0, minsize=56)
        title_row.grid_columnconfigure(1, weight=1, minsize=100)
        title_row.grid_columnconfigure(2, weight=0)

        # 列 0：头像
        header_aw = tk.Frame(title_row, bg=BG_PANEL, width=56, height=56,
                             cursor="hand2")
        header_aw.grid(row=0, column=0, sticky="nw")
        header_aw.grid_propagate(False)
        self.header_avatar_label = tk.Label(
            header_aw, bg=BG_PANEL, text="", bd=0, relief=tk.FLAT,
            anchor=tk.CENTER, cursor="hand2")
        self.header_avatar_label.pack(fill=tk.BOTH, expand=True)
        self.header_avatar_label.bind(
            "<Button-1>", lambda e: self._show_current_anchor_detail())
        header_aw.bind(
            "<Button-1>", lambda e: self._show_current_anchor_detail())

        # 列 1：标题（可压缩）
        title_col = tk.Frame(title_row, bg=BG_PANEL)
        title_col.grid(row=0, column=1, sticky="ew", padx=(12, 0))

        self.title_label = tk.Label(title_col, text="等待连接...",
            fg=FG_MAIN, bg=BG_PANEL, font=FONT_TITLE,
            anchor=tk.W, justify=tk.LEFT)
        self.title_label.pack(fill=tk.X, anchor=tk.W)

        self.anchor_subtitle = tk.Label(title_col, text="", fg=FG_SUB,
            bg=BG_PANEL, font=FONT_SMALL, anchor=tk.W, cursor="hand2")
        self.anchor_subtitle.pack(fill=tk.X, pady=(2, 0))
        self.anchor_subtitle.bind(
            "<Button-1>", lambda e: self._show_current_anchor_detail())

        # 列 2：按钮组（不压缩，从右到左）
        btn_frame = tk.Frame(title_row, bg=BG_PANEL)
        btn_frame.grid(row=0, column=2, sticky="ne", padx=(8, 0))

        self.account_btn = tk.Button(
            btn_frame, text="未登录", command=self._on_account_click,
            bg=BG_CARD, fg=FG_SUB, activebackground=BG_HOVER,
            activeforeground=FG_MAIN, font=FONT_SMALL, relief=tk.FLAT,
            bd=0, padx=10, pady=4, cursor="hand2", compound=tk.LEFT)
        self.account_btn.pack(side=tk.RIGHT, padx=(6, 0))

        for text, cmd, fg in (
            ("PK", self._toggle_pk_panel, DANGER),
            ("直播画面", self._toggle_live_dialog, ACCENT),
            ("互动消息", self._toggle_interact_window, INFO),
            ("录制配置", self._open_recorder_config, PURPLE),
            ("点赞 x1000", self._on_like_report_current, WARN),
        ):
            tk.Button(btn_frame, text=text, command=cmd,
                bg=BG_CARD, fg=fg, activebackground=BG_HOVER,
                activeforeground=fg, font=FONT_HEAD, relief=tk.FLAT,
                bd=0, padx=14, pady=4, cursor="hand2").pack(
                side=tk.RIGHT, padx=(6, 0))

        caps_row = tk.Frame(header, bg=BG_PANEL)
        caps_row.pack(fill=tk.X, padx=18, pady=(0, 14))
        for k in TOP_KEYS:
            self.capsule_labels[k] = make_capsule(caps_row, k)

        self.area_capsule = tk.Frame(caps_row, bg=BG_CARD)
        self.area_capsule.pack(side=tk.RIGHT)
        tk.Label(self.area_capsule, text="分区", fg=FG_DIM, bg=BG_CARD,
                 font=FONT_TINY, padx=8, pady=3).pack(side=tk.LEFT)
        self.area_val_label = tk.Label(
            self.area_capsule, text="加载中…", fg=ACCENT, bg=BG_CARD,
            font=FONT_SMALL, padx=8, pady=3, width=18, anchor=tk.W)
        self.area_val_label.pack(side=tk.LEFT)

        self.pk_panel = tk.Frame(mid, bg=BG_PANEL, highlightthickness=1,
                                  highlightbackground=DANGER)
        self.pk_panel.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self._build_pk_panel()
        self.pk_panel.grid_remove()

        event_wrap = tk.Frame(mid, bg=BG_PANEL, highlightthickness=1,
                              highlightbackground=BORDER)
        event_wrap.grid(row=2, column=0, sticky="nsew")
        event_wrap.grid_rowconfigure(0, weight=1)
        event_wrap.grid_columnconfigure(0, weight=1)

        self.event_text = tk.Text(
            event_wrap, bg=BG_PANEL, fg=FG_MAIN, font=FONT_BODY,
            wrap=tk.WORD, state=tk.DISABLED, relief=tk.FLAT, bd=0,
            insertbackground=FG_MAIN, padx=16, pady=12,
            selectbackground=BG_HOVER, selectforeground=FG_MAIN)
        self.event_text.grid(row=0, column=0, sticky="nsew")

        ev_sb = tk.Scrollbar(event_wrap, orient=tk.VERTICAL,
            command=self.event_text.yview, bg=BG_PANEL,
            troughcolor=BG_PANEL, activebackground=BG_HOVER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        ev_sb.grid(row=0, column=1, sticky="ns")
        self.event_text.configure(yscrollcommand=ev_sb.set)

        for tag, color in EVENT_COLORS.items():
            self.event_text.tag_config(tag, foreground=color)
        self.event_text.tag_config("ts", foreground=FG_DIM, font=FONT_TS)

        input_wrap = tk.Frame(mid, bg=BG_PANEL, highlightthickness=1,
                              highlightbackground=BORDER)
        input_wrap.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        inner = tk.Frame(input_wrap, bg=BG_PANEL)
        inner.pack(fill=tk.X, padx=16, pady=12)

        tk.Label(inner, text="发送弹幕", fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL).pack(side=tk.LEFT, padx=(0, 12))

        self.emote_btn = tk.Button(
            inner, text="表情", command=self._toggle_emote_panel,
            bg=BG_CARD, fg=ACCENT, activebackground=BG_HOVER,
            activeforeground=ACCENT, font=FONT_SMALL, relief=tk.FLAT,
            bd=0, padx=12, pady=6, cursor="hand2")
        self.emote_btn.pack(side=tk.LEFT, padx=(0, 8))

        entry_wrap = tk.Frame(inner, bg=BG_INPUT, highlightthickness=1,
                              highlightbackground=BORDER)
        entry_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True)

        vcmd = (self.root.register(self._validate_entry), "%P")
        self.entry = tk.Entry(entry_wrap, bg=BG_INPUT, fg=FG_MAIN,
            insertbackground=FG_MAIN, font=FONT_BODY, relief=tk.FLAT,
            bd=0, validate="key", validatecommand=vcmd)
        self.entry.pack(fill=tk.X, padx=12, pady=8)
        self.entry.bind("<Return>", lambda e: self._on_send())

        tk.Button(inner, text="发送", command=self._on_send, bg=ACCENT,
                  fg="#0d1117", activebackground="#26b8a4",
                  activeforeground="#0d1117", font=FONT_HEAD,
                  relief=tk.FLAT, bd=0, padx=24, pady=6,
                  cursor="hand2").pack(side=tk.RIGHT, padx=(12, 0))

    def _build_right(self, parent):
        right = tk.Frame(parent, bg=BG_PANEL, highlightthickness=1,
                         highlightbackground=BORDER)
        right.grid(row=0, column=2, sticky="nsew", padx=(GAP, 0))
        right.grid_propagate(False)
        right.grid_rowconfigure(3, weight=1)
        right.grid_columnconfigure(0, weight=1)

        header = tk.Frame(right, bg=BG_PANEL)
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 6))
        tk.Label(header, text="直播间数据", fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_TITLE, anchor=tk.W).pack(anchor=tk.W)

        watched_card = tk.Frame(right, bg=BG_CARD)
        watched_card.grid(row=1, column=0, sticky="ew", padx=10,
                          pady=(0, 8))
        tk.Label(watched_card, text="看过人数", fg=FG_SUB, bg=BG_CARD,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=14, pady=(10, 0))
        self.watched_val_label = tk.Label(
            watched_card, text="0", fg=ACCENT, bg=BG_CARD,
            font=("Microsoft YaHei UI", 26, "bold"), anchor=tk.W)
        self.watched_val_label.pack(fill=tk.X, padx=14, pady=(0, 10))

        rank_header = tk.Frame(right, bg=BG_PANEL)
        rank_header.grid(row=2, column=0, sticky="ew", padx=16,
                         pady=(6, 4))
        tk.Label(rank_header, text="高能榜", fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_HEAD, anchor=tk.W).pack(side=tk.LEFT)
        self.rank_count_label = tk.Label(
            rank_header, text="", fg=FG_DIM, bg=BG_PANEL, font=FONT_SMALL)
        self.rank_count_label.pack(side=tk.RIGHT)

        rank_wrap = tk.Frame(right, bg=BG_PANEL)
        rank_wrap.grid(row=3, column=0, sticky="nsew", padx=8,
                       pady=(0, 10))
        rank_wrap.grid_rowconfigure(0, weight=1)
        rank_wrap.grid_columnconfigure(0, weight=1)

        canvas = tk.Canvas(rank_wrap, bg=BG_PANEL,
                           highlightthickness=0, bd=0)
        sb = tk.Scrollbar(rank_wrap, orient=tk.VERTICAL,
                          command=canvas.yview, bg=BG_PANEL,
                          troughcolor=BG_PANEL, activebackground=BG_HOVER,
                          bd=0, highlightthickness=0, width=8, relief=tk.FLAT)
        inner = tk.Frame(canvas, bg=BG_PANEL)
        inner.bind("<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor=tk.NW, width=270)
        canvas.configure(yscrollcommand=sb.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        self._rank_canvas = canvas
        self._rank_sb = sb
        self.rank_inner = inner
        try:
            bind_mousewheel_recursive(canvas, inner)
        except Exception:
            pass

    def _safe_put(self, item):
        try:
            self.q.put_nowait(item)
            return True
        except queue.Full:
            pass
        except Exception:
            return False
        try:
            self.q.get_nowait()
            self._queue_dropped_count += 1
        except Exception:
            pass
        try:
            self.q.put_nowait(item)
            return True
        except Exception:
            self._queue_dropped_count += 1
            return False

    def _poll(self):
        if not self._root_alive():
            return
        now = time.time()
        self._last_poll_at = now
        try:
            self._poll_events()
        except Exception as e:
            log_err(f"_poll 异常: {e}")
        finally:
            try:
                if self._root_alive():
                    self.root.after(POLL_INTERVAL_MS, self._poll)
            except Exception:
                pass

    def _poll_events(self):
        events_batch = []
        other_batch = []
        qsize = self.q.qsize()

        if qsize > QUEUE_WARN_THRESHOLD:
            now = time.time()
            if now - self._last_queue_warn > 30:
                self._last_queue_warn = now
                log(
                    f"UI 事件队列积压: {qsize} 条 "
                    f"(已丢弃 {self._queue_dropped_count} 条)",
                    "WARN", show=False)

        try:
            for _ in range(POLL_BATCH):
                item = self.q.get_nowait()
                if not item:
                    continue
                if item[0] == "event":
                    events_batch.append(item)
                else:
                    other_batch.append(item)
        except queue.Empty:
            pass
        except Exception as e:
            log_err(f"从队列取事件异常: {e}")

        if events_batch:
            self._flush_events(events_batch)

        for item in other_batch:
            try:
                self._handle(*item)
            except Exception as e:
                log_err(f"处理事件异常: {e}")

        self._flush_avatars()

        try:
            now = time.time()
            if now - self._avatar_last_clean > AVATAR_CLEAN_INTERVAL:
                self._avatar_last_clean = now
                self._clean_avatar_cache()
        except Exception:
            pass

    def _flush_events(self, events_batch):
        if not widget_alive(self.event_text):
            return
        try:
            self.event_text.configure(state=tk.NORMAL)
        except Exception:
            return

        try:
            for item in events_batch:
                try:
                    self._apply_one_event(item)
                except Exception as e:
                    log_err(f"渲染单条弹幕异常: {e}")
        except Exception as e:
            log_err(f"批量事件处理异常: {e}")
        finally:
            try:
                self._trim_event_text()
                try:
                    self.event_text.see(tk.END)
                except Exception:
                    pass
            except Exception:
                pass
            try:
                self.event_text.configure(state=tk.DISABLED)
            except Exception:
                pass

    def _apply_one_event(self, item):
        try:
            _, rid, msg, style, color_info = item
        except Exception:
            return
        state = self.rooms_state.get(rid)
        if not state:
            return
        ts = time.strftime("%H:%M:%S")
        if _is_interact_msg(msg):
            state["interact_buffer"].append((ts, msg, style, color_info))
            if len(state["interact_buffer"]) > self.max_interact_lines:
                state["interact_buffer"] = state[
                    "interact_buffer"][-self.max_interact_lines:]
            if rid == self.current_room and \
                    self._interact_window and \
                    self._interact_window.winfo_exists():
                self._append_interact(ts, msg, style, color_info)
        else:
            state["event_buffer"].append((ts, msg, style, color_info))
            if len(state["event_buffer"]) > self.max_event_lines:
                state["event_buffer"] = state[
                    "event_buffer"][-self.max_event_lines:]
            if rid == self.current_room and not self._rebuilding_event:
                try:
                    self.event_text.insert(tk.END, f"[{ts}] ", "ts")
                    self._insert_msg_with_color(msg, style, color_info)
                except Exception:
                    pass

    def _flush_avatars(self):
        try:
            while True:
                url, img = self.avatar_done.get_nowait()
                try:
                    self.avatar_cache[url] = {"_src": img}
                    self._avatar_lru[url] = time.time()
                    self.avatar_pending.discard(url)
                    self._apply_avatar_now(url)
                except Exception:
                    self.avatar_pending.discard(url)
        except queue.Empty:
            pass
        except Exception:
            pass

    def _handle(self, kind, *args):
        if kind == "event":
            rid = args[0]
            msg = args[1]
            style = args[2]
            color_info = args[3] if len(args) > 3 else None
            self._apply_one_event(("event", rid, msg, style, color_info))

        elif kind == "status":
            rid, key, value = args
            state = self.rooms_state.get(rid)
            if not state:
                return
            if key == "rp_win_me":
                self._on_rp_win_me(rid, value)
                return
            if key == "rp_winners":
                self._on_rp_winners(rid, value)
                return
            if key == "area_id":
                state["area_id"] = value
                self._update_room_card_area(rid)
                if rid == self.current_room:
                    self._refresh_area_capsule()
                return
            if key == "area_name":
                state["area_name"] = value
                self._update_room_card_area(rid)
                if rid == self.current_room:
                    self._refresh_area_capsule()
                return
            if key == "watched":
                state["status"]["watched"] = value
                if rid == self.current_room:
                    self._update_watched_label()
                return
            state["status"][key] = value
            self._update_room_card_status(rid)
            if rid == self.current_room:
                self._update_capsule(key, value)
            self._refresh_room_mgr_if_open()

        elif kind == "title":
            rid, title = args
            state = self.rooms_state.get(rid)
            if not state:
                return
            state["title"] = title
            if rid == self.current_room and widget_alive(self.title_label):
                try:
                    self.title_label.config(text=title)
                except Exception:
                    pass

        elif kind == "rank":
            rid, rank_list = args
            state = self.rooms_state.get(rid)
            if not state:
                return
            state["rank_list"] = list(rank_list)
            for item in rank_list:
                if item.get("face"):
                    self._request_avatar(item["face"])
            if rid == self.current_room:
                self._refresh_rank_display()

        elif kind == "anchor":
            rid = args[0]
            uname = args[1]
            face = args[2]
            uid = args[3] if len(args) > 3 else 0
            state = self.rooms_state.get(rid)
            if not state:
                return
            state["anchor_name"] = uname
            state["anchor_face"] = face or ""
            if uid:
                state["anchor_uid"] = int(uid or 0)
            self._update_room_card_status(rid)
            self._refresh_room_mgr_if_open()
            if rid == self.current_room:
                self._refresh_header_info()

        elif kind == "area":
            rid, area_id, area_name = args
            state = self.rooms_state.get(rid)
            if not state:
                return
            state["area_id"] = area_id or 0
            state["area_name"] = area_name or ""
            self._update_room_card_area(rid)
            if rid == self.current_room:
                self._refresh_area_capsule()
            self._refresh_room_mgr_if_open()

        elif kind == "account":
            self._update_account_button(args[0])

        elif kind == "pk":
            rid, pk_data = args
            state = self.rooms_state.get(rid)
            if not state:
                return
            old_pk = state.get("pk") or _empty_pk_state()
            new_data = dict(pk_data) if pk_data else {}

            if new_data.get("active") is True:
                old_active = bool(old_pk.get("active"))
                old_pk_id = int(old_pk.get("pk_id", 0) or 0)
                new_pk_id = int(new_data.get("pk_id", 0) or 0)
                old_sid = str(old_pk.get("session_id", "") or "")
                new_sid = str(new_data.get("session_id", "") or "")

                new_session = (
                    not old_active
                    or (new_pk_id and old_pk_id and new_pk_id != old_pk_id)
                    or (new_sid and old_sid and new_sid != old_sid)
                )

                if new_session:
                    merged = _empty_pk_state()
                    merged.update(new_data)
                    merged["active"] = True
                    state["pk"] = merged
                else:
                    merged = dict(old_pk)
                    for k in ("pk_id", "session_id", "active",
                              "my_votes", "oppo_votes"):
                        if k in new_data:
                            merged[k] = new_data[k]
                    for k, v in new_data.items():
                        if k in ("pk_id", "session_id", "active",
                                 "my_votes", "oppo_votes"):
                            continue
                        if v not in (None, "", 0, [], {}):
                            merged[k] = v
                    merged["active"] = True
                    state["pk"] = merged
                state["pk_last_update"] = time.time()
            else:
                clean = _empty_pk_state()
                clean["active"] = False
                state["pk"] = clean
                state["pk_last_update"] = time.time()

            self._update_room_card_pk(rid)
            if rid == self.current_room:
                self._refresh_pk_panel()

        elif kind == "register_room":
            self._register_room_impl(args[0])

        elif kind == "unregister_room":
            self._unregister_room_impl(args[0])

        elif kind == "emote_image":
            label = args[0]
            img = args[1]
            url = args[2] if len(args) > 2 else ""
            if not widget_alive(label):
                return
            panel = self._emote_panel
            if panel is None or not panel.winfo_exists():
                return
            try:
                photo = ImageTk.PhotoImage(img, master=panel)
                label.config(image=photo, text="")
                label.image = photo
                if url:
                    self._emote_image_refs[url] = img
            except Exception:
                pass

        elif kind == "emote_cover":
            tab_key = args[0]
            img = args[1]
            url = args[2] if len(args) > 2 else ""
            nb = self._emote_panel_nb
            if nb is None or not widget_alive(nb):
                return
            try:
                photo = ImageTk.PhotoImage(img, master=self.root)
                self._emote_cover_refs[url] = photo
                for tab_id in nb.tabs():
                    try:
                        w = nb.nametowidget(tab_id)
                    except Exception:
                        continue
                    if id(w) == tab_key:
                        try:
                            nb.tab(tab_id, image=photo, compound="left")
                        except Exception:
                            pass
                        break
            except Exception:
                pass

    def _refresh_room_mgr_if_open(self):
        if self._room_mgr_window and self._room_mgr_window.winfo_exists():
            self._refresh_room_mgr()

    def _ensure_medal_tag(self, bg_hex, fg_hex):
        key = f"{bg_hex}|{fg_hex}"
        tag = self._medal_tags.get(key)
        if tag:
            return tag
        safe = key.replace("#", "").replace("|", "_")
        tag = f"medal_{safe}"
        try:
            self.event_text.tag_config(tag, foreground=fg_hex,
                                        background=bg_hex)
        except Exception:
            pass
        self._medal_tags[key] = tag
        return tag

    def _trim_event_text(self):
        try:
            n = int(self.event_text.index('end-1c').split('.')[0])
            if n > self.max_event_lines:
                self.event_text.delete(
                    "1.0", f"{n - self.max_event_lines + 1}.0")
        except Exception:
            pass

    def _insert_msg_with_color(self, msg, style, color_info):
        if style == "medal" and color_info:
            name = color_info.get("uname", "")
            bg = _norm_color(color_info.get("color_main", ""), BG_CARD)
            fg = _norm_color(color_info.get("color_text", ""),
                              _pick_text_color(bg))
            if name and name in msg:
                pre, _, post = msg.partition(name)
                if pre:
                    self.event_text.insert(tk.END, pre, "white")
                tag = self._ensure_medal_tag(bg, fg)
                self.event_text.insert(tk.END, " ", tag)
                self.event_text.insert(tk.END, name, tag)
                self.event_text.insert(tk.END, " ", tag)
                if post:
                    self.event_text.insert(tk.END, post, "white")
                self.event_text.insert(tk.END, "\n")
                return
        self.event_text.insert(tk.END, msg + "\n", style or "white")

    def _append_event_visible(self, ts, msg, style, color_info=None):
        if not widget_alive(self.event_text):
            return
        if self._rebuilding_event:
            return
        try:
            self.event_text.configure(state=tk.NORMAL)
            self.event_text.insert(tk.END, f"[{ts}] ", "ts")
            self._insert_msg_with_color(msg, style, color_info)
            self._trim_event_text()
            self.event_text.see(tk.END)
            self.event_text.configure(state=tk.DISABLED)
        except Exception:
            try:
                self.event_text.configure(state=tk.DISABLED)
            except Exception:
                pass

    def _rebuild_event_text(self, buffer):
        if not widget_alive(self.event_text):
            return
        self._rebuilding_event = True
        try:
            self.event_text.configure(state=tk.NORMAL)
            self.event_text.delete("1.0", tk.END)
            for item in buffer:
                ts = item[0]
                msg = item[1]
                style = item[2]
                ci = item[3] if len(item) > 3 else None
                self.event_text.insert(tk.END, f"[{ts}] ", "ts")
                self._insert_msg_with_color(msg, style, ci)
            self.event_text.see(tk.END)
        except Exception:
            pass
        finally:
            try:
                self.event_text.configure(state=tk.DISABLED)
            except Exception:
                pass
            self._rebuilding_event = False

    def _toggle_interact_window(self):
        if self._interact_window and self._interact_window.winfo_exists():
            self._interact_window.lift()
            self._interact_window.focus_set()
            return
        self._open_interact_window()

    def _open_interact_window(self):
        win = tk.Toplevel(self.root)
        win.title(f"互动消息 · 房间 {self.current_room}")
        win.configure(bg=BG_ROOT)
        win.geometry("620x620")
        win.minsize(400, 360)
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self._on_interact_window_close)

        header = tk.Frame(win, bg=BG_PANEL)
        header.pack(fill=tk.X, padx=8, pady=(8, 4))
        self._interact_room_lbl = tk.Label(
            header, text=f"房间 {self.current_room}",
            fg=FG_MAIN, bg=BG_PANEL, font=FONT_HEAD)
        self._interact_room_lbl.pack(side=tk.LEFT, padx=(4, 12))
        tk.Button(header, text="清空", command=self._clear_interact,
                  bg=BG_CARD, fg=FG_SUB, activebackground=BG_HOVER,
                  activeforeground=FG_MAIN, font=FONT_TINY,
                  relief=tk.FLAT, bd=0, padx=10, pady=2,
                  cursor="hand2").pack(side=tk.RIGHT)

        text_wrap = tk.Frame(win, bg=BG_PANEL, highlightthickness=1,
                              highlightbackground=BORDER)
        text_wrap.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        text_wrap.grid_rowconfigure(0, weight=1)
        text_wrap.grid_columnconfigure(0, weight=1)
        self._interact_text = tk.Text(
            text_wrap, bg=BG_PANEL, fg=FG_SUB, font=FONT_SMALL,
            wrap=tk.WORD, state=tk.DISABLED, relief=tk.FLAT, bd=0,
            insertbackground=FG_MAIN, padx=12, pady=8,
            selectbackground=BG_HOVER, selectforeground=FG_MAIN)
        self._interact_text.grid(row=0, column=0, sticky="nsew")
        sb = tk.Scrollbar(text_wrap, orient=tk.VERTICAL,
            command=self._interact_text.yview, bg=BG_PANEL,
            troughcolor=BG_PANEL, activebackground=BG_HOVER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        sb.grid(row=0, column=1, sticky="ns")
        self._interact_text.configure(yscrollcommand=sb.set)
        for tag, color in EVENT_COLORS.items():
            self._interact_text.tag_config(tag, foreground=color)
        self._interact_text.tag_config("ts", foreground=FG_DIM,
                                        font=FONT_TS)

        self._interact_window = win
        self._interact_room_id = self.current_room
        state = self.rooms_state.get(self.current_room)
        if state:
            self._rebuild_interact(state.get("interact_buffer", []))

    def _on_interact_window_close(self):
        if self._interact_window and self._interact_window.winfo_exists():
            try:
                self._interact_window.destroy()
            except Exception:
                pass
        self._interact_window = None
        self._interact_text = None
        self._interact_room_lbl = None
        self._interact_room_id = 0

    def _clear_interact(self):
        state = self.rooms_state.get(self.current_room)
        if state:
            state["interact_buffer"] = []
        if widget_alive(self._interact_text):
            try:
                self._interact_text.configure(state=tk.NORMAL)
                self._interact_text.delete("1.0", tk.END)
                self._interact_text.configure(state=tk.DISABLED)
            except Exception:
                pass

    def _append_interact(self, ts, msg, style, color_info=None):
        if not widget_alive(self._interact_text):
            return
        if self._interact_room_id and \
                self._interact_room_id != self.current_room:
            return
        if self._rebuilding_interact:
            return
        try:
            self._interact_text.configure(state=tk.NORMAL)
            self._interact_text.insert(tk.END, f"[{ts}] ", "ts")
            self._interact_text.insert(tk.END, msg + "\n", style or "dim")
            n = int(self._interact_text.index('end-1c').split('.')[0])
            if n > self.max_interact_lines:
                self._interact_text.delete(
                    "1.0", f"{n - self.max_interact_lines + 1}.0")
            self._interact_text.see(tk.END)
        except Exception:
            pass
        finally:
            try:
                self._interact_text.configure(state=tk.DISABLED)
            except Exception:
                pass

    def _rebuild_interact(self, buffer):
        if not widget_alive(self._interact_text):
            return
        self._rebuilding_interact = True
        try:
            self._interact_text.configure(state=tk.NORMAL)
            self._interact_text.delete("1.0", tk.END)
            for item in buffer[-self.max_interact_lines:]:
                ts = item[0]
                msg = item[1]
                style = item[2] if len(item) > 2 else "dim"
                self._interact_text.insert(tk.END, f"[{ts}] ", "ts")
                self._interact_text.insert(tk.END, msg + "\n",
                                            style or "dim")
            self._interact_text.see(tk.END)
        except Exception:
            pass
        finally:
            try:
                self._interact_text.configure(state=tk.DISABLED)
            except Exception:
                pass
            self._rebuilding_interact = False

    def _on_rp_win_me(self, rid, value):
        try:
            aw = value.get("award_name", "礼物")
            pr = int(value.get("award_price", 0) or 0)
            tn = int(value.get("total_num", 0) or 0)
            lot_id = value.get("lot_id", 0)
            ps = f"（{pr / 100:.2f}元）" if pr > 0 else ""
            ts = time.strftime("%H:%M:%S")
            msg = (f"[中奖] 恭喜中奖！红包 {lot_id} · "
                   f"{aw}{ps} · 共 {tn} 人")
            state = self.rooms_state.get(rid)
            if state:
                state["event_buffer"].append((ts, msg, "magenta", None))
                if len(state["event_buffer"]) > self.max_event_lines:
                    state["event_buffer"] = state[
                        "event_buffer"][-self.max_event_lines:]
            if rid == self.current_room:
                self._append_event_visible(ts, msg, "magenta", None)
            try:
                from tkinter import messagebox
                messagebox.showinfo(
                    "恭喜中奖",
                    f"红包 ID：{lot_id}\n"
                    f"奖品：{aw}\n"
                    f"价值：{pr / 100:.2f} 元\n"
                    f"共 {tn} 人获奖",
                    parent=self.root)
            except Exception:
                pass
        except Exception as e:
            log_err(f"处理红包中奖失败: {e}")

    def _on_rp_winners(self, rid, value):
        try:
            winners = value.get("winners", []) or []
            if not winners:
                return
            lot_id = value.get("lot_id", 0)
            tn = int(value.get("total_num", 0) or 0)
            parts = []
            for w in winners[:8]:
                n = w.get("uname", "?")
                a = w.get("award_name", "")
                p = int(w.get("award_price", 0) or 0)
                if a and p > 0:
                    parts.append(f"{n}[{a}{p / 100:.1f}元]")
                elif a:
                    parts.append(f"{n}[{a}]")
                else:
                    parts.append(n)
            s = ", ".join(parts)
            if len(winners) > 8:
                s += f" 等 {len(winners)} 人"
            ts = time.strftime("%H:%M:%S")
            msg = f"[红包开奖] 红包 {lot_id} · 共 {tn} 人 · {s}"
            state = self.rooms_state.get(rid)
            if state:
                state["event_buffer"].append((ts, msg, "yellow", None))
                if len(state["event_buffer"]) > self.max_event_lines:
                    state["event_buffer"] = state[
                        "event_buffer"][-self.max_event_lines:]
            if rid == self.current_room:
                self._append_event_visible(ts, msg, "yellow", None)
        except Exception as e:
            log_err(f"处理红包开奖失败: {e}")

    def _on_like_report_current(self):
        rid = self.current_room
        if not rid:
            return
        if not self.like_report_cb:
            try:
                from tkinter import messagebox
                messagebox.showwarning("提示", "点赞回调未配置",
                                       parent=self.root)
            except Exception:
                pass
            return
        try:
            ok, msg = self.like_report_cb(rid, 1000)
        except Exception as e:
            log_err(f"点赞上报回调异常: {e}")
            return
        if not ok and msg:
            try:
                from tkinter import messagebox
                messagebox.showwarning("点赞失败", msg, parent=self.root)
            except Exception:
                pass

    def _open_recorder_config(self):
        try:
            from recorder_dialog import RecorderConfigDialog
        except Exception as e:
            log_err(f"加载 recorder_dialog 失败: {e}")
            try:
                from tkinter import messagebox
                messagebox.showerror(
                    "错误",
                    f"无法加载录制配置模块：{e}\n\n"
                    f"请确认项目根目录存在 recorder_dialog.py",
                    parent=self.root)
            except Exception:
                pass
            return

        def _anchor_getter(rid):
            try:
                st = self.rooms_state.get(int(rid)) or {}
                return st.get("anchor_name", "") or ""
            except Exception:
                return ""

        try:
            RecorderConfigDialog(
                self.root,
                room_ids=list(self.room_ids),
                anchor_getter=_anchor_getter)
        except Exception as e:
            log_err(f"打开录制配置对话框失败: {e}")

    def _on_account_click(self):
        try:
            self.account_cb()
        except Exception as e:
            log_err(f"账号菜单异常: {e}")

    def _open_login_dialog(self):
        try:
            from dialogs import LoginDialog
        except Exception as e:
            log_err(f"无法加载 dialogs 模块: {e}")
            return
        self._open_dialog_safely(
            lambda: LoginDialog(self.root, self._on_account_changed),
            "LoginDialog")

    def _open_dialog_safely(self, opener, name="子窗口"):
        if not self._root_alive():
            return None
        try:
            return opener()
        except tk.TclError as e:
            log_err(f"{name} TclError: {e}")
        except Exception as e:
            log_err(f"{name} 异常: {e}")
        return None

    def _on_account_changed(self):
        cb = self.on_account_changed_cb
        if not cb:
            return
        try:
            cb()
        except Exception as e:
            log_err(f"账号变更回调异常: {e}")

    def _switch_account(self, mid):
        cb = self.switch_account_cb
        if not cb:
            log_err("未配置 switch_account_cb")
            return
        try:
            cb(mid)
        except Exception as e:
            log_err(f"切换账号失败: {e}")

    def _logout_account(self):
        cb = self.logout_account_cb
        if not cb:
            try:
                from tkinter import messagebox
                messagebox.showwarning(
                    "退出登录", "程序未注入 logout_account_cb",
                    parent=self.root)
            except Exception:
                pass
            return
        try:
            cb()
        except Exception as e:
            log_err(f"退出登录失败: {e}")

    def _start_avatar_worker(self):
        threading.Thread(target=self._avatar_worker, daemon=True).start()

    def _avatar_worker(self):
        while True:
            try:
                url = self.avatar_requests.get(timeout=1.0)
            except queue.Empty:
                continue
            except Exception:
                continue
            if not url or url in self.avatar_cache:
                self.avatar_pending.discard(url)
                continue
            try:
                img = avatar_cache.load_image(url)
                if img is None:
                    self.avatar_pending.discard(url)
                    continue
                self.avatar_done.put((url, img))
            except Exception:
                self.avatar_pending.discard(url)

    def _request_avatar(self, url):
        if not url:
            return
        if url.startswith("http://"):
            url = "https://" + url[7:]
        if url in self.avatar_cache or url in self.avatar_pending:
            return
        self.avatar_pending.add(url)
        try:
            self.avatar_requests.put(url)
        except Exception:
            pass

    def _get_avatar_photo(self, url, size):
        photos = self.avatar_cache.get(url)
        if not photos:
            return None
        self._avatar_lru[url] = time.time()
        if size in photos:
            return photos[size]
        img = photos.get("_src")
        if img is None:
            return None
        px = {"tiny": 20, "card": 32, "rank": 32,
              "big": 56, "pk": 64}.get(size)
        if not px:
            return None
        try:
            photo = ImageTk.PhotoImage(
                img.resize((px, px), Image.LANCZOS),
                master=self.root)
            photos[size] = photo
            return photo
        except Exception:
            return None

    def _clean_avatar_cache(self):
        try:
            n = len(self.avatar_cache)
            if n <= AVATAR_MAX:
                return
            items = sorted(self._avatar_lru.items(), key=lambda x: x[1])
            drop = n - int(AVATAR_MAX * 0.7)
            if drop < 1:
                drop = 1
            for url, _ in items[:drop]:
                self.avatar_cache.pop(url, None)
                self._avatar_lru.pop(url, None)
        except Exception:
            pass

    def _apply_avatar_now(self, url):
        if self._account_face_url == url:
            ph = self._get_avatar_photo(url, "tiny")
            if ph:
                try:
                    self.account_btn.config(
                        image=ph,
                        text=" " + (account.account_info.get("uname")
                                    or "账号"))
                    self._account_avatar_photo = ph
                except Exception:
                    pass
        for rid, st in self.rooms_state.items():
            if st.get("anchor_face") == url:
                refs = self.room_cards.get(rid)
                if refs and widget_alive(refs.get("avatar")):
                    ph = self._get_avatar_photo(url, "card")
                    if ph:
                        try:
                            refs["avatar"].config(image=ph, text="")
                            refs["avatar"].image = ph
                        except Exception:
                            pass
        cur_st = self.rooms_state.get(self.current_room)
        if cur_st:
            if cur_st.get("anchor_face") == url:
                if widget_alive(self.header_avatar_label):
                    ph = self._get_avatar_photo(url, "big")
                    if ph:
                        try:
                            self.header_avatar_label.config(
                                image=ph, text="")
                            self._header_avatar_photo = ph
                        except Exception:
                            pass
            pk = cur_st.get("pk", {})
            if pk.get("active") or cur_st.get("pk_manual_open"):
                if pk.get("my_face") == url or \
                        pk.get("oppo_face") == url:
                    self._refresh_pk_panel()
        self._refresh_rank_display()

    def _update_account_button(self, info):
        if not widget_alive(self.account_btn):
            return
        if info.get("is_login"):
            name = info.get("uname", "未知")
            face = info.get("face", "")
            if face.startswith("http://"):
                face = "https://" + face[7:]
            if face:
                self._account_face_url = face
                cached = self.avatar_cache.get(face)
                ph = None
                if cached and cached.get("tiny"):
                    ph = cached["tiny"]
                elif cached and cached.get("_src"):
                    ph = self._get_avatar_photo(face, "tiny")
                if ph:
                    try:
                        self.account_btn.config(image=ph, text=" " + name)
                        self._account_avatar_photo = ph
                    except Exception:
                        pass
                else:
                    self.account_btn.config(image="", text=" " + name)
                    self._request_avatar(face)
            else:
                self.account_btn.config(image="", text=" " + name)
            self.account_btn.config(fg=ACCENT)
        else:
            self.account_btn.config(image="", text="未登录", fg=FG_SUB)

    def register_room(self, room_id):
        self._safe_put(("register_room", room_id))

    def unregister_room(self, room_id):
        self._safe_put(("unregister_room", room_id))

    def _register_room_impl(self, room_id):
        if room_id in self.rooms_state:
            return
        self.rooms_state[room_id] = self._new_room_state(room_id)
        self.room_ids.append(room_id)
        self._build_room_card(self.list_inner, room_id)
        try:
            if self.list_inner is not None:
                parent_canvas = self.list_inner.master
                if parent_canvas is not None:
                    bind_mousewheel_recursive(parent_canvas,
                                              self.list_inner)
        except Exception:
            pass
        if widget_alive(self.room_count_label):
            try:
                self.room_count_label.config(text=f"{len(self.room_ids)}")
            except Exception:
                pass
        self._refresh_title()
        self._update_room_card_status(room_id)
        self._switch_room(room_id)
        self._refresh_room_mgr_if_open()
        log(f"UI 已注册房间 {room_id}", "UI")
        self._fetch_area_info(room_id)
        try:
            live_player.url_provider.prefetch_async(
                room_id, qn=10000, platform_="web")
        except Exception:
            pass

    def _unregister_room_impl(self, room_id):
        if room_id not in self.rooms_state:
            return
        del self.rooms_state[room_id]
        if room_id in self.room_ids:
            self.room_ids.remove(room_id)
        refs = self.room_cards.pop(room_id, None)
        if refs:
            try:
                refs["card"].destroy()
            except Exception:
                pass
        self._area_fetch_requested.discard(room_id)
        if widget_alive(self.room_count_label):
            try:
                self.room_count_label.config(text=f"{len(self.room_ids)}")
            except Exception:
                pass
        self._refresh_title()
        if self.current_room == room_id:
            if self.room_ids:
                self.current_room = self.room_ids[0]
                self._update_card_highlight(self.current_room, True)
                self._refresh_main_panel()
            else:
                self.current_room = 0
                self._refresh_main_panel()
        self._refresh_room_mgr_if_open()
        log(f"UI 已注销房间 {room_id}", "UI")

    def _on_send(self):
        try:
            msg = self.entry.get().strip()
        except Exception:
            return
        if not msg:
            return
        try:
            self.entry.delete(0, tk.END)
        except Exception:
            pass
        try:
            self.send_cb(self.current_room, msg)
        except Exception as e:
            log_err(f"发送异常: {e}")

    # ============================================================
    #  ★ 分区映射表加载（无限重试，指数退避至 60s 封顶）
    # ============================================================
    def _ensure_area_loaded(self, force=False, _retry=0):
        """拉取分区映射表。失败无限重试，退避 8s→16s→32s→60s 封顶。"""
        if self._area_loaded and self._area_mgr.loaded and not force:
            return

        # 防止重复触发同一轮请求（force=True 时如果已有请求在跑，仍会继续）
        if _retry == 0:
            self._area_map_retry = 0

        def _worker():
            ok = False
            try:
                ok = bool(self._area_mgr.fetch(force=force))
            except Exception as e:
                log_err(f"加载分区映射失败: {e}")
                ok = False

            def _done():
                if not self._root_alive():
                    return
                if ok and getattr(self._area_mgr, "loaded", False):
                    self._area_loaded = True
                    self._area_map_retry = 0
                    self._refresh_all_area_labels()
                    self._refresh_area_capsule()
                    log("分区映射加载成功", "UI", show=False)
                else:
                    # 无上限重试；间隔指数退避，封顶 60 秒
                    next_retry = _retry + 1
                    delay = min(
                        self.AREA_MAP_RETRY_MAX_MS,
                        self.AREA_MAP_RETRY_BASE_MS * (2 ** min(next_retry - 1, 3)),
                    )
                    log(
                        f"分区映射加载失败，{delay / 1000:.0f}s 后重试"
                        f"（第 {next_retry} 次）",
                        "UI", show=False,
                    )
                    try:
                        self.root.after(
                            delay,
                            lambda r=next_retry: self._ensure_area_loaded(
                                force=True, _retry=r),
                        )
                    except Exception:
                        pass

            try:
                self.root.after(0, _done)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    # ============================================================
    #  ★ 周期巡检：每 10 秒扫一遍所有房间，缺什么补什么
    # ============================================================
    def _fetch_all_rooms_area(self):
        if not self._root_alive():
            return
        for rid in list(self.room_ids):
            state = self.rooms_state.get(rid)
            if not state:
                continue
            # 只要 area_id 与 area_name 都已就位就不再请求；
            # 否则（无论缺哪一个）都补拉一次
            if state.get("area_id") and state.get("area_name"):
                self._update_room_card_area(rid)
                continue
            self._fetch_area_info(rid)

        # 排下一轮巡检
        try:
            self.root.after(self.AREA_SCAN_INTERVAL_MS,
                            self._fetch_all_rooms_area)
        except Exception:
            pass

    # ============================================================
    #  ★ 单房间分区请求（失败不主动重试，交给周期巡检接管）
    # ============================================================
    def _fetch_area_info(self, rid, _retry=0):
        """请求单个房间的分区信息。不自己重试，由周期巡检驱动。"""
        if rid in self._area_fetch_requested:
            return
        state = self.rooms_state.get(rid)
        if not state:
            return
        # 数据齐全则无需再查
        if state.get("area_id") and state.get("area_name"):
            return
        self._area_fetch_requested.add(rid)

        def _worker():
            area_id, area_name = 0, ""
            try:
                area_id, area_name = self._try_fetch_area_sync(rid)
            except Exception as e:
                log_err(f"获取房间 {rid} 分区异常: {e}")
            finally:
                # 无论成败都释放占位，让下一轮巡检接管
                self._area_fetch_requested.discard(rid)

            if area_id or area_name:
                try:
                    self.root.after(
                        0,
                        lambda: self._on_area_fetched(rid, area_id, area_name),
                    )
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    # ============================================================
    #  ★ 双接口同步拉取（主接口失败自动换备用）
    # ============================================================
    @staticmethod
    def _try_fetch_area_sync(rid):
        """同步获取房间 area_id / area_name。

        主接口：Room/get_info
        备用接口：getInfoByRoom（其 room_info 里同样有 area_id / area_name）
        返回 (area_id, area_name)，任一或两者非空即视为成功。
        """
        import urllib.request

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0 Safari/537.36"
            ),
            "Referer": "https://live.bilibili.com/",
        }

        def _http_json(url):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=8) as r:
                    return json.loads(r.read().decode("utf-8"))
            except Exception:
                return None

        # 1) 主接口
        try:
            data = _http_json(
                f"https://api.live.bilibili.com/room/v1/Room/get_info"
                f"?room_id={rid}"
            )
            if isinstance(data, dict) and data.get("code") == 0:
                d = data.get("data") or {}
                aid = int(d.get("area_id", 0) or 0)
                aname = str(d.get("area_name", "") or "")
                if aid or aname:
                    return aid, aname
        except Exception:
            pass

        # 2) 备用接口
        try:
            data = _http_json(
                f"https://api.live.bilibili.com/xlive/web-room/v1/index/"
                f"getInfoByRoom?room_id={rid}"
            )
            if isinstance(data, dict) and data.get("code") == 0:
                ri = (data.get("data") or {}).get("room_info") or {}
                aid = int(ri.get("area_id", 0) or 0)
                aname = str(ri.get("area_name", "") or "")
                return aid, aname
        except Exception:
            pass

        return 0, ""

    # ============================================================
    #  ★ 分区信息回写（允许“补缺”）
    # ============================================================
    def _on_area_fetched(self, rid, area_id, area_name):
        if not self._root_alive():
            return
        state = self.rooms_state.get(rid)
        if not state:
            return
        changed = False
        if area_id and not state.get("area_id"):
            state["area_id"] = area_id
            changed = True
        if area_name and not state.get("area_name"):
            state["area_name"] = area_name
            changed = True
        if changed:
            self._update_room_card_area(rid)
            if rid == self.current_room:
                self._refresh_area_capsule()
        # 无变更时不输出日志，避免巡检刷屏

    def _refresh_all_area_labels(self):
        for rid in self.room_ids:
            self._update_room_card_area(rid)

    # ============================================================
    #  ★ 卡片分区显示（三级回退，绝不留白）
    # ============================================================
    def _update_room_card_area(self, rid):
        state = self.rooms_state.get(rid)
        refs = self.room_cards.get(rid)
        if not state or not refs:
            return
        area_lbl = refs.get("area")
        if not widget_alive(area_lbl):
            return

        area_id = state.get("area_id", 0)
        area_name = state.get("area_name", "")

        text = ""
        if area_id or area_name:
            if self._area_mgr.loaded and area_id:
                full = self._area_mgr.get_full_path(area_id)
                if full and full != str(area_id):
                    text = full
                else:
                    # 映射里查不到，退回 API 给的短名
                    text = area_name or f"分区 {area_id}"
            else:
                # 映射还没加载完，先用 API 短名顶着
                text = area_name or f"分区 {area_id}"

        try:
            if area_lbl.cget("text") != text:
                area_lbl.config(text=text)
        except Exception:
            pass

    # ============================================================
    #  ★ 胶囊分区显示（三级回退；无数据时显示"加载中…"）
    # ============================================================
    def _refresh_area_capsule(self):
        state = self.rooms_state.get(self.current_room)
        if not state or not widget_alive(self.area_val_label):
            return

        area_id = state.get("area_id", 0)
        area_name = state.get("area_name", "")

        if not area_id and not area_name:
            text = "加载中…"
        elif self._area_mgr.loaded and area_id:
            full = self._area_mgr.get_full_path(area_id)
            if full and full != str(area_id):
                text = full
            else:
                text = area_name or f"分区 {area_id}"
        else:
            text = area_name or f"分区 {area_id}"

        try:
            if self.area_val_label.cget("text") != text:
                self.area_val_label.config(text=text)
        except Exception:
            pass

    @staticmethod
    def _status_color(key, value):
        if key == "连接":
            return SUCCESS if value == "在线" else DANGER
        if key == "直播":
            if value == "直播中":
                return SUCCESS
            if value == "轮播":
                return WARN
            return FG_DIM
        if key == "人气":
            return WARN
        if key == "在线":
            return ACCENT
        if key == "排名":
            return INFO
        return FG_MAIN

    def _update_capsule(self, key, value):
        cap = self.capsule_labels.get(key)
        if not cap or not widget_alive(cap.get("val")):
            return
        color = self._status_color(key, value)
        try:
            cap["val"].config(text=str(value), fg=color)
        except Exception:
            pass

    def _update_watched_label(self):
        state = self.rooms_state.get(self.current_room)
        if not state or not widget_alive(self.watched_val_label):
            return
        try:
            v = int(state["status"].get("watched", 0) or 0)
        except Exception:
            v = 0
        try:
            if v >= 10000:
                s = f"{v / 10000:.1f}万"
            else:
                s = str(v)
            self.watched_val_label.config(text=s)
        except Exception:
            pass

    def _update_room_card_pk(self, rid):
        state = self.rooms_state.get(rid)
        refs = self.room_cards.get(rid)
        if not state or not refs:
            return
        pk = state.get("pk", {})
        pk_row = refs.get("pk_row")
        pk_label = refs.get("pk_label")
        if not pk_row or not pk_label:
            return
        try:
            if pk.get("active"):
                my_name = pk.get("my_name") or "我"
                oppo_name = pk.get("oppo_name") or "对手"
                my_votes = pk.get("my_votes", 0)
                oppo_votes = pk.get("oppo_votes", 0)
                txt = (f"PK: {my_name} {my_votes} vs "
                       f"{oppo_name} {oppo_votes}")
                pk_label.config(text=txt, fg=DANGER)
                if not pk_row.winfo_ismapped():
                    pk_row.pack(fill=tk.X, pady=(4, 0))
            else:
                if pk_row.winfo_ismapped():
                    pk_row.pack_forget()
        except Exception:
            pass

    def _update_room_card_status(self, rid):
        state = self.rooms_state.get(rid)
        refs = self.room_cards.get(rid)
        if not state or not refs:
            return
        try:
            name = state.get("anchor_name") or f"房间 {rid}"
            if widget_alive(refs["name"]):
                refs["name"].config(text=name)
            face = state.get("anchor_face", "")
            if face and widget_alive(refs["avatar"]):
                if face.startswith("http://"):
                    face_url = "https://" + face[7:]
                else:
                    face_url = face
                cached = self.avatar_cache.get(face_url)
                ph = None
                if cached and cached.get("card"):
                    ph = cached["card"]
                elif cached and cached.get("_src"):
                    ph = self._get_avatar_photo(face_url, "card")
                if ph:
                    refs["avatar"].config(image=ph, text="")
                    refs["avatar"].image = ph
                else:
                    self._request_avatar(face_url)
            conn = state["status"].get("连接")
            live = state["status"].get("直播")
            if conn != "在线":
                dot_color = DANGER
            elif live == "直播中":
                dot_color = SUCCESS
            elif live == "轮播":
                dot_color = WARN
            else:
                dot_color = FG_DIM
            if widget_alive(refs["dot"]):
                items = refs["dot"].find_withtag("dot")
                if items:
                    refs["dot"].itemconfig(items[0], fill=dot_color)
                else:
                    refs["dot"].create_oval(2, 2, 8, 8, fill=dot_color,
                                            outline="", tags="dot")
            d = state["status"].get("弹幕", 0)
            if widget_alive(refs["stat"]):
                refs["stat"].config(text=f"弹幕 {d}")
        except Exception:
            pass
        self._update_room_card_area(rid)
        self._update_room_card_pk(rid)

    def _refresh_all_room_cards(self):
        for rid in self.room_ids:
            self._update_room_card_status(rid)

    def _refresh_header_info(self):
        state = self.rooms_state.get(self.current_room)
        if not state or not widget_alive(self.anchor_subtitle):
            return
        anchor_name = state.get("anchor_name", "")
        try:
            if anchor_name:
                self.anchor_subtitle.config(
                    text=f"主播 {anchor_name} · 房间 {self.current_room}"
                         f"（点击查看详情）")
            else:
                self.anchor_subtitle.config(
                    text=f"房间 {self.current_room}")
        except Exception:
            pass
        face = state.get("anchor_face", "")
        if face:
            if face.startswith("http://"):
                face_url = "https://" + face[7:]
            else:
                face_url = face
            cached = self.avatar_cache.get(face_url)
            ph = None
            if cached and cached.get("big"):
                ph = cached["big"]
            elif cached and cached.get("_src"):
                ph = self._get_avatar_photo(face_url, "big")
            if ph and widget_alive(self.header_avatar_label):
                try:
                    self.header_avatar_label.config(image=ph, text="")
                    self._header_avatar_photo = ph
                except Exception:
                    pass
            else:
                if widget_alive(self.header_avatar_label):
                    try:
                        self.header_avatar_label.config(image="", text="")
                    except Exception:
                        pass
                self._request_avatar(face_url)
        else:
            if widget_alive(self.header_avatar_label):
                try:
                    self.header_avatar_label.config(image="", text="")
                except Exception:
                    pass

    def _refresh_main_panel(self):
        state = self.rooms_state.get(self.current_room)
        if not state:
            if widget_alive(self.title_label):
                try:
                    self.title_label.config(
                        text="没有正在监听的直播间")
                except Exception:
                    pass
            if widget_alive(self.anchor_subtitle):
                try:
                    self.anchor_subtitle.config(text="")
                except Exception:
                    pass
            if widget_alive(self.header_avatar_label):
                try:
                    self.header_avatar_label.config(image="", text="")
                except Exception:
                    pass
            for k in TOP_KEYS:
                self._update_capsule(k, "-")
            if widget_alive(self.area_val_label):
                try:
                    self.area_val_label.config(text="—")
                except Exception:
                    pass
            if widget_alive(self.watched_val_label):
                try:
                    self.watched_val_label.config(text="0")
                except Exception:
                    pass
            if widget_alive(self.event_text):
                try:
                    self.event_text.configure(state=tk.NORMAL)
                    self.event_text.delete("1.0", tk.END)
                    self.event_text.configure(state=tk.DISABLED)
                except Exception:
                    pass
            self.pk_panel.grid_remove()
            return
        if widget_alive(self.title_label):
            try:
                self.title_label.config(text=state["title"])
            except Exception:
                pass
        self._refresh_header_info()
        self._refresh_area_capsule()
        self._update_watched_label()
        if not state.get("area_id") and not state.get("area_name"):
            self._fetch_area_info(self.current_room)
        if self._live_dialog and self._live_dialog.winfo_exists():
            try:
                self._live_dialog.title(
                    f"直播画面 · 房间 {self.current_room}")
                if widget_alive(self._live_room_lbl):
                    self._live_room_lbl.config(
                        text=f"房间 {self.current_room}")
            except Exception:
                pass
            self._prefetch_current_room_urls()
        if self._interact_window and \
                self._interact_window.winfo_exists():
            try:
                self._interact_window.title(
                    f"互动消息 · 房间 {self.current_room}")
                if widget_alive(self._interact_room_lbl):
                    self._interact_room_lbl.config(
                        text=f"房间 {self.current_room}")
                self._interact_room_id = self.current_room
                self._rebuild_interact(
                    state.get("interact_buffer", []))
            except Exception:
                pass
        for k in TOP_KEYS:
            v = state["status"].get(k, "-")
            self._update_capsule(k, v)
        self._rebuild_event_text(state["event_buffer"])
        self._refresh_rank_display()
        self._refresh_pk_panel()

    def _refresh_rank_display(self):
        if not widget_alive(self.rank_inner):
            return
        state = self.rooms_state.get(self.current_room)
        rank_list = state["rank_list"] if state else []

        key = tuple(
            (it.get("uid"), it.get("score"),
             it.get("uname"), it.get("medal_level"))
            for it in rank_list)
        now = time.time()
        if key == self._rank_render_key and \
                now - self._rank_render_ts < self.RANK_MIN_INTERVAL:
            return
        self._rank_render_key = key
        self._rank_render_ts = now

        for w in self.rank_inner.winfo_children():
            w.destroy()

        if widget_alive(self.rank_count_label):
            try:
                self.rank_count_label.config(text=f"{len(rank_list)} 人")
            except Exception:
                pass

        if not rank_list:
            tk.Label(self.rank_inner, text="暂无数据", fg=FG_DIM,
                     bg=BG_PANEL, font=FONT_BODY).pack(pady=24)
            return

        for i, item in enumerate(rank_list, 1):
            self._build_rank_item(self.rank_inner, i, item)

        if self._rank_canvas is not None:
            def _later():
                try:
                    if widget_alive(self._rank_canvas):
                        self._rank_canvas.configure(
                            scrollregion=self._rank_canvas.bbox("all"))
                except Exception:
                    pass
            try:
                self._rank_canvas.after_idle(_later)
            except Exception:
                pass

    def _build_rank_item(self, parent, rank, item):
        is_top3 = rank <= 3
        bg = BG_CARD if is_top3 else BG_PANEL

        row = tk.Frame(parent, bg=bg)
        row.pack(fill=tk.X, padx=2, pady=2)

        rank_colors = {1: "#ffd700", 2: "#c0c0c0", 3: "#cd7f32"}
        rank_color = rank_colors.get(rank, FG_DIM)
        rank_font = (("Microsoft YaHei UI", 12, "bold")
                     if is_top3 else FONT_SMALL)
        tk.Label(row, text=str(rank), fg=rank_color, bg=bg,
                 font=rank_font, width=2).pack(side=tk.LEFT,
                                                padx=8, pady=8)

        url = item.get("face", "")
        if url.startswith("http://"):
            url = "https://" + url[7:]
        user_uid = item.get("uid", 0) or 0
        user_name = item.get("uname", "") or ""
        avatar_ph = None
        if url:
            photos = self.avatar_cache.get(url)
            if photos and photos.get("rank"):
                avatar_ph = photos["rank"]
            elif photos and photos.get("_src"):
                avatar_ph = self._get_avatar_photo(url, "rank")

        av_wrap = tk.Frame(row, bg=bg, cursor="hand2")
        av_wrap.pack(side=tk.LEFT, pady=8)
        av = tk.Label(av_wrap, bg=bg, text="", bd=0, relief=tk.FLAT,
                       cursor="hand2")
        av.pack()
        if avatar_ph:
            av.config(image=avatar_ph)
            av.image = avatar_ph
        elif url:
            self._request_avatar(url)

        if user_uid:
            av.bind("<Button-1>",
                     lambda e, u=user_uid, n=user_name, f=url:
                     self._show_user_detail(uid=u, name=n, face=f))
            av_wrap.bind("<Button-1>",
                          lambda e, u=user_uid, n=user_name, f=url:
                          self._show_user_detail(uid=u, name=n, face=f))

        info = tk.Frame(row, bg=bg)
        info.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=10)

        uname = item.get("uname", "?")
        if len(uname) > 10:
            uname = uname[:10] + "..."
        bg_name = _norm_color(item.get("color_main", ""), "")
        fg_name = _norm_color(item.get("color_text", ""), "")
        if bg_name:
            if not fg_name:
                fg_name = _pick_text_color(bg_name)
            name_lbl = tk.Label(info, text=" " + uname + " ",
                                 fg=fg_name, bg=bg_name,
                                 font=FONT_BODY, anchor=tk.W,
                                 cursor="hand2")
            name_lbl.pack(fill=tk.X, pady=(1, 0))
        else:
            name_lbl = tk.Label(info, text=uname, fg=FG_MAIN, bg=bg,
                                 font=FONT_BODY, anchor=tk.W,
                                 cursor="hand2")
            name_lbl.pack(fill=tk.X)

        if user_uid:
            name_lbl.bind("<Button-1>",
                           lambda e, u=user_uid, n=user_name, f=url:
                           self._show_user_detail(uid=u, name=n, face=f))

        mn = item.get("medal_name", "")
        ml = item.get("medal_level", 0)
        if mn or ml:
            medal_text = "[" + mn + (f" {ml}" if ml else "") + "]"
            mcolor = _norm_color(item.get("color_border", ""), ACCENT)
            tk.Label(info, text=medal_text, fg=mcolor, bg=bg,
                     font=FONT_TINY, anchor=tk.W).pack(fill=tk.X,
                                                        pady=(2, 0))

        score = item.get("score", 0)
        if score:
            score_str = (f"{score / 10000:.1f}万"
                         if score >= 10000 else str(score))
            tk.Label(row, text=score_str, fg=WARN, bg=bg,
                     font=FONT_SMALL, anchor=tk.E).pack(
                side=tk.RIGHT, padx=10)

    def _switch_room(self, rid):
        if rid not in self.rooms_state or rid == self.current_room:
            return
        old = self.current_room
        self.current_room = rid
        if old:
            self._update_card_highlight(old, False)
        self._update_card_highlight(rid, True)
        self._refresh_main_panel()
        try:
            live_player.url_provider.prefetch_async(
                rid, qn=10000, platform_="web")
        except Exception:
            pass

    def _update_card_highlight(self, rid, is_cur):
        refs = self.room_cards.get(rid)
        if not refs:
            return
        bg = BG_CARD if is_cur else BG_PANEL
        bar_bg = ACCENT if is_cur else BG_PANEL
        for key in ("card", "inner", "row1", "avatar_wrap", "avatar",
                    "name", "sub", "dot", "row2", "stat",
                    "row_area", "area", "pk_row", "pk_label"):
            if key in refs and widget_alive(refs[key]):
                try:
                    refs[key].config(bg=bg)
                except Exception:
                    pass
        if widget_alive(refs.get("bar")):
            try:
                refs["bar"].config(bg=bar_bg)
            except Exception:
                pass

    def _show_user_detail(self, uid=0, room_id=0, name="", face=""):
        if not self._root_alive():
            return
        if not uid and not room_id:
            return
        try:
            dlg = UserDetailDialog(self.root, uid=uid, room_id=room_id,
                                    initial_name=name, initial_face=face)
            self._user_detail_windows.append(dlg)
            self._user_detail_windows = [
                w for w in self._user_detail_windows
                if not getattr(w, "destroyed", True)
                or (w.win and w.win.winfo_exists())]
        except Exception as e:
            log_err(f"打开用户详情失败: {e}")

    def _show_anchor_detail(self, rid):
        state = self.rooms_state.get(rid)
        if not state:
            return
        self._show_user_detail(
            uid=state.get("anchor_uid", 0), room_id=rid,
            name=state.get("anchor_name", ""),
            face=state.get("anchor_face", ""))

    def _show_current_anchor_detail(self):
        rid = self.current_room
        if not rid:
            return
        self._show_anchor_detail(rid)

    def add_event(self, room_id, msg, style=None, color_info=None):
        self._safe_put(("event", room_id, msg, style, color_info))

    def update_status(self, room_id, key, value):
        self._safe_put(("status", room_id, key, value))

    def update_title(self, room_id, title):
        self._safe_put(("title", room_id, title))

    def update_rank_list(self, room_id, rank_list):
        self._safe_put(("rank", room_id, list(rank_list)))

    def update_anchor(self, room_id, uname, face, uid=0):
        self._safe_put(("anchor", room_id, uname, face, int(uid or 0)))

    def update_area(self, room_id, area_id, area_name=""):
        self._safe_put(("area", room_id, area_id, area_name))

    def update_pk(self, room_id, pk_data):
        self._safe_put(("pk", room_id, dict(pk_data) if pk_data else {}))

    def update_account(self, info):
        self._safe_put(("account", dict(info)))