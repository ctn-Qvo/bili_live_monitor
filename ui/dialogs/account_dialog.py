# -*- coding: utf-8 -*-
"""账号管理对话框 + 红包日志独立窗口"""
import asyncio
import threading
import time

import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

import account
import avatar_cache
from logger import log, log_err

from .constants import (
    BG_MAIN, BG_PANEL, BG_CARD, BG_INPUT, BG_BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT, WARN,
    BTN_PRIMARY, BTN_PRIMARY_HOVER,
    BTN_DANGER, BTN_DANGER_HOVER,
    BTN_NEUTRAL, BTN_NEUTRAL_HOVER,
    BTN_INFO, BTN_INFO_HOVER, BTN_WARN,
    FONT_TITLE, FONT_HEAD, FONT_BODY, FONT_SMALL,
    FONT_TINY, FONT_BTN, FONT_MONO,
    _MEDAL_CACHE,
)
from .ttk_style import (
    _center, _ensure_dialog_style,
    _install_combobox_listbox_style,
    _int_to_hex, _pick_text_color,
)
from .safe_mixin import _SafeToplevelMixin
from .ip_zone import _fetch_ip_zone, _fmt_ip_zone

try:
    from auth import (
        api_get_all_medals, api_wear_medal,
    )
except Exception:
    api_get_all_medals = None
    api_wear_medal = None


# ============================================================
#  红包运行日志 - 独立窗口
# ============================================================
class RpLogWindow:
    MAX_LINES = 5000

    LEVEL_COLORS = {
        "OK": "#2ecc71",
        "WIN": "#f1c40f",
        "INFO": "#ecf0f1",
        "WARN": "#e67e22",
        "ERR": "#e74c3c",
        "ERR!": "#e74c3c",
        "DEBUG": "#95a5a6",
    }

    def __init__(self, parent):
        self.destroyed = False
        self._paused = False
        self._pending = []

        self.win = tk.Toplevel(parent)
        self.win.title("红包运行日志")
        self.win.configure(bg=BG_MAIN)
        try:
            sh = self.win.winfo_screenheight()
            wh = min(800, max(500, sh - 160))
        except Exception:
            wh = 700
        _center(self.win, 900, wh)
        self.win.minsize(700, 400)
        try:
            self.win.transient(parent)
        except Exception:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self._close)

        bar = tk.Frame(self.win, bg=BG_PANEL)
        bar.pack(fill=tk.X, padx=10, pady=(10, 6))

        tk.Label(bar, text="红包运行日志",
                 fg=ACCENT, bg=BG_PANEL,
                 font=FONT_HEAD).pack(side=tk.LEFT)

        self._count_lbl = tk.Label(
            bar, text="0 行", fg=FG_DIM, bg=BG_PANEL,
            font=FONT_SMALL)
        self._count_lbl.pack(side=tk.LEFT, padx=(12, 0))

        self._pause_btn = tk.Button(
            bar, text="暂停", command=self._toggle_pause,
            bg=BTN_INFO, fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=12, pady=4, cursor="hand2")
        self._pause_btn.pack(side=tk.RIGHT, padx=(6, 0))

        tk.Button(bar, text="清空",
                  command=self._clear,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=4, cursor="hand2").pack(
            side=tk.RIGHT, padx=(6, 0))

        tk.Button(bar, text="导出",
                  command=self._export,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=4, cursor="hand2").pack(
            side=tk.RIGHT, padx=(6, 0))

        tk.Button(bar, text="关闭",
                  command=self._close,
                  bg=BTN_DANGER, fg="#ffffff",
                  activebackground=BTN_DANGER_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=4, cursor="hand2").pack(
            side=tk.RIGHT, padx=(6, 0))

        wrap = tk.Frame(self.win, bg=BG_INPUT,
                         highlightthickness=1,
                         highlightbackground=BG_BORDER)
        wrap.pack(fill=tk.BOTH, expand=True,
                  padx=10, pady=(0, 10))

        self.text = tk.Text(
            wrap, bg=BG_INPUT, fg=FG_SUB, font=FONT_MONO,
            wrap=tk.WORD, state=tk.DISABLED,
            relief=tk.FLAT, bd=0, padx=10, pady=8,
            selectbackground=BG_CARD,
            selectforeground=FG_MAIN)
        self.text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        sb = tk.Scrollbar(wrap, orient=tk.VERTICAL,
                          command=self.text.yview,
                          bg=BG_PANEL, troughcolor=BG_PANEL,
                          activebackground=BG_BORDER, bd=0,
                          highlightthickness=0, width=10,
                          relief=tk.FLAT)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.text.configure(yscrollcommand=sb.set)

        for level, color in self.LEVEL_COLORS.items():
            self.text.tag_config(f"lvl_{level}",
                                  foreground=color)
        self.text.tag_config("ts", foreground=FG_DIM)
        self.text.tag_config("auto", foreground=ACCENT)

        try:
            from red_packet import red_packet_manager
            buf = red_packet_manager.get_log_buffer() or []
        except Exception:
            buf = []
        for ts, level, msg in buf:
            self._append_raw(ts, level, msg, from_history=True)
        self._update_count()

    def append(self, level, msg):
        if self.destroyed:
            return
        if self._paused:
            self._pending.append((level, msg))
            if len(self._pending) > 2000:
                self._pending = self._pending[-1000:]
            return
        self._append_raw(time.strftime("%H:%M:%S"), level, msg)
        self._update_count()

    def _append_raw(self, ts, level, msg, from_history=False):
        try:
            self.text.configure(state=tk.NORMAL)
            tag_ts = "ts"
            tag_lv = f"lvl_{level}" if f"lvl_{level}" in \
                self.LEVEL_COLORS else "lvl_INFO"

            self.text.insert(tk.END, f"[{ts}] ", tag_ts)
            self.text.insert(tk.END, f"[{level}] ", (tag_lv,))
            if from_history:
                self.text.insert(tk.END, "(*) ", "auto")
            self.text.insert(tk.END, msg + "\n", (tag_lv,))

            n = int(self.text.index("end-1c").split(".")[0])
            if n > self.MAX_LINES:
                self.text.delete("1.0",
                                  f"{n - self.MAX_LINES + 1}.0")

            self.text.see(tk.END)
        except Exception:
            pass
        finally:
            try:
                self.text.configure(state=tk.DISABLED)
            except Exception:
                pass

    def _update_count(self):
        try:
            n = int(self.text.index("end-1c").split(".")[0])
            suffix = ""
            if self._paused and self._pending:
                suffix = f"（暂停中，待追加 {len(self._pending)}）"
            self._count_lbl.config(text=f"{n} 行{suffix}")
        except Exception:
            pass

    def _toggle_pause(self):
        self._paused = not self._paused
        if self._paused:
            self._pause_btn.config(
                text="继续", bg=BTN_WARN)
        else:
            self._pause_btn.config(
                text="暂停", bg=BTN_INFO)
            pending = self._pending
            self._pending = []
            for level, msg in pending:
                self._append_raw(
                    time.strftime("%H:%M:%S"), level, msg)
            self._update_count()

    def _clear(self):
        try:
            self.text.configure(state=tk.NORMAL)
            self.text.delete("1.0", tk.END)
            self.text.configure(state=tk.DISABLED)
        except Exception:
            pass
        self._pending = []
        self._update_count()

    def _export(self):
        try:
            from tkinter import filedialog, messagebox
            path = filedialog.asksaveasfilename(
                parent=self.win,
                title="导出运行日志",
                defaultextension=".log",
                initialfile=time.strftime(
                    "rp_log_%Y%m%d_%H%M%S.log"),
                filetypes=[("日志文件", "*.log"),
                           ("文本文件", "*.txt"),
                           ("所有文件", "*.*")])
            if not path:
                return
            content = self.text.get("1.0", tk.END)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            messagebox.showinfo(
                "导出成功", f"已保存到:\n{path}",
                parent=self.win)
        except Exception as e:
            log_err(f"导出日志失败: {e}")

    def _close(self):
        self.destroyed = True
        try:
            self.win.destroy()
        except Exception:
            pass


