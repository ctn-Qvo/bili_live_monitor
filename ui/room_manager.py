# -*- coding: utf-8 -*-
"""房间管理 Mixin"""
import tkinter as tk

from logger import log, log_err

from .constants import (
    BG_ROOT, BG_PANEL, BG_CARD, BG_INPUT, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT, DANGER,
    FONT_TITLE, FONT_HEAD, FONT_BODY, FONT_SMALL, FONT_TINY,
    LEFT_W,
)
from .helpers import widget_alive


class RoomManagerMixin:
    """依赖宿主提供: self.root, self.room_ids, self.rooms_state,
       self.current_room, self.add_room_cb, self.remove_room_cb,
       self._area_mgr, self._switch_room, self._widget_alive"""

    # ============================================================
    #  房间管理窗口
    # ============================================================
    def _open_room_manager(self):
        if self._room_mgr_window and \
                self._room_mgr_window.winfo_exists():
            self._room_mgr_window.lift()
            self._room_mgr_window.focus_set()
            self._refresh_room_mgr()
            return
        win = tk.Toplevel(self.root)
        win.title("房间管理")
        win.configure(bg=BG_ROOT)
        win.transient(self.root)
        win.geometry("640x520")
        win.resizable(False, False)
        try:
            self.root.update_idletasks()
            x = self.root.winfo_x() + \
                (self.root.winfo_width() - 640) // 2
            y = self.root.winfo_y() + \
                (self.root.winfo_height() - 520) // 2
            win.geometry(f"640x520+{max(x, 0)}+{max(y, 0)}")
        except Exception:
            pass

        header = tk.Frame(win, bg=BG_PANEL)
        header.pack(fill=tk.X, padx=12, pady=(12, 8))
        tk.Label(header, text="房间列表", fg=FG_MAIN,
                 bg=BG_PANEL,
                 font=FONT_TITLE).pack(side=tk.LEFT)
        self._mgr_count_label = tk.Label(
            header, text=f"{len(self.room_ids)} 个",
            fg=FG_DIM, bg=BG_PANEL, font=FONT_SMALL)
        self._mgr_count_label.pack(side=tk.RIGHT)

        body = tk.Frame(win, bg=BG_PANEL, highlightthickness=1,
                        highlightbackground=BORDER)
        body.pack(fill=tk.BOTH, expand=True, padx=12)
        canvas = tk.Canvas(body, bg=BG_PANEL,
                           highlightthickness=0, bd=0)
        sb = tk.Scrollbar(
            body, orient=tk.VERTICAL, command=canvas.yview,
            bg=BG_PANEL, troughcolor=BG_PANEL,
            activebackground=BG_HOVER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        self._mgr_list_inner = tk.Frame(canvas, bg=BG_PANEL)
        self._mgr_list_inner.bind(
            "<Configure>",
            lambda e: canvas.configure(
                scrollregion=canvas.bbox("all")))
        canvas.create_window(
            (0, 0), window=self._mgr_list_inner,
            anchor=tk.NW, width=600)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        bottom = tk.Frame(win, bg=BG_ROOT)
        bottom.pack(fill=tk.X, padx=12, pady=12)
        tk.Button(bottom, text="添加直播间",
                  command=self._on_add_room,
                  bg=ACCENT, fg="#0d1117",
                  activebackground="#26b8a4",
                  activeforeground="#0d1117",
                  font=FONT_HEAD, relief=tk.FLAT, bd=0,
                  padx=20, pady=6, cursor="hand2").pack(
            side=tk.LEFT)
        tk.Button(bottom, text="关闭",
                  command=self._close_room_manager,
                  bg=BG_CARD, fg=FG_SUB,
                  activebackground=BG_HOVER,
                  activeforeground=FG_MAIN,
                  font=FONT_BODY, relief=tk.FLAT, bd=0,
                  padx=20, pady=6, cursor="hand2").pack(
            side=tk.RIGHT)

        def _on_close():
            try:
                win.destroy()
            except Exception:
                pass
            self._room_mgr_window = None

        win.protocol("WM_DELETE_WINDOW", _on_close)
        self._room_mgr_window = win
        self._refresh_room_mgr()

    def _close_room_manager(self):
        if self._room_mgr_window and \
                self._room_mgr_window.winfo_exists():
            try:
                self._room_mgr_window.destroy()
            except Exception:
                pass
        self._room_mgr_window = None

    def _refresh_room_mgr(self):
        if not (self._room_mgr_window and
                self._room_mgr_window.winfo_exists()):
            return
        if hasattr(self, "_mgr_count_label") and \
                self._widget_alive(self._mgr_count_label):
            try:
                self._mgr_count_label.config(
                    text=f"{len(self.room_ids)} 个")
            except Exception:
                pass
        for w in self._mgr_list_inner.winfo_children():
            w.destroy()
        if not self.room_ids:
            tk.Label(self._mgr_list_inner, text="暂无房间",
                     fg=FG_DIM, bg=BG_PANEL,
                     font=FONT_BODY).pack(pady=40)
            return
        for rid in self.room_ids:
            self._build_mgr_row(rid)

    def _build_mgr_row(self, rid):
        state = self.rooms_state.get(rid)
        if not state:
            return
        is_cur = (rid == self.current_room)
        bg = BG_CARD if is_cur else BG_PANEL
        bar_bg = ACCENT if is_cur else BG_PANEL
        row = tk.Frame(self._mgr_list_inner, bg=bg)
        row.pack(fill=tk.X, padx=4, pady=2)
        bar = tk.Frame(row, bg=bar_bg, width=3)
        bar.pack(side=tk.LEFT, fill=tk.Y)
        bar.pack_propagate(False)
        inner = tk.Frame(row, bg=bg)
        inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True,
                   padx=14, pady=10)
        info = tk.Frame(inner, bg=bg)
        info.pack(side=tk.LEFT, fill=tk.X, expand=True)
        anchor_name = state["anchor_name"] or f"房间 {rid}"
        tk.Label(info, text=anchor_name, fg=FG_MAIN, bg=bg,
                 font=FONT_HEAD, anchor=tk.W).pack(fill=tk.X)
        area_text = ""
        area_id = state.get("area_id", 0)
        if self._area_mgr.loaded and area_id:
            full = self._area_mgr.get_full_path(area_id)
            if full and full != str(area_id):
                area_text = f" · {full}"
        if not area_text and state.get("area_name"):
            area_text = f" · {state['area_name']}"
        tk.Label(info, text=f"房间号 {rid}{area_text}",
                 fg=FG_DIM, bg=bg, font=FONT_SMALL,
                 anchor=tk.W).pack(fill=tk.X, pady=(2, 0))
        sub = tk.Frame(inner, bg=bg)
        sub.pack(side=tk.RIGHT)
        conn = state["status"].get("连接", "-")
        live = state["status"].get("直播", "-")
        online = state["status"].get("在线", 0)
        danmu = state["status"].get("弹幕", 0)
        info_text = (f"连接 {conn} · 直播 {live} · "
                     f"在线 {online} · 弹幕 {danmu}")
        tk.Label(sub, text=info_text, fg=FG_SUB, bg=bg,
                 font=FONT_TINY).pack(side=tk.LEFT,
                                       padx=(0, 12))
        tk.Button(sub, text="切换",
                  command=lambda r=rid: self._mgr_switch(r),
                  bg=BG_HOVER, fg=FG_MAIN,
                  activebackground=BG_CARD,
                  activeforeground=ACCENT,
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=4, cursor="hand2").pack(
            side=tk.LEFT, padx=2)
        tk.Button(sub, text="删除",
                  command=lambda r=rid: self._mgr_remove(r),
                  bg=BG_HOVER, fg=DANGER,
                  activebackground=BG_CARD,
                  activeforeground=DANGER,
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=4, cursor="hand2").pack(
            side=tk.LEFT, padx=2)

    def _mgr_switch(self, rid):
        self._switch_room(rid)
        self._refresh_room_mgr()

    def _mgr_remove(self, rid):
        if len(self.room_ids) <= 1:
            try:
                from tkinter import messagebox
                messagebox.showwarning(
                    "提示", "至少需要保留一个直播间",
                    parent=self._room_mgr_window)
            except Exception:
                pass
            return
        name = self.rooms_state.get(rid, {}).get(
            "anchor_name") or f"房间 {rid}"
        try:
            from tkinter import messagebox
            ok = messagebox.askyesno(
                "确认删除", f"确定不再监听 {name}？",
                parent=self._room_mgr_window)
        except Exception:
            ok = True
        if not ok:
            return
        if self.remove_room_cb:
            try:
                res = self.remove_room_cb(rid)
                if isinstance(res, tuple) and len(res) >= 2:
                    good, err = res[0], res[1]
                    if not good:
                        try:
                            from tkinter import messagebox
                            messagebox.showerror(
                                "删除失败", err or "未知错误",
                                parent=self._room_mgr_window)
                        except Exception:
                            pass
            except Exception as e:
                log_err(f"删除房间异常: {e}")

    def _on_add_room(self):
        if not self.add_room_cb:
            return
        parent = self._room_mgr_window if (
            self._room_mgr_window and
            self._room_mgr_window.winfo_exists()
        ) else self.root
        dlg = tk.Toplevel(parent)
        dlg.title("添加直播间")
        dlg.configure(bg=BG_PANEL)
        dlg.transient(parent)
        try:
            dlg.grab_set()
        except Exception:
            pass
        dlg.resizable(False, False)
        w, h = 400, 220
        try:
            parent.update_idletasks()
            x = parent.winfo_x() + \
                (parent.winfo_width() - w) // 2
            y = parent.winfo_y() + \
                (parent.winfo_height() - h) // 2
            dlg.geometry(
                f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
        except Exception:
            dlg.geometry(f"{w}x{h}")

        tk.Label(dlg, text="添加直播间", fg=FG_MAIN,
                 bg=BG_PANEL,
                 font=FONT_TITLE).pack(pady=(22, 6))
        tk.Label(dlg, text="输入 B 站直播间号（纯数字）",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL).pack()
        entry_wrap = tk.Frame(dlg, bg=BG_INPUT,
                              highlightthickness=1,
                              highlightbackground=BORDER)
        entry_wrap.pack(padx=30, pady=14, fill=tk.X)
        entry = tk.Entry(entry_wrap, bg=BG_INPUT, fg=FG_MAIN,
                         insertbackground=FG_MAIN,
                         font=FONT_BODY, relief=tk.FLAT, bd=0)
        entry.pack(fill=tk.X, padx=12, pady=8)
        entry.focus_set()
        err_label = tk.Label(dlg, text="", fg=DANGER,
                             bg=BG_PANEL, font=FONT_SMALL)
        err_label.pack()
        btn_row = tk.Frame(dlg, bg=BG_PANEL)
        btn_row.pack(pady=(8, 0))

        def _close_add_dlg():
            try:
                dlg.grab_release()
            except Exception:
                pass
            try:
                dlg.destroy()
            except Exception:
                pass

        def _submit():
            txt = entry.get().strip()
            if not txt:
                err_label.config(text="请输入房间号")
                return
            if not txt.isdigit():
                err_label.config(text="房间号必须为纯数字")
                return
            rid = int(txt)
            if rid <= 0:
                err_label.config(text="房间号必须为正整数")
                return
            try:
                res = self.add_room_cb(rid)
            except Exception as e:
                err_label.config(text=f"异常: {e}")
                return
            if isinstance(res, tuple) and len(res) >= 2:
                good, err = res[0], res[1]
            else:
                good, err = True, ""
            if not good:
                err_label.config(text=err or "添加失败")
                return
            _close_add_dlg()

        tk.Button(btn_row, text="取消", command=_close_add_dlg,
                  bg=BG_CARD, fg=FG_SUB,
                  activebackground=BG_HOVER,
                  activeforeground=FG_MAIN,
                  font=FONT_BODY, relief=tk.FLAT, padx=22,
                  pady=6, cursor="hand2", bd=0).pack(
            side=tk.LEFT, padx=6)
        tk.Button(btn_row, text="添加", command=_submit,
                  bg=ACCENT, fg="#0d1117",
                  activebackground="#26b8a4",
                  activeforeground="#0d1117",
                  font=FONT_HEAD, relief=tk.FLAT, padx=22,
                  pady=6, cursor="hand2", bd=0).pack(
            side=tk.LEFT, padx=6)
        entry.bind("<Return>", lambda e: _submit())
        entry.bind("<Escape>", lambda e: _close_add_dlg())
        dlg.protocol("WM_DELETE_WINDOW", _close_add_dlg)