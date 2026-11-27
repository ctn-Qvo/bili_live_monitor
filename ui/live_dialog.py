# -*- coding: utf-8 -*-
"""直播画面对话框 Mixin"""
import threading
import tkinter as tk
from tkinter import ttk
import webbrowser

import live_player
from logger import log_err

from .constants import (
    BG_ROOT, BG_PANEL, BG_CARD, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, ACCENT, SUCCESS, WARN, DANGER, INFO,
    FONT_HEAD, FONT_SMALL, FONT_TOOLBAR_LBL,
    QUALITY_OPTIONS, PLATFORM_OPTIONS,
    PLAY_BTN_BG, PLAY_BTN_FG, PLAY_BTN_ACTIVE_BG,
    PLAY_BTN_ACTIVE_FG, PLAY_BTN_TEXT,
    STOP_BTN_BG, STOP_BTN_FG, STOP_BTN_ACTIVE_BG,
    STOP_BTN_ACTIVE_FG, STOP_BTN_TEXT,
)
from .helpers import widget_alive


class LiveDialogMixin:
    """依赖宿主提供: self.root, self.current_room,
       self._widget_alive, self._bind_mousewheel_recursive"""

    # ============================================================
    #  开关
    # ============================================================
    def _toggle_live_dialog(self):
        if self._live_dialog and self._live_dialog.winfo_exists():
            self._live_dialog.lift()
            self._live_dialog.focus_set()
            return
        self._prefetch_current_room_urls()
        self._open_live_dialog()

    def _prefetch_current_room_urls(self):
        room_id = self.current_room
        if not room_id:
            return
        qn = 10000
        platform_ = "web"
        if self._live_quality_var:
            qn = dict(QUALITY_OPTIONS).get(
                self._live_quality_var.get(), 10000)
        if self._live_platform_var:
            platform_ = dict(PLATFORM_OPTIONS).get(
                self._live_platform_var.get(), "web")
        try:
            live_player.url_provider.prefetch_async(
                room_id, qn=qn, platform_=platform_)
        except Exception:
            pass

    # ============================================================
    #  打开对话框
    # ============================================================
    def _open_live_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title(f"直播画面 · 房间 {self.current_room}")
        dlg.configure(bg=BG_ROOT)
        dlg.geometry("900x600")
        dlg.minsize(720, 460)
        dlg.transient(self.root)
        dlg.protocol("WM_DELETE_WINDOW",
                     self._on_live_dialog_close)

        bar = tk.Frame(dlg, bg=BG_PANEL)
        bar.pack(fill=tk.X, padx=8, pady=(8, 4))
        for col in range(10):
            bar.grid_columnconfigure(col, weight=0)
        bar.grid_columnconfigure(7, weight=1)

        self._live_room_lbl = tk.Label(
            bar, text=f"房间 {self.current_room}",
            fg=ACCENT, bg=BG_PANEL,
            font=("Microsoft YaHei UI", 11, "bold"))
        self._live_room_lbl.grid(
            row=0, column=0, padx=(6, 18), pady=6,
            sticky="w")

        tk.Label(bar, text="画质", fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_TOOLBAR_LBL).grid(
            row=0, column=1, padx=(0, 6), sticky="e")
        self._live_quality_var = tk.StringVar(
            value=QUALITY_OPTIONS[0][0])
        ttk.Combobox(
            bar, textvariable=self._live_quality_var,
            state="readonly",
            values=[n for n, _ in QUALITY_OPTIONS],
            width=7).grid(row=0, column=2, padx=(0, 14),
                           sticky="w")

        tk.Label(bar, text="协议", fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_TOOLBAR_LBL).grid(
            row=0, column=3, padx=(0, 6), sticky="e")
        self._live_platform_var = tk.StringVar(
            value=PLATFORM_OPTIONS[0][0])
        ttk.Combobox(
            bar, textvariable=self._live_platform_var,
            state="readonly",
            values=[n for n, _ in PLATFORM_OPTIONS],
            width=16).grid(row=0, column=4, padx=(0, 14),
                            sticky="w")

        tk.Label(bar, text="线路", fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_TOOLBAR_LBL).grid(
            row=0, column=5, padx=(0, 6), sticky="e")
        self._live_line_var = tk.StringVar(value="线路 1")
        self._live_line_combo = ttk.Combobox(
            bar, textvariable=self._live_line_var,
            state="readonly", values=["线路 1"], width=10)
        self._live_line_combo.grid(
            row=0, column=6, padx=(0, 14), sticky="w")
        self._live_line_combo.bind(
            "<<ComboboxSelected>>", self._on_line_selected)

        self._live_play_btn = tk.Button(
            bar, text=PLAY_BTN_TEXT,
            command=self._on_live_play_click,
            bg=PLAY_BTN_BG, fg=PLAY_BTN_FG,
            activebackground=PLAY_BTN_ACTIVE_BG,
            activeforeground=PLAY_BTN_ACTIVE_FG,
            font=FONT_HEAD, relief=tk.FLAT, bd=0,
            padx=16, pady=4, cursor="hand2")
        self._live_play_btn.grid(
            row=0, column=8, padx=(6, 6), sticky="e")

        tk.Button(bar, text="浏览器打开",
                  command=self._on_open_stream_in_browser,
                  bg=BG_CARD, fg=INFO,
                  activebackground=BG_HOVER,
                  activeforeground=INFO,
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=4, cursor="hand2").grid(
            row=0, column=9, padx=(0, 4), sticky="e")

        video_wrap = tk.Frame(dlg, bg="black",
                              highlightthickness=1,
                              highlightbackground=BORDER)
        video_wrap.pack(fill=tk.BOTH, expand=True,
                        padx=8, pady=(0, 4))
        self._live_canvas = tk.Canvas(
            video_wrap, bg="black",
            highlightthickness=0, bd=0)
        self._live_canvas.pack(fill=tk.BOTH, expand=True)

        self._live_status_lbl = tk.Label(
            dlg, text="正在获取线路信息...", fg=FG_SUB,
            bg=BG_ROOT, font=FONT_SMALL, anchor=tk.W)
        self._live_status_lbl.pack(
            fill=tk.X, padx=12, pady=(0, 8))

        self._live_dialog = dlg
        dlg.bind("<space>", self._on_live_space)
        dlg.focus_set()

        self._start_live_prefetch()

    def _start_live_prefetch(self):
        if not (self._live_dialog and
                self._live_dialog.winfo_exists()):
            return
        room_id = self.current_room
        if not room_id:
            self._set_live_status(
                "当前没有可播放的房间。", DANGER)
            return
        qn = dict(QUALITY_OPTIONS).get(
            self._live_quality_var.get(), 10000)
        platform_ = dict(PLATFORM_OPTIONS).get(
            self._live_platform_var.get(), "web")

        try:
            cached = live_player.url_provider.get_cached(
                room_id, qn=qn, platform_=platform_)
        except Exception:
            cached = None
        if cached and cached.get("urls"):
            self._populate_line_options(cached["urls"])
            self._live_last_url = cached["urls"][0]
            self._set_live_status(
                f"线路就绪 · 共 {len(cached['urls'])} 条"
                f"（缓存） · 点击「播放」开始", SUCCESS)
            return

        self._set_live_status("正在获取线路信息...", FG_SUB)

        def _on_done(info, err):
            if not (self._live_dialog and
                    self._live_dialog.winfo_exists()):
                return
            if err or not info:
                self._set_live_status(
                    f"获取线路失败：{err or '空结果'}",
                    DANGER)
                return
            urls = info.get("urls", [])
            if not urls:
                self._set_live_status(
                    "接口返回空线路列表", DANGER)
                return
            self._populate_line_options(urls)
            self._live_last_url = urls[0]
            fmt = info.get("format", "flv")
            self._set_live_status(
                f"线路就绪 · {fmt.upper()} · "
                f"共 {len(urls)} 条 · 点击「播放」开始",
                SUCCESS)

        try:
            live_player.url_provider.prefetch_async(
                room_id, qn=qn, platform_=platform_,
                on_done=_on_done)
        except Exception as e:
            self._set_live_status(f"预取失败：{e}", DANGER)

    def _on_live_space(self, _event=None):
        if not (self._live_dialog and
                self._live_dialog.winfo_exists()):
            return "break"
        self._on_live_play_click()
        return "break"

    def _populate_line_options(self, urls):
        if not widget_alive(self._live_line_combo):
            return
        self._live_line_urls = list(urls)
        names = [f"线路 {i + 1}" for i in range(len(urls))]
        try:
            self._live_line_combo.config(values=names)
            if names:
                self._live_line_var.set(names[0])
        except Exception:
            pass

    def _on_line_selected(self, _event=None):
        if not self._live_player or \
                not self._live_player.is_playing():
            return
        try:
            idx = self._live_line_combo.current()
            if idx < 0:
                return
            if idx == self._live_player.current_url_index:
                return
            self._live_player.switch_line(idx)
        except Exception as e:
            log_err(f"切换线路失败: {e}")

    def _on_live_dialog_close(self):
        self._stop_live_player()
        if self._live_dialog and \
                self._live_dialog.winfo_exists():
            try:
                self._live_dialog.destroy()
            except Exception:
                pass
        self._live_dialog = None
        self._live_canvas = None
        self._live_status_lbl = None
        self._live_play_btn = None
        self._live_room_lbl = None
        self._live_line_combo = None

    def _set_live_status(self, text, color=FG_SUB):
        if widget_alive(self._live_status_lbl):
            try:
                self._live_status_lbl.config(
                    text=text, fg=color)
            except Exception:
                pass

    def _stop_live_player(self):
        p = self._live_player
        self._live_player = None
        if self._render_after_id and self._live_canvas:
            try:
                self._live_canvas.after_cancel(
                    self._render_after_id)
            except Exception:
                pass
        self._render_after_id = None
        if p is not None:
            threading.Thread(target=p.stop, daemon=True,
                             name="player-stop").start()
        if widget_alive(self._live_play_btn):
            try:
                self._live_play_btn.config(
                    text=PLAY_BTN_TEXT, bg=PLAY_BTN_BG,
                    fg=PLAY_BTN_FG,
                    activebackground=PLAY_BTN_ACTIVE_BG,
                    activeforeground=PLAY_BTN_ACTIVE_FG,
                    state=tk.NORMAL)
            except Exception:
                pass
        if widget_alive(self._live_canvas):
            try:
                self._live_canvas.delete("all")
            except Exception:
                pass
        try:
            if self._live_dialog and \
                    self._live_dialog.winfo_exists():
                self._live_dialog.focus_set()
        except Exception:
            pass
        self._set_live_status("已停止。", FG_SUB)

    def _try_get_cached_urls(self, room_id, qn, platform_):
        try:
            return live_player.url_provider.get_cached(
                room_id, qn=qn, platform_=platform_)
        except Exception:
            return None

    def _on_live_play_click(self):
        if not (self._live_dialog and
                self._live_dialog.winfo_exists()):
            return
        if self._live_player is not None:
            self._stop_live_player()
            return
        qn = dict(QUALITY_OPTIONS).get(
            self._live_quality_var.get(), 10000)
        platform_ = dict(PLATFORM_OPTIONS).get(
            self._live_platform_var.get(), "web")
        room_id = self.current_room
        if not room_id:
            self._set_live_status(
                "当前没有可播放的房间。", DANGER)
            return
        cached = self._try_get_cached_urls(
            room_id, qn, platform_)
        if cached:
            self._set_live_status(
                "使用缓存开始播放...", SUCCESS)
            self._on_live_play_ready(cached)
            return
        self._set_live_status(
            f"正在获取直播流（房间 {room_id}, 画质 {qn}, "
            f"{platform_}）...", FG_SUB)
        if widget_alive(self._live_play_btn):
            try:
                self._live_play_btn.config(state=tk.DISABLED)
            except Exception:
                pass

        def _worker():
            try:
                info = live_player.url_provider.fetch_sync(
                    room_id, qn=qn, platform_=platform_)
                try:
                    self.root.after(
                        0,
                        lambda: self._on_live_play_ready(info))
                except Exception:
                    pass
            except Exception as e:
                err = str(e)
                try:
                    self.root.after(
                        0,
                        lambda: self._on_live_play_failed(err))
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    def _on_live_play_ready(self, info):
        if not (self._live_dialog and
                self._live_dialog.winfo_exists()):
            return
        if widget_alive(self._live_play_btn):
            try:
                self._live_play_btn.config(state=tk.NORMAL)
            except Exception:
                pass
        if not info:
            self._on_live_play_failed("未获取到 URL 信息")
            return
        urls = info.get("urls", [])
        if not urls:
            self._on_live_play_failed("接口返回空 URL 列表")
            return
        fmt = info.get("format", "flv")
        self._live_last_url = urls[0]
        try:
            self._live_player = live_player.PyAVPlayer(
                self._live_canvas)
            self._live_player.on_status = (
                lambda text, color="info":
                self._set_live_status(
                    text,
                    {"ok": SUCCESS, "warn": WARN,
                     "info": INFO}.get(color, FG_SUB)))
            self._live_player.on_error = (
                lambda msg: self._set_live_status(
                    f"错误: {msg}", DANGER))
            self._live_player.on_stream_ended = (
                lambda: self._set_live_status(
                    "直播流已结束", FG_SUB))
            self._live_player.play(urls)
            self._populate_line_options(urls)
            if widget_alive(self._live_play_btn):
                self._live_play_btn.config(
                    text=STOP_BTN_TEXT, bg=STOP_BTN_BG,
                    fg=STOP_BTN_FG,
                    activebackground=STOP_BTN_ACTIVE_BG,
                    activeforeground=STOP_BTN_ACTIVE_FG)
            self._set_live_status(
                f"正在播放：{fmt.upper()} · "
                f"共 {len(urls)} 条线路", SUCCESS)
            self._render_loop()
        except Exception as e:
            self._on_live_play_failed(
                f"启动播放器失败: {e}")

    def _on_live_play_failed(self, err):
        if widget_alive(self._live_play_btn):
            try:
                self._live_play_btn.config(
                    state=tk.NORMAL, text=PLAY_BTN_TEXT,
                    bg=PLAY_BTN_BG, fg=PLAY_BTN_FG,
                    activebackground=PLAY_BTN_ACTIVE_BG,
                    activeforeground=PLAY_BTN_ACTIVE_FG)
            except Exception:
                pass
        self._set_live_status(f"播放失败：{err}", DANGER)
        log_err(f"直播流播放失败: {err}")

    def _render_loop(self):
        if self._live_player is None:
            return
        if not widget_alive(self._live_canvas):
            self._stop_live_player()
            return
        try:
            playing = self._live_player.is_playing()
        except Exception:
            playing = False
        if not playing:
            self._stop_live_player()
            return
        try:
            self._live_player.update_canvas()
        except Exception:
            self._stop_live_player()
            return
        try:
            self._render_after_id = \
                self._live_canvas.after(
                    16, self._render_loop)
        except Exception:
            self._render_after_id = None

    def _on_open_stream_in_browser(self):
        u = self._live_last_url
        if not u:
            self._set_live_status(
                "还没有可用的流地址，请先点「播放」。", WARN)
            return
        try:
            webbrowser.open(u)
        except Exception as e:
            self._set_live_status(
                f"打开浏览器失败：{e}", DANGER)