# ============================================================
#  AccountDialog
# ============================================================
class AccountDialog(_SafeToplevelMixin):
    def __init__(self, parent, callbacks, refresh_ui_cb=None):
        self.callbacks = callbacks
        self.destroyed = False
        self._photos = {}
        self._pending = set()

        self._medal_items = []
        self._medal_search_var = None
        self._medal_list_inner = None
        self._medal_canvas_window = None
        self._medal_status_lbl = None

        self._medal_search_after_id = None
        self._medal_last_kw = None
        self._medal_max_render = 300

        self._rp_log_window = None

        self.win = tk.Toplevel(parent)
        self.win.title("账号管理")
        self.win.configure(bg=BG_MAIN)
        self.win.transient(parent)
        try:
            sh = self.win.winfo_screenheight()
            wh = min(800, max(560, sh - 120))
        except Exception:
            wh = 700
        _center(self.win, 760, wh)

        _ensure_dialog_style()
        _install_combobox_listbox_style(self.win)

        self._build_bottom_bar()

        header = tk.Frame(self.win, bg=BG_MAIN)
        header.pack(fill=tk.X, padx=24, pady=(20, 6))
        tk.Label(header, text="账号管理",
                 fg=ACCENT, bg=BG_MAIN,
                 font=FONT_TITLE).pack(anchor=tk.W)
        tk.Label(header,
                 text="管理账号 · 粉丝团灯牌 · 高级功能",
                 fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(anchor=tk.W, pady=(2, 0))

        self.ip_zone_frame = tk.Frame(self.win, bg=BG_MAIN)
        self.ip_zone_frame.pack(fill=tk.X, padx=24, pady=(4, 0))

        self.ip_zone_lbl = tk.Label(
            self.ip_zone_frame, text="正在获取 IP 属地...",
            fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL, anchor=tk.W)
        self.ip_zone_lbl.pack(fill=tk.X)

        self.ip_zone_detail_lbl = tk.Label(
            self.ip_zone_frame, text="",
            fg=FG_DIM, bg=BG_MAIN, font=FONT_TINY, anchor=tk.W)
        self.ip_zone_detail_lbl.pack(fill=tk.X, pady=(1, 0))

        ip_btn_row = tk.Frame(self.win, bg=BG_MAIN)
        ip_btn_row.pack(fill=tk.X, padx=24, pady=(2, 0))
        tk.Button(ip_btn_row, text="刷新 IP 属地",
                  command=self._load_ip_zone,
                  bg=BG_CARD, fg=FG_SUB,
                  activebackground=BG_PANEL,
                  activeforeground=ACCENT,
                  font=FONT_TINY, relief=tk.FLAT, bd=0,
                  padx=8, pady=2,
                  cursor="hand2").pack(side=tk.LEFT)

        nb = ttk.Notebook(self.win, style="Dialog.TNotebook")
        nb.pack(fill=tk.BOTH, expand=True, padx=20, pady=8)

        tab_account = tk.Frame(nb, bg=BG_MAIN)
        nb.add(tab_account, text="  账号管理  ")
        self._build_account_tab(tab_account)

        tab_medal = tk.Frame(nb, bg=BG_MAIN)
        nb.add(tab_medal, text="  选择粉丝团灯牌  ")
        self._build_medal_tab(tab_medal)

        tab_advanced = tk.Frame(nb, bg=BG_MAIN)
        nb.add(tab_advanced, text="  高级功能  ")
        self._build_advanced_tab(tab_advanced)

        self.win.protocol("WM_DELETE_WINDOW", self._close)

        self._refresh()
        self._safe_after(200, lambda: self._load_medals(force=False))
        self._safe_after(100, self._load_ip_zone)

    # ---------- IP 属地 ----------
    def _load_ip_zone(self):
        if self.destroyed:
            return
        try:
            if self.ip_zone_lbl.winfo_exists():
                self.ip_zone_lbl.config(
                    text="正在获取 IP 属地...", fg=FG_SUB)
            if self.ip_zone_detail_lbl.winfo_exists():
                self.ip_zone_detail_lbl.config(text="")
        except Exception:
            pass

        def _worker():
            try:
                loop = asyncio.new_event_loop()
                try:
                    info = loop.run_until_complete(_fetch_ip_zone())
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass
            except Exception:
                info = None
            self._safe_after(0, lambda: self._on_ip_zone_ready(info))

        threading.Thread(target=_worker, daemon=True,
                         name="ip-zone-fetch").start()

    def _on_ip_zone_ready(self, info):
        if self.destroyed:
            return
        if not info:
            try:
                if self.ip_zone_lbl.winfo_exists():
                    self.ip_zone_lbl.config(
                        text="IP 属地获取失败", fg=FG_SUB)
            except Exception:
                pass
            return
        try:
            short, details = _fmt_ip_zone(info)
            if self.ip_zone_lbl.winfo_exists():
                self.ip_zone_lbl.config(text=short, fg=ACCENT)
            if self.ip_zone_detail_lbl.winfo_exists():
                self.ip_zone_detail_lbl.config(text=details or "")
        except Exception as e:
            log_err(f"渲染 IP 属地失败: {e}")

    # ---------- 关闭 ----------
    def _close(self):
        self.destroyed = True
        try:
            if self._medal_search_after_id:
                self.win.after_cancel(self._medal_search_after_id)
        except Exception:
            pass
        self._medal_search_after_id = None

        try:
            if self._rp_log_window:
                self._rp_log_window._close()
        except Exception:
            pass
        self._rp_log_window = None

        try:
            self.win.destroy()
        except Exception:
            pass

    # ---------- Tab 1：账号管理 ----------
    def _build_account_tab(self, parent):
        self.current_frame = tk.Frame(parent, bg=BG_CARD)
        self.current_frame.pack(fill=tk.X, padx=12, pady=10)

        tk.Label(parent, text="已保存账号",
                 fg=ACCENT, bg=BG_MAIN,
                 font=FONT_HEAD).pack(anchor=tk.W,
                                       padx=16, pady=(6, 4))

        list_frame = tk.Frame(parent, bg=BG_MAIN)
        list_frame.pack(fill=tk.BOTH, expand=True,
                        padx=12, pady=4)
        self.canvas = tk.Canvas(list_frame, bg=BG_PANEL,
                                 highlightthickness=0)
        sb = tk.Scrollbar(list_frame, orient=tk.VERTICAL,
                          command=self.canvas.yview)
        self.list_inner = tk.Frame(self.canvas, bg=BG_PANEL)
        self.list_inner.bind(
            "<Configure>",
            lambda e: self.canvas.configure(
                scrollregion=self.canvas.bbox("all")))
        self.canvas.create_window(
            (0, 0), window=self.list_inner, anchor=tk.NW)
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    # ---------- Tab 2：粉丝团灯牌 ----------
    def _build_medal_tab(self, parent):
        title_row = tk.Frame(parent, bg=BG_MAIN)
        title_row.pack(fill=tk.X, padx=12, pady=(12, 4))
        tk.Label(title_row, text="我的粉丝团灯牌",
                 fg=ACCENT, bg=BG_MAIN,
                 font=FONT_HEAD).pack(anchor=tk.W)
        tk.Label(title_row,
                 text="点击「佩戴」切换当前显示的勋章（需已登录）",
                 fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(anchor=tk.W, pady=(2, 0))

        search_row = tk.Frame(parent, bg=BG_MAIN)
        search_row.pack(fill=tk.X, padx=12, pady=(8, 4))

        tk.Label(search_row, text="搜索",
                 fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(side=tk.LEFT, padx=(0, 6))

        search_wrap = tk.Frame(search_row, bg=BG_INPUT,
                                highlightthickness=1,
                                highlightbackground=BG_BORDER)
        search_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._medal_search_var = tk.StringVar()
        self._medal_search_var.trace_add(
            "write", self._on_medal_search_changed)

        tk.Entry(
            search_wrap,
            textvariable=self._medal_search_var,
            bg=BG_INPUT, fg=FG_MAIN,
            insertbackground=ACCENT,
            font=FONT_BODY, relief=tk.FLAT, bd=0).pack(
            fill=tk.X, padx=10, pady=6)

        tk.Button(search_row, text="清空",
                  command=lambda: self._medal_search_var.set(""),
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT,
                  padx=10, pady=4, cursor="hand2",
                  bd=0).pack(side=tk.LEFT, padx=(6, 0))
        tk.Button(search_row, text="刷新",
                  command=lambda: self._load_medals(force=True),
                  bg=BTN_INFO, fg="#ffffff",
                  activebackground=BTN_INFO_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT,
                  padx=10, pady=4, cursor="hand2",
                  bd=0).pack(side=tk.LEFT, padx=(6, 0))

        list_wrap = tk.Frame(parent, bg=BG_PANEL,
                              highlightthickness=1,
                              highlightbackground=BG_BORDER)
        list_wrap.pack(fill=tk.BOTH, expand=True,
                       padx=12, pady=(4, 4))

        canvas = tk.Canvas(list_wrap, bg=BG_PANEL,
                            highlightthickness=0, bd=0)
        sb = tk.Scrollbar(
            list_wrap, orient=tk.VERTICAL,
            command=canvas.yview,
            bg=BG_PANEL, troughcolor=BG_PANEL,
            activebackground=BG_BORDER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        self._medal_list_inner = tk.Frame(canvas, bg=BG_PANEL)
        self._medal_list_inner.bind(
            "<Configure>",
            lambda e: canvas.configure(
                scrollregion=canvas.bbox("all")))
        self._medal_canvas_window = canvas.create_window(
            (0, 0), window=self._medal_list_inner, anchor=tk.NW)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        def _on_canvas_resize(e):
            try:
                canvas.itemconfigure(
                    self._medal_canvas_window, width=e.width)
            except Exception:
                pass
        canvas.bind("<Configure>", _on_canvas_resize)

        self._medal_status_lbl = tk.Label(
            parent, text="加载中...", fg=FG_SUB, bg=BG_MAIN,
            font=FONT_SMALL, anchor=tk.W)
        self._medal_status_lbl.pack(fill=tk.X, padx=12, pady=(0, 8))

    # ---------- Tab 3：高级功能 ----------
    def _build_advanced_tab(self, parent):
        from red_packet import red_packet_manager

        # ★ AI 自动回复入口（高级功能顶部）
        try:
            ai_group = tk.Frame(parent, bg=BG_MAIN)
            ai_group.pack(fill=tk.X, padx=16, pady=(12, 4))
            tk.Label(ai_group, text="AI 自动回复（梦依依OVO）",
                     fg=ACCENT, bg=BG_MAIN,
                     font=FONT_HEAD).pack(anchor=tk.W)
            tk.Label(ai_group,
                     text="人设 / API / 房间勾选 / 频率 / 字数上限，"
                          "全部在弹窗里改；账号信息自动拼入提示词",
                     fg=FG_SUB, bg=BG_MAIN,
                     font=FONT_SMALL).pack(anchor=tk.W, pady=(2, 6))
            ai_row = tk.Frame(ai_group, bg=BG_MAIN)
            ai_row.pack(fill=tk.X)
            self._ai_status_lbl = tk.Label(
                ai_row, text="", fg=FG_SUB, bg=BG_MAIN,
                font=FONT_SMALL, anchor=tk.W)
            self._ai_status_lbl.pack(side=tk.LEFT)
            tk.Button(ai_row, text="打开 AI 配置…",
                      command=self._open_ai_config,
                      bg=BTN_INFO, fg="#ffffff",
                      activebackground=BTN_INFO_HOVER,
                      activeforeground="#ffffff",
                      font=FONT_SMALL, relief=tk.FLAT, bd=0,
                      padx=12, pady=4, cursor="hand2").pack(
                side=tk.RIGHT)
            self._refresh_ai_status()
        except Exception as e:
            log_err(f"渲染 AI 区块失败: {e}")

        # 自动抢红包
        tk.Label(parent, text="自动抢红包",
                 fg=ACCENT, bg=BG_MAIN,
                 font=FONT_HEAD).pack(anchor=tk.W, padx=16,
                                       pady=(12, 4))
        tk.Label(parent, text="实时API扫描 + WS开奖推送",
                 fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(anchor=tk.W, padx=16)

        cfg_text = "扫描间隔: 30s  ·  worker 上限: 600s"
        tk.Label(parent, text=cfg_text,
                 fg=FG_DIM, bg=BG_MAIN,
                 font=FONT_TINY).pack(anchor=tk.W, padx=16,
                                       pady=(2, 6))

        ctrl_row = tk.Frame(parent, bg=BG_MAIN)
        ctrl_row.pack(fill=tk.X, padx=16, pady=(4, 4))

        self._rp_status_lbl = tk.Label(
            ctrl_row, text="未开启", fg=FG_SUB, bg=BG_MAIN,
            font=FONT_BODY, anchor=tk.W)
        self._rp_status_lbl.pack(side=tk.LEFT)

        self._rp_toggle_btn = tk.Button(
            ctrl_row, text="开启",
            command=self._toggle_red_packet,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=20, pady=4, cursor="hand2")
        self._rp_toggle_btn.pack(side=tk.RIGHT)

        tk.Button(ctrl_row, text="去重统计",
                  command=self._show_dedup_stats,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=10, pady=4, cursor="hand2").pack(
            side=tk.RIGHT, padx=(6, 6))

        tk.Button(ctrl_row, text="📋 查看运行日志",
                  command=self._open_rp_log_window,
                  bg=BTN_INFO, fg="#ffffff",
                  activebackground=BTN_INFO_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=10, pady=4, cursor="hand2").pack(
            side=tk.RIGHT, padx=(0, 6))

        # 自动抢天选
        tk.Label(parent, text="自动抢天选",
                 fg=ACCENT, bg=BG_MAIN,
                 font=FONT_HEAD).pack(anchor=tk.W, padx=16,
                                       pady=(14, 4))
        tk.Label(parent, text="实时API检测 + WS推送参与",
                 fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(anchor=tk.W, padx=16)

        al_ctrl_row = tk.Frame(parent, bg=BG_MAIN)
        al_ctrl_row.pack(fill=tk.X, padx=16, pady=(4, 4))

        self._al_status_lbl = tk.Label(
            al_ctrl_row, text="已关闭", fg=FG_SUB, bg=BG_MAIN,
            font=FONT_BODY, anchor=tk.W)
        self._al_status_lbl.pack(side=tk.LEFT)

        self._al_toggle_btn = tk.Button(
            al_ctrl_row, text="开启",
            command=self._toggle_anchor_lot,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=20, pady=4, cursor="hand2")
        self._al_toggle_btn.pack(side=tk.RIGHT)

        # 实时统计
        self._rp_stats_lbl = tk.Label(
            parent,
            text=("已参与红包: 0 · 红包中奖: 0 · "
                  "已参与天选: 0 · 天选中奖: 0 · "
                  "待抢: 0 · 运行: 0"),
            fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL,
            anchor=tk.W, wraplength=700, justify=tk.LEFT)
        self._rp_stats_lbl.pack(fill=tk.X, padx=16, pady=(8, 2))

        # 中奖历史
        hist_header = tk.Frame(parent, bg=BG_MAIN)
        hist_header.pack(fill=tk.X, padx=16, pady=(8, 2))
        tk.Label(hist_header, text="中奖历史",
                 fg=WARN, bg=BG_MAIN,
                 font=FONT_HEAD).pack(side=tk.LEFT)
        self._rp_hist_count_lbl = tk.Label(
            hist_header, text="", fg=FG_DIM, bg=BG_MAIN,
            font=FONT_TINY)
        self._rp_hist_count_lbl.pack(side=tk.LEFT, padx=(10, 0))

        tk.Button(hist_header, text="刷新历史",
                  command=self._refresh_hist_manual,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_TINY, relief=tk.FLAT, bd=0,
                  padx=8, pady=2, cursor="hand2").pack(
            side=tk.RIGHT)
        tk.Button(hist_header, text="打开文件",
                  command=self._open_winners_file,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_TINY, relief=tk.FLAT, bd=0,
                  padx=8, pady=2, cursor="hand2").pack(
            side=tk.RIGHT, padx=(0, 6))

        win_wrap = tk.Frame(parent, bg=BG_INPUT,
                             highlightthickness=1,
                             highlightbackground=BG_BORDER)
        win_wrap.pack(fill=tk.BOTH, expand=True,
                      padx=16, pady=(0, 12))
        win_wrap.grid_rowconfigure(0, weight=1)
        win_wrap.grid_columnconfigure(0, weight=1)

        self._rp_win_text = tk.Text(
            win_wrap, bg=BG_INPUT, fg=FG_SUB,
            font=FONT_MONO, wrap=tk.WORD,
            state=tk.DISABLED, relief=tk.FLAT, bd=0,
            padx=8, pady=6, height=18)
        self._rp_win_text.grid(row=0, column=0, sticky="nsew")
        hist_sb = tk.Scrollbar(
            win_wrap, orient=tk.VERTICAL,
            command=self._rp_win_text.yview,
            bg=BG_PANEL, troughcolor=BG_PANEL,
            activebackground=BG_BORDER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        hist_sb.grid(row=0, column=1, sticky="ns")
        self._rp_win_text.configure(yscrollcommand=hist_sb.set)
        self._rp_win_text.tag_config("win", foreground=WARN)
        self._rp_win_text.tag_config("lose", foreground=FG_SUB)
        self._rp_win_text.tag_config("err", foreground=BTN_DANGER)

        # 绑定回调
        red_packet_manager.on_status_update = \
            self._on_rp_status_change
        red_packet_manager.on_log = self._on_rp_log
        red_packet_manager.on_stats_update = \
            self._on_rp_stats_change
        red_packet_manager.on_anchor_status_update = \
            self._on_anchor_status_change

        # ★ 先尝试自动启动（配置为开启但当前未运行）
        try:
            if (not red_packet_manager.is_enabled() and
                    red_packet_manager.is_pref_enabled()):
                red_packet_manager.auto_start_if_preferred()
        except Exception:
            pass

        # ★ 再显示最终状态
        self._on_rp_status_change()
        self._on_anchor_status_change()
        self._on_rp_stats_change(
            red_packet_manager.get_stats())

    # ---------- 日志窗口 ----------
    def _open_rp_log_window(self):
        if self.destroyed:
            return
        try:
            if self._rp_log_window and \
                    not self._rp_log_window.destroyed:
                try:
                    self._rp_log_window.win.lift()
                    self._rp_log_window.win.focus_set()
                except Exception:
                    pass
                return
        except Exception:
            pass
        try:
            self._rp_log_window = RpLogWindow(self.win)
        except Exception as e:
            log_err(f"打开日志窗口失败: {e}")

    # ---------- AI 自动回复 ----------
    def _refresh_ai_status(self):
        try:
            from ai_reply import load_config
            cfg = load_config()
            enabled = bool(cfg.get("enabled"))
            running = False
            try:
                from ai_reply import ai_reply_manager
                running = ai_reply_manager.is_enabled()
            except Exception:
                pass
            targets = cfg.get("target_rooms") or []
            tgt_text = (f" · 目标 {len(targets)} 间"
                        if targets else " · 全房间")
            if running:
                text, color = f"运行中{tgt_text}", ACCENT
            elif enabled:
                text, color = (f"已配置，未启动（检查 api_key / 账号）"
                               f"{tgt_text}"), WARN
            else:
                text, color = "未开启", FG_SUB
        except Exception:
            text, color = "读取失败", BTN_DANGER
        try:
            if (hasattr(self, "_ai_status_lbl")
                    and self._ai_status_lbl.winfo_exists()):
                self._ai_status_lbl.config(text=text, fg=color)
        except Exception:
            pass

    def _open_ai_config(self):
        if self.destroyed:
            return
        try:
            from .ai_config_dialog import AIConfigDialog
        except Exception as e:
            self._safe_msgbox("showerror", "错误", f"无法加载: {e}")
            return
        try:
            AIConfigDialog(self.win,
                           on_saved=self._refresh_ai_status)
        except Exception as e:
            log_err(f"打开 AI 配置失败: {e}")
            self._safe_msgbox("showerror", "错误", f"{e}")

    # ---------- 中奖历史手动刷新 ----------
    def _refresh_hist_manual(self):
        try:
            from red_packet import red_packet_manager
            self._on_rp_stats_change(
                red_packet_manager.get_stats())
        except Exception:
            pass

    def _open_winners_file(self):
        try:
            from pathlib import Path as _P
            import subprocess
            import sys

            try:
                from red_packet import _WINNERS_FILE as _WF
                p = _WF
            except Exception:
                p = _P("rooms") / "red_packet_winners.txt"

            if not p.exists():
                self._safe_msgbox(
                    "showinfo", "提示",
                    "中奖记录文件不存在\n（还没中过奖？）")
                return

            if sys.platform.startswith("win"):
                os_startfile = getattr(
                    __import__("os"), "startfile", None)
                if os_startfile:
                    os_startfile(str(p))
                    return
            subprocess.Popen(["notepad", str(p)])
        except Exception as e:
            log_err(f"打开中奖文件失败: {e}")

    # ---------- 去重统计 ----------
    def _show_dedup_stats(self):
        try:
            from red_packet import red_packet_manager
            s = red_packet_manager.get_dedup_stats()
            text = (
                f"【去重计数】\n"
                f"  已尝试红包 : {s.get('seen_rp', 0)}\n"
                f"  已尝试天选 : {s.get('seen_anchor', 0)}\n"
                f"  已处理开奖 : 红包 "
                f"{s.get('winner_rp', 0)} / "
                f"天选 {s.get('winner_anchor', 0)}\n"
                f"  开奖监控中 : "
                f"{s.get('winner_watch_tasks', 0)}\n"
                f"  待发礼物 : "
                f"{s.get('pending_gifts', 0)}"
            )
            self._safe_msgbox("showinfo", "去重状态", text)
        except Exception as e:
            self._safe_msgbox("showerror", "错误", str(e))

    # ---------- 红包开关 ----------
    def _toggle_red_packet(self):
        from red_packet import red_packet_manager
        if red_packet_manager.is_enabled():
            red_packet_manager.stop()
        else:
            ok = red_packet_manager.start()
            if not ok:
                try:
                    if not account.has_login():
                        self._safe_msgbox(
                            "showwarning", "提示",
                            "请先登录账号后再开启")
                    else:
                        self._safe_msgbox(
                            "showwarning", "提示",
                            "开启失败，请查看日志")
                except Exception:
                    pass
        self._on_rp_status_change()

    def _on_rp_status_change(self):
        if self.destroyed:
            return
        try:
            from red_packet import red_packet_manager
            enabled = red_packet_manager.is_enabled()
            pref = red_packet_manager.is_pref_enabled()
        except Exception:
            enabled = False
            pref = False

        def _apply():
            try:
                if not self._rp_toggle_btn.winfo_exists():
                    return
                if enabled:
                    self._rp_toggle_btn.config(
                        text="关闭", bg=BTN_DANGER, fg="#ffffff",
                        activebackground=BTN_DANGER_HOVER,
                        activeforeground="#ffffff")
                    self._rp_status_lbl.config(
                        text="运行中", fg=ACCENT)
                elif pref:
                    self._rp_toggle_btn.config(
                        text="启动", bg=BTN_PRIMARY, fg="#0f1a20",
                        activebackground=BTN_PRIMARY_HOVER,
                        activeforeground="#ffffff")
                    self._rp_status_lbl.config(
                        text="已开启，等待登录", fg=WARN)
                else:
                    self._rp_toggle_btn.config(
                        text="开启", bg=BTN_PRIMARY, fg="#0f1a20",
                        activebackground=BTN_PRIMARY_HOVER,
                        activeforeground="#ffffff")
                    self._rp_status_lbl.config(
                        text="未开启", fg=FG_SUB)
            except Exception:
                pass

        try:
            _apply()
        except Exception:
            self._safe_after(0, _apply)

    def _toggle_anchor_lot(self):
        from red_packet import red_packet_manager
        cur = red_packet_manager.is_anchor_enabled()
        red_packet_manager.set_anchor_enabled(not cur)
        self._on_anchor_status_change()

    def _on_anchor_status_change(self):
        if self.destroyed:
            return
        try:
            from red_packet import red_packet_manager
            enabled = red_packet_manager.is_anchor_enabled()
        except Exception:
            enabled = False

        def _apply():
            try:
                if not self._al_toggle_btn.winfo_exists():
                    return
                if enabled:
                    self._al_toggle_btn.config(
                        text="关闭", bg=BTN_DANGER, fg="#ffffff",
                        activebackground=BTN_DANGER_HOVER,
                        activeforeground="#ffffff")
                    self._al_status_lbl.config(
                        text="已开启", fg=ACCENT)
                else:
                    self._al_toggle_btn.config(
                        text="开启", bg=BTN_PRIMARY, fg="#0f1a20",
                        activebackground=BTN_PRIMARY_HOVER,
                        activeforeground="#ffffff")
                    self._al_status_lbl.config(
                        text="已关闭", fg=FG_SUB)
            except Exception:
                pass

        try:
            _apply()
        except Exception:
            self._safe_after(0, _apply)

    # ---------- 实时统计 + 中奖历史 ----------
    def _on_rp_stats_change(self, stats):
        if self.destroyed:
            return

        try:
            from red_packet import red_packet_manager
            joined = int(stats.get("joined", 0) or 0)
            won = int(stats.get("won", 0) or 0)
            anchor_joined = int(
                stats.get("anchor_joined", 0) or 0)
            anchor_won = int(stats.get("anchor_won", 0) or 0)
            pending = red_packet_manager.get_pending_count()
            running = red_packet_manager.get_running_count()
        except Exception:
            joined = won = pending = running = 0
            anchor_joined = anchor_won = 0

        records_lines = []
        total_lines = 0
        read_error = ""
        try:
            from red_packet import _WINNERS_FILE as _WF
            winners_file = _WF
        except Exception:
            from pathlib import Path as _P
            winners_file = _P("rooms") / "red_packet_winners.txt"

        try:
            if winners_file and winners_file.exists():
                text = winners_file.read_text(
                    encoding="utf-8", errors="replace")
                all_lines = [ln.rstrip()
                             for ln in text.splitlines()
                             if ln.strip()]
                total_lines = len(all_lines)
                records_lines = all_lines[-200:]
        except Exception as e:
            read_error = f"读取失败: {e}"
            log_err(f"[UI] 读取中奖历史失败: {e}")

        def _apply():
            try:
                if self._rp_stats_lbl.winfo_exists():
                    text = (
                        f"已参与红包: {joined} · "
                        f"红包中奖: {won} · "
                        f"已参与天选: {anchor_joined} · "
                        f"天选中奖: {anchor_won} · "
                        f"待抢: {pending} · 运行: {running}")
                    self._rp_stats_lbl.config(
                        text=text,
                        fg=(WARN
                            if (won > 0 or anchor_won > 0)
                            else FG_SUB))

                if (hasattr(self, "_rp_hist_count_lbl")
                        and self._rp_hist_count_lbl.winfo_exists()):
                    if read_error:
                        self._rp_hist_count_lbl.config(
                            text=read_error, fg=BTN_DANGER)
                    else:
                        shown = len(records_lines)
                        self._rp_hist_count_lbl.config(
                            text=(f"显示最近 {shown} / "
                                  f"共 {total_lines} 条"),
                            fg=FG_DIM)

                if not (hasattr(self, "_rp_win_text")
                        and self._rp_win_text.winfo_exists()):
                    return

                self._rp_win_text.configure(state=tk.NORMAL)
                self._rp_win_text.delete("1.0", tk.END)

                if read_error:
                    self._rp_win_text.insert(
                        tk.END, f"{read_error}\n", "err")
                elif not records_lines:
                    self._rp_win_text.insert(
                        tk.END,
                        "暂无开奖记录\n"
                        "（抢到红包/天选并在开奖后才会出现在这里）\n",
                        "lose")
                else:
                    for line in records_lines:
                        tag = ("win" if ":中奖:" in line
                               else "lose")
                        self._rp_win_text.insert(
                            tk.END, line + "\n", tag)
                self._rp_win_text.see(tk.END)
                self._rp_win_text.configure(state=tk.DISABLED)
            except tk.TclError:
                pass
            except Exception as e:
                log_err(f"[UI] 更新中奖历史异常: {e}")

        self._safe_after(0, _apply)

    # ---------- 日志转发 ----------
    def _on_rp_log(self, level, msg):
        if self.destroyed:
            return
        try:
            w = self._rp_log_window
            if w is not None and not w.destroyed:
                w.append(level, msg)
        except Exception:
            pass

    # ---------- 底部按钮 ----------
    def _build_bottom_bar(self):
        bottom = tk.Frame(self.win, bg=BG_MAIN)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=20,
                    pady=(4, 18))

        tk.Button(bottom, text="添加账号",
                  command=self._add_account,
                  bg=BTN_PRIMARY, fg="#0f1a20",
                  activebackground=BTN_PRIMARY_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, padx=18,
                  pady=6, cursor="hand2", bd=0).pack(
            side=tk.LEFT, padx=(0, 6))
        tk.Button(bottom, text="重新登录",
                  command=self._relogin,
                  bg=BTN_INFO, fg="#ffffff",
                  activebackground=BTN_INFO_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, padx=18,
                  pady=6, cursor="hand2", bd=0).pack(
            side=tk.LEFT, padx=6)
        tk.Button(bottom, text="关闭", command=self._close,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, padx=18,
                  pady=6, cursor="hand2", bd=0).pack(
            side=tk.RIGHT)
        tk.Button(bottom, text="退出登录",
                  command=self._logout_current,
                  bg=BTN_DANGER, fg="#ffffff",
                  activebackground=BTN_DANGER_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, padx=18,
                  pady=6, cursor="hand2", bd=0).pack(
            side=tk.RIGHT, padx=(6, 6))

    # ---------- 头像加载 ----------
    def _load_avatar(self, url, label, size):
        if not url:
            return
        key = (url, size)
        if key in self._photos:
            try:
                if label.winfo_exists():
                    label.config(image=self._photos[key], text="")
            except Exception:
                pass
            return
        if key in self._pending:
            return
        self._pending.add(key)

        def _do():
            try:
                img = avatar_cache.load_image(url)
                if img is None:
                    return
                resized = img.resize((size, size), Image.LANCZOS)

                def _make_and_apply():
                    if self.destroyed:
                        return
                    try:
                        if not self.win.winfo_exists():
                            return
                        if not label.winfo_exists():
                            return
                        photo = ImageTk.PhotoImage(
                            resized, master=self.win)
                        self._photos[key] = photo
                        label.config(image=photo, text="")
                    except Exception:
                        pass
                self._safe_after(0, _make_and_apply)
            except Exception as e:
                log(f"账号头像加载失败: {e}", "WARN", show=False)
            finally:
                self._pending.discard(key)

        threading.Thread(target=_do, daemon=True).start()

    # ---------- 账号列表刷新 ----------
    def _refresh(self):
        if self.destroyed:
            return
        for w in self.current_frame.winfo_children():
            w.destroy()
        for w in self.list_inner.winfo_children():
            w.destroy()

        if account.account_info.get("is_login"):
            row = tk.Frame(self.current_frame, bg=BG_CARD)
            row.pack(fill=tk.X, padx=14, pady=14)

            av = tk.Label(row, bg=BG_CARD, width=64, height=64,
                          text="", relief=tk.FLAT, bd=0)
            av.pack(side=tk.LEFT)
            self._load_avatar(
                account.account_info.get("face", ""), av, 64)

            info = tk.Frame(row, bg=BG_CARD)
            info.pack(side=tk.LEFT, padx=14, fill=tk.X,
                      expand=True)

            tk.Label(info, text="当前账号", fg=ACCENT,
                     bg=BG_CARD, font=FONT_SMALL).pack(anchor=tk.W)
            tk.Label(info,
                     text=account.account_info.get("uname", ""),
                     fg=FG_MAIN, bg=BG_CARD,
                     font=("Microsoft YaHei UI", 13,
                           "bold")).pack(anchor=tk.W)
            coin = account.account_info.get('coin', 0)
            bcoin = account.account_info.get('bcoin', 0)
            sub = (f"UID {account.account_info.get('mid')}  ·  "
                   f"Lv{account.account_info.get('level', 0)}  ·  "
                   f"硬币 {coin}  ·  B币 {bcoin}")
            tk.Label(info, text=sub, fg=FG_SUB, bg=BG_CARD,
                     font=FONT_SMALL).pack(anchor=tk.W,
                                            pady=(2, 0))
            if account.account_info.get("vip_status"):
                tk.Label(info,
                         text=account.account_info.get(
                             "vip_label", ""),
                         fg="#ff69b4", bg=BG_CARD,
                         font=FONT_SMALL).pack(anchor=tk.W)
        else:
            tk.Label(self.current_frame, text="当前未登录",
                     fg=FG_SUB, bg=BG_CARD,
                     font=FONT_BODY).pack(pady=36)

        data = account.load_accounts()
        accounts = data.get("accounts", {})
        current = data.get("current")
        if not accounts:
            tk.Label(self.list_inner, text="暂无保存的账号",
                     fg=FG_SUB, bg=BG_PANEL,
                     font=FONT_BODY).pack(pady=36)
            return

        for mid, acc in accounts.items():
            self._build_account_row(mid, acc, mid == current)

    def _build_account_row(self, mid, acc, is_cur):
        bg = BG_CARD if is_cur else BG_PANEL
        row = tk.Frame(self.list_inner, bg=bg)
        row.pack(fill=tk.X, pady=2, padx=4)

        av = tk.Label(row, bg=bg, width=40, height=40,
                      text="", relief=tk.FLAT, bd=0)
        av.pack(side=tk.LEFT, padx=12, pady=10)
        self._load_avatar(acc.get("face", ""), av, 40)

        info = tk.Frame(row, bg=bg)
        info.pack(side=tk.LEFT, fill=tk.X, expand=True)

        prefix = "● " if is_cur else ""
        color = ACCENT if is_cur else FG_MAIN
        tk.Label(info,
                 text=prefix + acc.get("uname", f"UID {mid}"),
                 fg=color, bg=bg,
                 font=("Microsoft YaHei UI", 11,
                       "bold" if is_cur else "normal"),
                 anchor=tk.W).pack(anchor=tk.W)
        tk.Label(info, text=f"UID {mid}", fg=FG_SUB, bg=bg,
                 font=FONT_SMALL,
                 anchor=tk.W).pack(anchor=tk.W)

        btns = tk.Frame(row, bg=bg)
        btns.pack(side=tk.RIGHT, padx=12)
        if not is_cur:
            tk.Button(btns, text="切换",
                      command=lambda m=mid: self._switch(m),
                      bg=BTN_INFO, fg="#ffffff",
                      activebackground=BTN_INFO_HOVER,
                      activeforeground="#ffffff",
                      font=FONT_SMALL, relief=tk.FLAT,
                      padx=14, pady=4, cursor="hand2",
                      bd=0).pack()
        else:
            tk.Label(btns, text="使用中", fg=ACCENT, bg=bg,
                     font=FONT_SMALL).pack()

    # ---------- 粉丝团灯牌 ----------
    def _on_medal_search_changed(self, *args):
        if self.destroyed:
            return
        if self._medal_search_after_id:
            try:
                self.win.after_cancel(
                    self._medal_search_after_id)
            except Exception:
                pass
        self._medal_search_after_id = self._safe_after(
            250, self._render_medal_list)

    def _set_medal_status(self, text, color=FG_SUB):
        if self.destroyed:
            return
        if self._medal_status_lbl and \
                self._medal_status_lbl.winfo_exists():
            try:
                self._medal_status_lbl.config(text=text, fg=color)
            except Exception:
                pass

    def _load_medals(self, force=False):
        if self.destroyed:
            return
        if not api_get_all_medals:
            self._set_medal_status(
                "auth 模块未提供勋章接口", BTN_DANGER)
            return
        if not account.has_login():
            self._set_medal_status(
                "请先登录后再选择灯牌", BTN_WARN)
            self._medal_last_kw = None
            self._render_medal_list(force=True)
            return

        if not force and _MEDAL_CACHE["loaded"]:
            self._medal_items = _MEDAL_CACHE["items"] or []
            for m in self._medal_items:
                if "_search_key" not in m:
                    try:
                        name = (m.get("target_name")
                                or m.get("uname") or "").lower()
                        medal_name = (m.get("medal_name")
                                      or "").lower()
                        m["_search_key"] = name + " " + medal_name
                    except Exception:
                        m["_search_key"] = ""
            self._medal_last_kw = None
            self._render_medal_list(force=True)
            self._set_medal_status(
                f"共 {len(self._medal_items)} 枚勋章（已缓存）",
                ACCENT)
            return

        if _MEDAL_CACHE["loading"]:
            self._set_medal_status("正在加载中...", BTN_WARN)
            return

        _MEDAL_CACHE["loading"] = True
        self._set_medal_status("正在加载勋章列表...", BTN_WARN)

        def _worker():
            loop = asyncio.new_event_loop()
            try:
                result = loop.run_until_complete(
                    api_get_all_medals())
            except Exception as e:
                result = {"ok": False, "msg": str(e),
                          "items": []}
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

            _MEDAL_CACHE["loading"] = False
            if result.get("ok"):
                _MEDAL_CACHE["items"] = (
                    result.get("items", []) or [])
                _MEDAL_CACHE["loaded"] = True

            self._safe_after(
                0, lambda: self._on_medals_loaded(result))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_medals_loaded(self, result):
        if self.destroyed:
            return
        if not self._safe_exists():
            return
        if not result.get("ok"):
            self._set_medal_status(
                f"加载失败: {result.get('msg', '')}",
                BTN_DANGER)
            self._medal_items = []
            self._medal_last_kw = None
            self._render_medal_list(force=True)
            return
        self._medal_items = result.get("items", []) or []
        for m in self._medal_items:
            try:
                name = (m.get("target_name")
                        or m.get("uname") or "").lower()
                medal_name = (m.get("medal_name") or "").lower()
                m["_search_key"] = name + " " + medal_name
            except Exception:
                m["_search_key"] = ""
        self._medal_last_kw = None
        self._render_medal_list(force=True)
        self._set_medal_status(
            f"共 {len(self._medal_items)} 枚勋章", ACCENT)

    def _render_medal_list(self, force=False):
        self._medal_search_after_id = None

        if self.destroyed:
            return
        if not self._medal_list_inner or \
                not self._medal_list_inner.winfo_exists():
            return

        try:
            kw = (self._medal_search_var.get()
                  or "").strip().lower()
        except Exception:
            kw = ""

        if not force and kw == self._medal_last_kw:
            if self._medal_list_inner.winfo_children():
                return

        self._medal_last_kw = kw

        for w in self._medal_list_inner.winfo_children():
            w.destroy()

        if not account.has_login():
            tk.Label(self._medal_list_inner,
                     text="请先登录账号",
                     fg=FG_SUB, bg=BG_PANEL,
                     font=FONT_BODY).pack(pady=40)
            return

        if not self._medal_items:
            tk.Label(self._medal_list_inner,
                     text="暂无粉丝团灯牌\n"
                          "（在此房间送过礼物的 UP 主"
                          "会出现在这里）",
                     fg=FG_SUB, bg=BG_PANEL,
                     font=FONT_BODY,
                     justify=tk.CENTER).pack(pady=40)
            return

        matched = []
        for m in self._medal_items:
            if kw:
                key = m.get("_search_key")
                if key is None:
                    name = (m.get("target_name")
                            or m.get("uname") or "").lower()
                    medal_name = (m.get("medal_name")
                                  or "").lower()
                    key = name + " " + medal_name
                    m["_search_key"] = key
                if kw not in key:
                    continue
            matched.append(m)

        total = len(matched)

        if total == 0:
            tk.Label(self._medal_list_inner,
                     text=f"没有匹配「{kw}」的勋章",
                     fg=FG_SUB, bg=BG_PANEL,
                     font=FONT_BODY).pack(pady=40)
            return

        show_list = matched[:self._medal_max_render]
        for m in show_list:
            self._build_medal_row(m)

        if total > self._medal_max_render:
            tk.Label(
                self._medal_list_inner,
                text=(f"…… 还有 "
                      f"{total - self._medal_max_render} 枚"
                      f"（共 {total} 枚），请细化关键词"),
                fg=FG_DIM, bg=BG_PANEL, font=FONT_SMALL,
                pady=8).pack(fill=tk.X)

        if kw:
            tip = f"匹配 {total} / {len(self._medal_items)} 枚"
            if total > self._medal_max_render:
                tip += f"（显示前 {self._medal_max_render}）"
            self._set_medal_status(tip, ACCENT)

    def _build_medal_row(self, m):
        row_idx = len(
            self._medal_list_inner.winfo_children())
        bg = BG_CARD if row_idx % 2 == 0 else BG_PANEL

        row = tk.Frame(self._medal_list_inner, bg=bg)
        row.pack(fill=tk.X, padx=2, pady=1)

        border = _int_to_hex(m.get("medal_color_border", 0))
        start = _int_to_hex(m.get("medal_color_start", 0))

        badge_wrap = tk.Frame(row, bg=bg, width=130, height=38)
        badge_wrap.pack(side=tk.LEFT, padx=10, pady=6)
        badge_wrap.pack_propagate(False)

        badge = tk.Frame(badge_wrap, bg=border)
        badge.pack(fill=tk.BOTH, expand=True)

        fg = _pick_text_color(start)
        tk.Label(
            badge,
            text=f"{m.get('medal_name', '?')} "
                 f"{m.get('level', 0)}",
            fg=fg, bg=start, font=FONT_SMALL,
            anchor=tk.CENTER
        ).pack(fill=tk.BOTH, expand=True, padx=2, pady=2)

        info_col = tk.Frame(row, bg=bg)
        info_col.pack(side=tk.LEFT, fill=tk.X, expand=True,
                      padx=(6, 8))

        uname = m.get("target_name") or m.get("uname") or "?"
        tk.Label(info_col, text=uname, fg=FG_MAIN, bg=bg,
                 font=FONT_BODY, anchor=tk.W).pack(fill=tk.X)

        intimacy = m.get("intimacy", 0) or 0
        next_int = m.get("next_intimacy", 0) or 0
        feed = m.get("today_feed", 0) or 0
        day_limit = m.get("day_limit", 0) or 0
        room_id = m.get("roomid", 0) or 0

        parts = [f"亲密度 {intimacy}"]
        if next_int:
            parts.append(f"/ {next_int}")
        if day_limit:
            parts.append(f"  今日 {feed}/{day_limit}")
        if room_id:
            parts.append(f"  房间 {room_id}")
        tk.Label(info_col, text="".join(parts),
                 fg=FG_SUB, bg=bg,
                 font=FONT_TINY,
                 anchor=tk.W).pack(fill=tk.X, pady=(2, 0))

        right = tk.Frame(row, bg=bg)
        right.pack(side=tk.RIGHT, padx=(0, 10))

        lit = m.get("is_lighted", 0)
        lit_text = "已点亮" if lit else "未点亮"
        lit_color = ACCENT if lit else FG_SUB
        tk.Label(right, text=lit_text, fg=lit_color, bg=bg,
                 font=FONT_TINY).pack(side=tk.LEFT, padx=(0, 8))

        medal_id = m.get("medal_id", 0)
        btn = tk.Button(
            right, text="佩戴",
            bg=BTN_INFO, fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=12, pady=3, cursor="hand2")
        btn.config(command=lambda mid=medal_id, b=btn:
                   self._wear_medal(mid, b))
        btn.pack(side=tk.LEFT)

    def _wear_medal(self, medal_id, btn):
        if self.destroyed:
            return
        if not api_wear_medal or not medal_id:
            return
        try:
            if btn.winfo_exists():
                btn.config(state=tk.DISABLED, text="佩戴中...")
        except Exception:
            pass
        self._set_medal_status(
            f"正在佩戴勋章 {medal_id}...", BTN_WARN)

        def _worker():
            loop = asyncio.new_event_loop()
            try:
                result = loop.run_until_complete(
                    api_wear_medal(medal_id))
            except Exception as e:
                result = {"ok": False, "msg": str(e)}
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
            self._safe_after(
                0, lambda: self._on_wear_done(result, btn))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_wear_done(self, result, btn):
        if self.destroyed:
            return
        if not self._safe_exists():
            return
        if result.get("ok"):
            self._set_medal_status(
                f"佩戴成功: {result.get('msg', '')}", ACCENT)
            try:
                if btn.winfo_exists():
                    btn.config(state=tk.NORMAL, text="已佩戴",
                                bg=BTN_NEUTRAL)
            except Exception:
                pass
        else:
            self._set_medal_status(
                f"佩戴失败: {result.get('msg', '')}",
                BTN_DANGER)
            try:
                if btn.winfo_exists():
                    btn.config(state=tk.NORMAL, text="佩戴",
                                bg=BTN_INFO)
            except Exception:
                pass

    # ---------- 底部按钮回调 ----------
    def _add_account(self):
        cb = None
        try:
            cb = self.callbacks.get("login")
        except Exception:
            pass
        self._close()
        if cb:
            try:
                cb()
            except Exception as e:
                log_err(f"添加账号回调异常: {e}")

    def _relogin(self):
        cb = None
        try:
            cb = self.callbacks.get("login")
        except Exception:
            pass
        self._close()
        if cb:
            try:
                cb()
            except Exception as e:
                log_err(f"重新登录回调异常: {e}")

    def _switch(self, mid):
        cb = None
        try:
            cb = self.callbacks.get("switch")
        except Exception:
            pass
        self._close()
        if cb:
            try:
                cb(mid)
            except Exception as e:
                log_err(f"切换账号回调异常: {e}")

    def _logout_current(self):
        if self.destroyed:
            return
        if not account.account_info.get("is_login"):
            self._safe_msgbox("showinfo", "提示", "当前未登录")
            return
        cur_mid = str(account.UID)
        data = account.load_accounts()
        acc = data["accounts"].get(cur_mid, {})
        uname = (acc.get("uname")
                 or account.account_info.get("uname")
                 or f"UID {cur_mid}")
        ok = self._safe_msgbox(
            "askyesno", "退出登录",
            f"确定退出账号 {uname}？\n\n"
            f"该账号将从列表移除，Token 会失效。",
            default=False)
        if not ok:
            return
        cb = None
        try:
            cb = self.callbacks.get("logout")
        except Exception:
            pass
        if not cb:
            self._safe_msgbox(
                "showerror", "错误",
                "程序未注入 logout 回调。\n"
                "请检查 main.py 中 account_cb 的 "
                "AccountDialog callbacks 是否包含 'logout'。")
            return
        self._close()
        try:
            cb()
        except Exception as e:
            log_err(f"退出登录回调异常: {e}")