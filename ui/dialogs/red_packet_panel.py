# -*- coding: utf-8 -*-
"""红包 / 天选自动参与面板（独立 Toplevel）+ 运行日志窗口

修复要点（本版）：
1. 日志等级颜色配置 bug（原代码判断 f"lvl_{level}" in LEVEL_COLORS 永远为 False，导致所有日志走 INFO 颜色）
2. _open_winners_file 补 import os，简化 startfile 逻辑
3. 面板自己轮询刷新统计（不依赖 red_packet 是否调用 on_stats_update）
4. 兼容 red_packet 缺少新接口的情况（get_stats / get_dedup_stats / get_pending_count / get_running_count / is_anchor_enabled 等按需降级）
5. 中奖文件读取兼容纯文本行格式
6. 关闭窗口时清理定时刷新，避免 after 泄漏
"""
import os
import time

import tkinter as tk

from logger import log_err

from .constants import (
    BG_MAIN, BG_PANEL, BG_CARD, BG_INPUT, BG_BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT, WARN,
    BTN_PRIMARY, BTN_PRIMARY_HOVER,
    BTN_DANGER, BTN_DANGER_HOVER,
    BTN_NEUTRAL, BTN_NEUTRAL_HOVER,
    BTN_INFO, BTN_INFO_HOVER, BTN_WARN,
    FONT_TITLE, FONT_HEAD, FONT_BODY, FONT_SMALL,
    FONT_TINY, FONT_BTN, FONT_MONO,
)
from .ttk_style import _center, _ensure_dialog_style
from .safe_mixin import _SafeToplevelMixin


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

        # ★ 关键修复：tag_config 只对 LEVEL_COLORS 中的 level 建 tag
        #    tag 名统一使用 "lvl_<LEVEL>"
        for level, color in self.LEVEL_COLORS.items():
            self.text.tag_config(f"lvl_{level}", foreground=color)
        # 兜底 tag（未知 level 使用）
        self.text.tag_config("lvl_INFO", foreground=self.LEVEL_COLORS["INFO"])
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

            # ★ 关键修复：level 是 "OK" / "INFO" / "ERR" 等，
            #    tag 名是 "lvl_OK" / "lvl_INFO" / "lvl_ERR"
            lv = str(level or "").strip()
            if lv not in self.LEVEL_COLORS:
                # 常见别名映射
                alias = {
                    "SUCCESS": "OK",
                    "ERROR": "ERR",
                    "WARNING": "WARN",
                    "FAIL": "ERR",
                }
                lv = alias.get(lv.upper(), "INFO")
            tag_lv = f"lvl_{lv}"

            self.text.insert(tk.END, f"[{ts}] ", "ts")
            self.text.insert(tk.END, f"[{lv}] ", (tag_lv,))
            if from_history:
                self.text.insert(tk.END, "(*) ", "auto")
            self.text.insert(tk.END, (msg or "") + "\n", (tag_lv,))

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
            try:
                self._pause_btn.config(text="继续", bg=BTN_WARN)
            except Exception:
                pass
        else:
            try:
                self._pause_btn.config(text="暂停", bg=BTN_INFO)
            except Exception:
                pass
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
            messagebox.showinfo("导出成功",
                                f"已保存到:\n{path}",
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
#  RedPacketPanel
# ============================================================
class RedPacketPanel(_SafeToplevelMixin):
    """红包 / 天选自动参与面板。"""

    def __init__(self, parent):
        self.destroyed = False
        self._rp_log_window = None
        self._refresh_after_id = None

        self.win = tk.Toplevel(parent)
        self.win.title("自动抢红包 / 天选")
        self.win.configure(bg=BG_MAIN)
        self.win.transient(parent)
        try:
            sh = self.win.winfo_screenheight()
            wh = min(800, max(560, sh - 140))
        except Exception:
            wh = 700
        _center(self.win, 760, wh)
        self.win.minsize(700, 500)

        _ensure_dialog_style()

        self._build_header()
        self._build_rp_section()
        self._build_al_section()
        self._build_stats_section()
        self._build_history_section()
        self._build_bottom_bar()

        self.win.protocol("WM_DELETE_WINDOW", self._close)

        # 绑定回调
        try:
            from red_packet import red_packet_manager
            red_packet_manager.on_status_update = \
                self._on_rp_status_change
            red_packet_manager.on_log = self._on_rp_log
            red_packet_manager.on_stats_update = \
                self._on_rp_stats_change
            red_packet_manager.on_anchor_status_update = \
                self._on_anchor_status_change

            if (not red_packet_manager.is_enabled() and
                    red_packet_manager.is_pref_enabled()):
                try:
                    red_packet_manager.auto_start_if_preferred()
                except Exception as e:
                    log_err(f"自动恢复红包失败: {e}")

            self._safe_after(50, self._refresh_all)

            # ★ 面板自己每 2 秒刷一次统计，不依赖 red_packet 的回调是否有效
            self._schedule_refresh()
        except Exception as e:
            log_err(f"RedPacketPanel 初始化失败: {e}")

    # ---------- 定时刷新 ----------
    def _schedule_refresh(self):
        if self.destroyed:
            return
        try:
            self._refresh_after_id = self.win.after(
                2000, self._periodic_refresh)
        except Exception:
            self._refresh_after_id = None

    def _periodic_refresh(self):
        self._refresh_after_id = None
        if self.destroyed:
            return
        try:
            self._refresh_all()
        except Exception as e:
            log_err(f"面板定时刷新异常: {e}")
        self._schedule_refresh()

    # ---------- Header ----------
    def _build_header(self):
        header = tk.Frame(self.win, bg=BG_MAIN)
        header.pack(fill=tk.X, padx=24, pady=(18, 4))
        tk.Label(header, text="自动抢红包 / 天选",
                 fg=ACCENT, bg=BG_MAIN,
                 font=FONT_TITLE).pack(anchor=tk.W)
        tk.Label(header,
                 text="实时API扫描 + WS开奖推送",
                 fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(anchor=tk.W, pady=(2, 0))

    # ---------- 红包开关 ----------
    def _build_rp_section(self):
        wrap = tk.Frame(self.win, bg=BG_CARD,
                        highlightthickness=1,
                        highlightbackground=BG_BORDER)
        wrap.pack(fill=tk.X, padx=20, pady=(10, 6))

        head = tk.Frame(wrap, bg=BG_CARD)
        head.pack(fill=tk.X, padx=14, pady=(10, 4))
        tk.Label(head, text="自动抢红包",
                 fg=ACCENT, bg=BG_CARD,
                 font=FONT_HEAD).pack(side=tk.LEFT)
        tk.Label(head, text="扫描 30s · worker 上限 600s",
                 fg=FG_DIM, bg=BG_CARD,
                 font=FONT_TINY).pack(side=tk.LEFT, padx=(12, 0))

        ctrl_row = tk.Frame(wrap, bg=BG_CARD)
        ctrl_row.pack(fill=tk.X, padx=14, pady=(0, 10))

        self._rp_status_lbl = tk.Label(
            ctrl_row, text="未开启", fg=FG_SUB, bg=BG_CARD,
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

        tk.Button(ctrl_row, text="📋 运行日志",
                  command=self._open_rp_log_window,
                  bg=BTN_INFO, fg="#ffffff",
                  activebackground=BTN_INFO_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=10, pady=4, cursor="hand2").pack(
            side=tk.RIGHT, padx=(0, 6))

    # ---------- 天选开关 ----------
    def _build_al_section(self):
        wrap = tk.Frame(self.win, bg=BG_CARD,
                        highlightthickness=1,
                        highlightbackground=BG_BORDER)
        wrap.pack(fill=tk.X, padx=20, pady=(0, 6))

        head = tk.Frame(wrap, bg=BG_CARD)
        head.pack(fill=tk.X, padx=14, pady=(10, 4))
        tk.Label(head, text="自动抢天选",
                 fg=ACCENT, bg=BG_CARD,
                 font=FONT_HEAD).pack(side=tk.LEFT)
        tk.Label(head, text="实时API检测 + WS推送参与",
                 fg=FG_DIM, bg=BG_CARD,
                 font=FONT_TINY).pack(side=tk.LEFT, padx=(12, 0))

        ctrl_row = tk.Frame(wrap, bg=BG_CARD)
        ctrl_row.pack(fill=tk.X, padx=14, pady=(0, 10))

        self._al_status_lbl = tk.Label(
            ctrl_row, text="已关闭", fg=FG_SUB, bg=BG_CARD,
            font=FONT_BODY, anchor=tk.W)
        self._al_status_lbl.pack(side=tk.LEFT)

        self._al_toggle_btn = tk.Button(
            ctrl_row, text="开启",
            command=self._toggle_anchor_lot,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=20, pady=4, cursor="hand2")
        self._al_toggle_btn.pack(side=tk.RIGHT)

    # ---------- 统计 ----------
    def _build_stats_section(self):
        self._rp_stats_lbl = tk.Label(
            self.win,
            text=("已参与红包: 0 · 红包中奖: 0 · "
                  "已参与天选: 0 · 天选中奖: 0 · "
                  "待抢: 0 · 运行: 0"),
            fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL,
            anchor=tk.W, wraplength=700, justify=tk.LEFT)
        self._rp_stats_lbl.pack(fill=tk.X, padx=20, pady=(4, 2))

    # ---------- 中奖历史 ----------
    def _build_history_section(self):
        hist_header = tk.Frame(self.win, bg=BG_MAIN)
        hist_header.pack(fill=tk.X, padx=20, pady=(6, 2))
        tk.Label(hist_header, text="中奖历史",
                 fg=WARN, bg=BG_MAIN,
                 font=FONT_HEAD).pack(side=tk.LEFT)
        self._rp_hist_count_lbl = tk.Label(
            hist_header, text="", fg=FG_DIM, bg=BG_MAIN,
            font=FONT_TINY)
        self._rp_hist_count_lbl.pack(side=tk.LEFT, padx=(10, 0))

        tk.Button(hist_header, text="刷新",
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

        win_wrap = tk.Frame(self.win, bg=BG_INPUT,
                            highlightthickness=1,
                            highlightbackground=BG_BORDER)
        win_wrap.pack(fill=tk.BOTH, expand=True,
                      padx=20, pady=(0, 12))
        win_wrap.grid_rowconfigure(0, weight=1)
        win_wrap.grid_columnconfigure(0, weight=1)

        self._rp_win_text = tk.Text(
            win_wrap, bg=BG_INPUT, fg=FG_SUB,
            font=FONT_MONO, wrap=tk.WORD,
            state=tk.DISABLED, relief=tk.FLAT, bd=0,
            padx=8, pady=6, height=14)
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

    # ---------- 底部 ----------
    def _build_bottom_bar(self):
        bottom = tk.Frame(self.win, bg=BG_MAIN)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=20,
                    pady=(4, 16))
        tk.Button(bottom, text="关闭", command=self._close,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, bd=0,
                  padx=18, pady=6, cursor="hand2").pack(
            side=tk.RIGHT)

    # ---------- 刷新 ----------
    def _refresh_all(self):
        if self.destroyed:
            return
        try:
            self._on_rp_status_change()
        except Exception:
            pass
        try:
            self._on_anchor_status_change()
        except Exception:
            pass
        try:
            from red_packet import red_packet_manager
            stats = red_packet_manager.get_stats() or {}
        except Exception:
            stats = {}
        try:
            self._on_rp_stats_change(stats)
        except Exception:
            pass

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

    # ---------- 历史刷新 ----------
    def _refresh_hist_manual(self):
        self._refresh_all()

    def _open_winners_file(self):
        try:
            from pathlib import Path as _P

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

            # Windows: os.startfile
            if hasattr(os, "startfile"):
                try:
                    os.startfile(str(p))
                    return
                except Exception:
                    pass

            # 兜底：用 notepad / xdg-open
            import subprocess
            import sys as _sys
            try:
                if _sys.platform.startswith("win"):
                    subprocess.Popen(["notepad", str(p)])
                elif _sys.platform == "darwin":
                    subprocess.Popen(["open", str(p)])
                else:
                    subprocess.Popen(["xdg-open", str(p)])
            except Exception as e:
                log_err(f"打开中奖文件失败: {e}")
        except Exception as e:
            log_err(f"打开中奖文件失败: {e}")

    # ---------- 去重统计 ----------
    def _show_dedup_stats(self):
        try:
            from red_packet import red_packet_manager
            if not hasattr(red_packet_manager, "get_dedup_stats"):
                self._safe_msgbox(
                    "showinfo", "提示",
                    "当前 red_packet 未提供 get_dedup_stats()")
                return
            s = red_packet_manager.get_dedup_stats() or {}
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
        try:
            from red_packet import red_packet_manager
        except Exception as e:
            self._safe_msgbox("showerror", "错误",
                              f"红包模块未加载: {e}")
            return

        if red_packet_manager.is_enabled():
            try:
                red_packet_manager.stop()
            except Exception as e:
                log_err(f"停止红包失败: {e}")
        else:
            import account
            ok = False
            try:
                ok = red_packet_manager.start()
            except Exception as e:
                log_err(f"启动红包失败: {e}")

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

    # ---------- 天选开关 ----------
    def _toggle_anchor_lot(self):
        try:
            from red_packet import red_packet_manager
        except Exception as e:
            self._safe_msgbox("showerror", "错误",
                              f"红包模块未加载: {e}")
            return

        if not hasattr(red_packet_manager, "is_anchor_enabled"):
            self._safe_msgbox(
                "showinfo", "提示",
                "当前 red_packet 未提供天选开关接口")
            return

        try:
            cur = red_packet_manager.is_anchor_enabled()
            red_packet_manager.set_anchor_enabled(not cur)
        except Exception as e:
            log_err(f"切换天选开关失败: {e}")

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

    # ---------- 统计 + 中奖历史 ----------
    def _on_rp_stats_change(self, stats):
        if self.destroyed:
            return

        stats = stats or {}

        try:
            joined = int(stats.get("joined", 0) or 0)
            won = int(stats.get("won", 0) or 0)
            anchor_joined = int(
                stats.get("anchor_joined", 0) or 0)
            anchor_won = int(stats.get("anchor_won", 0) or 0)
        except Exception:
            joined = won = 0
            anchor_joined = anchor_won = 0

        pending = 0
        running = 0
        try:
            from red_packet import red_packet_manager
            if hasattr(red_packet_manager, "get_pending_count"):
                pending = int(
                    red_packet_manager.get_pending_count() or 0)
            if hasattr(red_packet_manager, "get_running_count"):
                running = int(
                    red_packet_manager.get_running_count() or 0)
        except Exception:
            pass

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

    # ---------- 关闭 ----------
    def _close(self):
        if self.destroyed:
            return
        self.destroyed = True

        if self._refresh_after_id is not None:
            try:
                self.win.after_cancel(self._refresh_after_id)
            except Exception:
                pass
            self._refresh_after_id = None

        try:
            if self._rp_log_window:
                self._rp_log_window._close()
        except Exception:
            pass
        self._rp_log_window = None

        try:
            from red_packet import red_packet_manager
            red_packet_manager.on_status_update = None
            red_packet_manager.on_log = None
            red_packet_manager.on_stats_update = None
            red_packet_manager.on_anchor_status_update = None
        except Exception:
            pass

        try:
            self.win.destroy()
        except Exception:
            pass