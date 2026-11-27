# -*- coding: utf-8 -*-
"""PK 面板 Mixin"""
import time
import tkinter as tk

import avatar_cache
from logger import log, log_err

from .constants import (
    BG_PANEL, BG_CARD, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT,
    SUCCESS, WARN, DANGER, INFO,
    FONT_PK, FONT_PK_BIG, FONT_SMALL, FONT_TINY,
    PK_STALE_TIMEOUT,
)
from .helpers import (
    _empty_pk_state, _norm_color, _pick_text_color,
    widget_alive,
)


class PKPanelMixin:
    """依赖宿主提供: self.root, self.rooms_state, self.current_room,
       self.avatar_cache, self.refresh_pk_cb, self._request_avatar,
       self._get_avatar_photo"""

    # ============================================================
    #  构建面板
    # ============================================================
    def _build_pk_panel(self):
        header = tk.Frame(self.pk_panel, bg=BG_PANEL)
        header.pack(fill=tk.X, padx=18, pady=(12, 6))
        tk.Label(header, text="PK 对决",
                 fg=DANGER, bg=BG_PANEL,
                 font=FONT_PK_BIG).pack(side=tk.LEFT)
        tk.Button(header, text="关闭",
                  command=self._close_pk_panel,
                  bg=BG_CARD, fg=FG_SUB,
                  activebackground=BG_HOVER,
                  activeforeground=FG_MAIN,
                  font=FONT_TINY, relief=tk.FLAT, bd=0,
                  padx=10, pady=2, cursor="hand2").pack(
            side=tk.RIGHT)
        tk.Button(header, text="刷新",
                  command=self._refresh_pk_data,
                  bg=BG_CARD, fg=ACCENT,
                  activebackground=BG_HOVER,
                  activeforeground=ACCENT,
                  font=FONT_TINY, relief=tk.FLAT, bd=0,
                  padx=10, pady=2, cursor="hand2").pack(
            side=tk.RIGHT, padx=(0, 4))
        self.pk_status_lbl = tk.Label(
            header, text="", fg=FG_SUB, bg=BG_PANEL,
            font=FONT_SMALL)
        self.pk_status_lbl.pack(side=tk.RIGHT, padx=(0, 12))

        info = tk.Frame(self.pk_panel, bg=BG_PANEL)
        info.pack(fill=tk.X, padx=18, pady=(0, 6))

        # 我方
        my_side = tk.Frame(info, bg=BG_PANEL)
        my_side.pack(side=tk.LEFT, fill=tk.X, expand=True)
        my_aw = tk.Frame(my_side, bg=BG_PANEL, width=64,
                         height=64, cursor="hand2")
        my_aw.pack(side=tk.LEFT)
        my_aw.pack_propagate(False)
        self.pk_my_avatar = tk.Label(
            my_aw, bg=BG_PANEL, text="", bd=0,
            relief=tk.FLAT, anchor=tk.CENTER,
            cursor="hand2")
        self.pk_my_avatar.pack(fill=tk.BOTH, expand=True)
        self.pk_my_avatar.bind(
            "<Button-1>",
            lambda e: self._show_pk_side_detail("my"))
        my_aw.bind(
            "<Button-1>",
            lambda e: self._show_pk_side_detail("my"))
        my_col = tk.Frame(my_side, bg=BG_PANEL)
        my_col.pack(side=tk.LEFT, padx=(10, 0),
                    fill=tk.X, expand=True)
        self.pk_my_name_lbl = tk.Label(
            my_col, text="我", fg=SUCCESS, bg=BG_PANEL,
            font=FONT_PK_BIG, anchor=tk.W,
            cursor="hand2")
        self.pk_my_name_lbl.pack(fill=tk.X, anchor=tk.W)
        self.pk_my_name_lbl.bind(
            "<Button-1>",
            lambda e: self._show_pk_side_detail("my"))
        self.pk_my_uid_lbl = tk.Label(
            my_col, text="", fg=FG_DIM, bg=BG_PANEL,
            font=FONT_TINY, anchor=tk.W)
        self.pk_my_uid_lbl.pack(fill=tk.X, anchor=tk.W)
        self.pk_my_votes_lbl = tk.Label(
            my_col, text="0 票", fg=SUCCESS, bg=BG_PANEL,
            font=FONT_PK, anchor=tk.W)
        self.pk_my_votes_lbl.pack(fill=tk.X, anchor=tk.W,
                                   pady=(2, 0))

        tk.Label(info, text="  VS  ", fg=WARN, bg=BG_PANEL,
                 font=FONT_PK_BIG).pack(side=tk.LEFT, padx=12)

        # 对手
        oppo_side = tk.Frame(info, bg=BG_PANEL)
        oppo_side.pack(side=tk.LEFT, fill=tk.X, expand=True)
        oppo_col = tk.Frame(oppo_side, bg=BG_PANEL)
        oppo_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.pk_oppo_name_lbl = tk.Label(
            oppo_col, text="对手", fg=INFO, bg=BG_PANEL,
            font=FONT_PK_BIG, anchor=tk.E, justify=tk.RIGHT,
            cursor="hand2")
        self.pk_oppo_name_lbl.pack(fill=tk.X, anchor=tk.E)
        self.pk_oppo_name_lbl.bind(
            "<Button-1>",
            lambda e: self._show_pk_side_detail("oppo"))
        self.pk_oppo_uid_lbl = tk.Label(
            oppo_col, text="", fg=FG_DIM, bg=BG_PANEL,
            font=FONT_TINY, anchor=tk.E)
        self.pk_oppo_uid_lbl.pack(fill=tk.X, anchor=tk.E)
        self.pk_oppo_votes_lbl = tk.Label(
            oppo_col, text="0 票", fg=INFO, bg=BG_PANEL,
            font=FONT_PK, anchor=tk.E)
        self.pk_oppo_votes_lbl.pack(fill=tk.X, anchor=tk.E,
                                     pady=(2, 0))
        oppo_aw = tk.Frame(oppo_side, bg=BG_PANEL,
                           width=64, height=64,
                           cursor="hand2")
        oppo_aw.pack(side=tk.RIGHT, padx=(10, 0))
        oppo_aw.pack_propagate(False)
        self.pk_oppo_avatar = tk.Label(
            oppo_aw, bg=BG_PANEL, text="", bd=0,
            relief=tk.FLAT, anchor=tk.CENTER,
            cursor="hand2")
        self.pk_oppo_avatar.pack(fill=tk.BOTH, expand=True)
        self.pk_oppo_avatar.bind(
            "<Button-1>",
            lambda e: self._show_pk_side_detail("oppo"))
        oppo_aw.bind(
            "<Button-1>",
            lambda e: self._show_pk_side_detail("oppo"))

        # 进度条
        bar_wrap = tk.Frame(self.pk_panel, bg=BG_PANEL)
        bar_wrap.pack(fill=tk.X, padx=18, pady=(10, 4))
        lbl_row = tk.Frame(bar_wrap, bg=BG_PANEL)
        lbl_row.pack(fill=tk.X, pady=(0, 2))
        self.pk_my_bar_pct = tk.Label(
            lbl_row, text="我方 0.0%", fg=SUCCESS,
            bg=BG_PANEL, font=FONT_TINY, anchor=tk.W)
        self.pk_my_bar_pct.pack(side=tk.LEFT)
        self.pk_oppo_bar_pct = tk.Label(
            lbl_row, text="对手 0.0%", fg=INFO,
            bg=BG_PANEL, font=FONT_TINY, anchor=tk.E)
        self.pk_oppo_bar_pct.pack(side=tk.RIGHT)
        self.pk_bar_canvas = tk.Canvas(
            bar_wrap, bg=BG_PANEL, height=20,
            highlightthickness=0, bd=0)
        self.pk_bar_canvas.pack(fill=tk.X)
        self.pk_bar_canvas.bind(
            "<Configure>", self._on_pk_bar_resize)

        scale_row = tk.Frame(bar_wrap, bg=BG_PANEL)
        scale_row.pack(fill=tk.X, pady=(1, 0))
        scale_row.grid_columnconfigure(0, weight=1)
        scale_row.grid_columnconfigure(1, weight=1)
        scale_row.grid_columnconfigure(2, weight=1)
        tk.Label(scale_row, text="0", fg=FG_DIM,
                 bg=BG_PANEL, font=FONT_TINY).grid(
            row=0, column=0, sticky="w")
        tk.Label(scale_row, text="50", fg=FG_DIM,
                 bg=BG_PANEL, font=FONT_TINY).grid(
            row=0, column=1)
        tk.Label(scale_row, text="100", fg=FG_DIM,
                 bg=BG_PANEL, font=FONT_TINY).grid(
            row=0, column=2, sticky="e")

        lead_row = tk.Frame(self.pk_panel, bg=BG_PANEL)
        lead_row.pack(fill=tk.X, padx=18, pady=(4, 12))
        self.pk_lead_lbl = tk.Label(
            lead_row, text="", fg=FG_SUB, bg=BG_PANEL,
            font=FONT_SMALL)
        self.pk_lead_lbl.pack()

    # ============================================================
    #  控制
    # ============================================================
    def _toggle_pk_panel(self):
        state = self.rooms_state.get(self.current_room)
        if not state:
            return
        state["pk_manual_open"] = not state.get(
            "pk_manual_open", False)
        self._refresh_pk_panel()

    def _close_pk_panel(self):
        state = self.rooms_state.get(self.current_room)
        if not state:
            return
        pk = state.get("pk", {})
        if pk.get("active"):
            return
        state["pk_manual_open"] = False
        self._refresh_pk_panel()

    def _refresh_pk_data(self):
        state = self.rooms_state.get(self.current_room)
        if not state:
            return
        if self.refresh_pk_cb:
            try:
                self.refresh_pk_cb(self.current_room)
            except Exception as e:
                log_err(f"刷新 PK 回调异常: {e}")
        self._refresh_pk_panel()

    def _show_pk_side_detail(self, side):
        state = self.rooms_state.get(self.current_room)
        if not state:
            return
        pk = state.get("pk", {})
        if side == "my":
            uid = pk.get("my_uid", 0) or 0
            room_id = pk.get("my_room_id", 0) or self.current_room
            name = pk.get("my_name", "")
            face = pk.get("my_face", "")
        else:
            uid = pk.get("oppo_uid", 0) or 0
            room_id = pk.get("oppo_room_id", 0) or 0
            name = pk.get("oppo_name", "")
            face = pk.get("oppo_face", "")
        if not uid and not room_id:
            log("PK 面板暂无对手/我方的 UID 和房间号",
                "UI", show=False)
            return
        self._show_user_detail(
            uid=uid, room_id=room_id, name=name, face=face)

    # ============================================================
    #  超时检查
    # ============================================================
    def _pk_timeout_check(self):
        if not self._root_alive():
            return
        try:
            now = time.time()
            for rid, st in list(self.rooms_state.items()):
                pk = st.get("pk", {})
                if not pk.get("active"):
                    continue
                pk_id = int(pk.get("pk_id", 0) or 0)
                if pk_id <= 0:
                    continue
                last = st.get("pk_last_update", 0.0)
                if last > 0 and now - last > PK_STALE_TIMEOUT:
                    log(f"PK 超时清空: pk_id={pk_id} "
                        f"间隔={int(now - last)}s room={rid}",
                        "PK", show=False, room_id=rid)
                    clean = _empty_pk_state()
                    clean["active"] = False
                    st["pk"] = clean
                    st["pk_last_update"] = now
                    self._update_room_card_pk(rid)
                    if rid == self.current_room:
                        self._refresh_pk_panel()
        except Exception as e:
            log_err(f"PK 超时检查异常: {e}")
        try:
            if self._root_alive():
                self.root.after(5000, self._pk_timeout_check)
        except Exception:
            pass

    # ============================================================
    #  头像加载
    # ============================================================
    def _load_pk_avatar(self, label, url):
        if not widget_alive(label):
            return
        if not url:
            label.config(image="", text="")
            label.image = None
            return
        if url.startswith("http://"):
            url = "https://" + url[7:]
        cached = self.avatar_cache.get(url)
        ph = None
        if cached and cached.get("pk"):
            ph = cached["pk"]
        elif cached and cached.get("_src"):
            ph = self._get_avatar_photo(url, "pk")
        if ph:
            label.config(image=ph, text="")
            label.image = ph
            self._pk_avatar_refs[id(label)] = ph
        else:
            label.config(image="", text="")
            label.image = None
            self._request_avatar(url)

    # ============================================================
    #  刷新
    # ============================================================
    def _refresh_pk_panel(self):
        state = self.rooms_state.get(self.current_room)
        if not state:
            self.pk_panel.grid_remove()
            return
        pk = state.get("pk", {})
        manual_open = state.get("pk_manual_open", False)
        if not (pk.get("active") or manual_open):
            self.pk_panel.grid_remove()
            return
        self.pk_panel.grid()
        try:
            self.pk_panel.update_idletasks()
        except Exception:
            pass

        def _reset_all_fields():
            try:
                self.pk_status_lbl.config(text="", fg=FG_SUB)
            except Exception:
                pass
            try:
                self.pk_my_name_lbl.config(
                    text="我", fg=SUCCESS, bg=BG_PANEL,
                    padx=0, pady=0)
            except Exception:
                pass
            try:
                self.pk_oppo_name_lbl.config(
                    text="对手", fg=INFO, bg=BG_PANEL,
                    padx=0, pady=0)
            except Exception:
                pass
            try:
                self.pk_my_uid_lbl.config(text="")
            except Exception:
                pass
            try:
                self.pk_oppo_uid_lbl.config(text="")
            except Exception:
                pass
            try:
                self.pk_my_votes_lbl.config(text="0 票")
            except Exception:
                pass
            try:
                self.pk_oppo_votes_lbl.config(text="0 票")
            except Exception:
                pass
            try:
                self.pk_lead_lbl.config(text="", fg=FG_SUB)
            except Exception:
                pass
            try:
                self.pk_my_bar_pct.config(text="我方 0.0%")
            except Exception:
                pass
            try:
                self.pk_oppo_bar_pct.config(text="对手 0.0%")
            except Exception:
                pass
            self._load_pk_avatar(self.pk_my_avatar, "")
            self._load_pk_avatar(self.pk_oppo_avatar, "")
            try:
                self.pk_bar_canvas.delete("all")
            except Exception:
                pass

        if not pk.get("active"):
            _reset_all_fields()
            self.pk_status_lbl.config(text="当前无 PK")
            self.pk_lead_lbl.config(
                text="等待 PK 事件推送...", fg=FG_DIM)
            self.pk_my_bar_pct.config(text="我方 —")
            self.pk_oppo_bar_pct.config(text="对手 —")
            self._draw_pk_placeholder()
            return

        _reset_all_fields()

        my_name = pk.get("my_name") or "我"
        oppo_name = pk.get("oppo_name") or "对手"
        my_votes = pk.get("my_votes", 0) or 0
        oppo_votes = pk.get("oppo_votes", 0) or 0

        def _short(s, n=12):
            s = str(s or "")
            return s if len(s) <= n else s[:n] + "..."

        my_color = _norm_color(pk.get("my_color", ""), "")
        if my_color:
            self.pk_my_name_lbl.config(
                text=_short(my_name, 12),
                fg=_pick_text_color(my_color),
                bg=my_color, padx=6, pady=1)
        else:
            self.pk_my_name_lbl.config(
                text=_short(my_name, 12),
                fg=SUCCESS, bg=BG_PANEL, padx=0, pady=0)

        oppo_color = _norm_color(pk.get("oppo_color", ""), "")
        if oppo_color:
            self.pk_oppo_name_lbl.config(
                text=_short(oppo_name, 12),
                fg=_pick_text_color(oppo_color),
                bg=oppo_color, padx=6, pady=1)
        else:
            self.pk_oppo_name_lbl.config(
                text=_short(oppo_name, 12),
                fg=INFO, bg=BG_PANEL, padx=0, pady=0)

        my_uid = pk.get("my_uid", 0) or 0
        oppo_uid = pk.get("oppo_uid", 0) or 0
        my_room = pk.get("my_room_id", 0) or 0
        oppo_room = pk.get("oppo_room_id", 0) or 0

        def _uid_text(uid, room):
            parts = []
            if uid:
                parts.append(f"UID {uid}")
            if room:
                parts.append(f"房间 {room}")
            return " · ".join(parts) if parts else "—"

        self.pk_my_uid_lbl.config(
            text=_uid_text(my_uid, my_room))
        self.pk_oppo_uid_lbl.config(
            text=_uid_text(oppo_uid, oppo_room))
        self.pk_my_votes_lbl.config(text=f"{my_votes} 票")
        self.pk_oppo_votes_lbl.config(text=f"{oppo_votes} 票")

        my_face = pk.get("my_face", "") or ""
        oppo_face = pk.get("oppo_face", "") or ""
        if my_face:
            self._load_pk_avatar(self.pk_my_avatar, my_face)
        if oppo_face:
            self._load_pk_avatar(self.pk_oppo_avatar, oppo_face)

        total = my_votes + oppo_votes
        self.pk_status_lbl.config(text=f"总计 {total} 票")
        self._redraw_pk_bar(my_votes, oppo_votes)

        if my_votes > oppo_votes:
            diff = my_votes - oppo_votes
            self.pk_lead_lbl.config(
                text=f"{my_name} 领先 {diff} 票", fg=SUCCESS)
        elif oppo_votes > my_votes:
            diff = oppo_votes - my_votes
            self.pk_lead_lbl.config(
                text=f"{oppo_name} 领先 {diff} 票", fg=INFO)
        else:
            self.pk_lead_lbl.config(text="票数持平", fg=WARN)

    # ============================================================
    #  进度条
    # ============================================================
    def _on_pk_bar_resize(self, event=None):
        if event is not None:
            if self._pk_bar_last_w == event.width:
                return
            self._pk_bar_last_w = event.width
        state = self.rooms_state.get(self.current_room)
        if not state:
            return
        pk = state.get("pk", {})
        manual_open = state.get("pk_manual_open", False)
        if not (pk.get("active") or manual_open):
            return
        if not self.pk_panel.winfo_ismapped():
            return
        if not pk.get("active"):
            self._draw_pk_placeholder()
        else:
            self._draw_pk_bar_only(
                pk.get("my_votes", 0) or 0,
                pk.get("oppo_votes", 0) or 0)

    def _draw_pk_placeholder(self):
        c = self.pk_bar_canvas
        c.delete("all")
        w = c.winfo_width()
        if w <= 1:
            w = 400
        h = 20
        c.create_rectangle(0, 0, w, h, fill=BG_CARD, outline="")
        c.create_line(w * 0.5, 0, w * 0.5, h,
                      fill=FG_DIM, width=2)
        c.create_rectangle(0, 0, w, h,
                           outline=BORDER, width=1)
        self._pk_bar_last_payload = ("placeholder",)

    def _draw_pk_bar_only(self, my_votes, oppo_votes):
        c = self.pk_bar_canvas
        c.delete("all")
        w = c.winfo_width()
        if w <= 1:
            w = 400
        h = 20
        total = my_votes + oppo_votes
        if total > 0:
            my_ratio = my_votes / total
            oppo_ratio = oppo_votes / total
        else:
            my_ratio = 0.5
            oppo_ratio = 0.5
        mid = w * my_ratio
        if mid > 0:
            c.create_rectangle(0, 0, mid, h,
                               fill=SUCCESS, outline="")
        if w - mid > 0:
            c.create_rectangle(mid, 0, w, h,
                               fill=INFO, outline="")
        for p in (0.25, 0.75):
            x = w * p
            c.create_line(x, 0, x, h,
                          fill=BG_PANEL, width=1)
        c.create_line(w * 0.5, 0, w * 0.5, h,
                      fill=FG_DIM, width=2)
        c.create_line(mid, 0, mid, h,
                      fill=FG_MAIN, width=2)
        c.create_rectangle(0, 0, w, h,
                           outline=BORDER, width=1)
        self._pk_bar_last_w = w
        self._pk_bar_last_payload = (
            "votes", my_votes, oppo_votes)
        return my_ratio, oppo_ratio

    def _redraw_pk_bar(self, my_votes, oppo_votes):
        my_ratio, oppo_ratio = self._draw_pk_bar_only(
            my_votes, oppo_votes)
        try:
            self.pk_my_bar_pct.config(
                text=f"我方 {my_ratio * 100:.1f}%")
            self.pk_oppo_bar_pct.config(
                text=f"对手 {oppo_ratio * 100:.1f}%")
        except Exception:
            pass