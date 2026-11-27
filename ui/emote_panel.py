# -*- coding: utf-8 -*-
"""表情面板 Mixin"""
import threading
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

import avatar_cache
from logger import log, log_err

from .constants import (
    BG_ROOT, BG_PANEL, BG_CARD, BG_INPUT, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT, ACCENT_HOVER,
    FONT_BODY, FONT_SMALL, FONT_TINY,
    FONT_PAGE_BTN, FONT_PAGE_INFO,
    EMOTE_PAGE_SIZE, DANMU_MAX_LEN,
)
from .helpers import widget_alive, bind_mousewheel


class EmotePanelMixin:
    """依赖宿主提供: self.root, self.current_room,
       self.send_emoticon_cb, self.list_emoticons_cb,
       self.entry, self.q（事件队列）"""

    # ============================================================
    #  开关
    # ============================================================
    def _toggle_emote_panel(self):
        if self._emote_panel and self._emote_panel.winfo_exists():
            self._close_emote_panel()
            return
        self._open_emote_panel()

    def _open_emote_panel(self):
        if not self.send_emoticon_cb or not self.list_emoticons_cb:
            log("表情功能未配置（缺少 send_emoticon_cb / "
                "list_emoticons_cb）", "UI")
            return
        try:
            pkgs = self.list_emoticons_cb(self.current_room) or []
        except Exception as e:
            log_err(f"获取表情列表失败: {e}")
            return
        if not pkgs:
            log("暂无可用的表情（房间可能尚未连接或没有可用表情）",
                "UI")
            return

        win = tk.Toplevel(self.root)
        win.title(f"选择表情 · 房间 {self.current_room}")
        win.configure(bg=BG_ROOT)
        win.geometry("1080x820")
        win.minsize(900, 600)
        try:
            win.transient(self.root)
        except Exception:
            pass
        win.protocol("WM_DELETE_WINDOW", self._close_emote_panel)

        search_wrap = tk.Frame(win, bg=BG_PANEL)
        search_wrap.pack(fill=tk.X, padx=8, pady=(8, 4))
        tk.Label(search_wrap, text="搜索", fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL).pack(side=tk.LEFT, padx=(4, 6))
        entry_wrap = tk.Frame(
            search_wrap, bg=BG_INPUT,
            highlightthickness=1, highlightbackground=BORDER)
        entry_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True)
        search_var = tk.StringVar()
        tk.Entry(entry_wrap, textvariable=search_var,
                 bg=BG_INPUT, fg=FG_MAIN,
                 insertbackground=FG_MAIN, font=FONT_SMALL,
                 relief=tk.FLAT, bd=0).pack(
            fill=tk.X, padx=8, pady=5)
        self._emote_total_lbl = tk.Label(
            search_wrap, text="", fg=FG_DIM, bg=BG_PANEL,
            font=FONT_TINY)
        self._emote_total_lbl.pack(side=tk.RIGHT, padx=(8, 4))

        page_bar = tk.Frame(win, bg=BG_PANEL)
        page_bar.pack(fill=tk.X, padx=8, pady=(4, 6))
        self._emote_prev_btn = tk.Button(
            page_bar, text="◀ 上一页",
            command=self._emote_prev_page,
            bg=ACCENT, fg="#0d1117",
            activebackground=ACCENT_HOVER,
            activeforeground="#0d1117",
            font=FONT_PAGE_BTN, relief=tk.FLAT, bd=0,
            padx=28, pady=8, cursor="hand2",
            disabledforeground=FG_DIM)
        self._emote_prev_btn.pack(side=tk.LEFT)
        self._emote_page_info_lbl = tk.Label(
            page_bar, text="第 1 / 1 页",
            fg=FG_MAIN, bg=BG_PANEL,
            font=FONT_PAGE_INFO, padx=24)
        self._emote_page_info_lbl.pack(side=tk.LEFT)
        self._emote_next_btn = tk.Button(
            page_bar, text="下一页 ▶",
            command=self._emote_next_page,
            bg=ACCENT, fg="#0d1117",
            activebackground=ACCENT_HOVER,
            activeforeground="#0d1117",
            font=FONT_PAGE_BTN, relief=tk.FLAT, bd=0,
            padx=28, pady=8, cursor="hand2",
            disabledforeground=FG_DIM)
        self._emote_next_btn.pack(side=tk.LEFT)
        tk.Label(page_bar,
                 text=f"（每页 {EMOTE_PAGE_SIZE} 个分区）",
                 fg=FG_DIM, bg=BG_PANEL,
                 font=FONT_TINY).pack(side=tk.LEFT, padx=(16, 0))

        hint = tk.Label(
            win,
            text="提示：大表情（装扮 / UP 主 / 房间专属）点击后直接发送；"
                 "小表情（官方黄脸）点击后填入输入框，可与文字混排",
            fg=FG_DIM, bg=BG_PANEL, font=FONT_TINY, anchor=tk.W)
        hint.pack(fill=tk.X, padx=12, pady=(0, 4))

        self._emote_panel = win
        self._emote_panel_search = search_var
        self._emote_panel_emotes = pkgs
        self._emote_panel_nb = None
        self._emote_image_refs = {}
        self._emote_cover_refs = {}
        self._emote_cover_urls = {}
        self._emote_loaded_tabs = set()
        self._emote_tab_widgets = {}
        self._emote_pending_after = {}
        self._emote_page = 0

        search_var.trace_add(
            "write", lambda *a: self._on_emote_search_changed())
        self._render_all_emote_tabs()

    def _on_emote_search_changed(self):
        self._emote_page = 0
        self._render_all_emote_tabs()

    # ============================================================
    #  渲染
    # ============================================================
    def _render_all_emote_tabs(self):
        if not (self._emote_panel
                and self._emote_panel.winfo_exists()):
            return
        for aid in list(self._emote_pending_after.values()):
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._emote_pending_after.clear()

        kw = ""
        if self._emote_panel_search is not None:
            try:
                kw = self._emote_panel_search.get() or ""
            except Exception:
                kw = ""
        kwl = kw.strip().lower()

        pkgs = self._emote_panel_emotes or []
        filtered = []
        for pkg in pkgs:
            if not isinstance(pkg, dict):
                continue
            pkg_name = (pkg.get("display_name")
                        or pkg.get("pkg_name") or "")
            ems = pkg.get("emoticons") or []
            if not ems:
                continue
            if kwl:
                hit = []
                for em in ems:
                    hay = (str(em.get("emoji") or "") + " "
                           + str(em.get("unique") or "") + " "
                           + pkg_name).lower()
                    if kwl in hay:
                        hit.append(em)
                if not hit:
                    continue
                filtered.append((pkg, hit))
            else:
                filtered.append((pkg, ems))

        self._emote_filtered = filtered
        self._render_emote_tabs_page()

    def _render_emote_tabs_page(self):
        if not (self._emote_panel
                and self._emote_panel.winfo_exists()):
            return
        for aid in list(self._emote_pending_after.values()):
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._emote_pending_after.clear()

        if self._emote_panel_nb is None or \
                not widget_alive(self._emote_panel_nb):
            nb = ttk.Notebook(self._emote_panel)
            nb.pack(fill=tk.BOTH, expand=True,
                    padx=8, pady=(0, 8))
            nb.bind("<<NotebookTabChanged>>",
                    self._on_emote_tab_changed)
            self._emote_panel_nb = nb
        else:
            nb = self._emote_panel_nb
            try:
                for tab_id in nb.tabs():
                    try:
                        nb.forget(tab_id)
                    except Exception:
                        pass
                    try:
                        w = nb.nametowidget(tab_id)
                        w.destroy()
                    except Exception:
                        pass
            except Exception:
                pass

        self._emote_cover_urls = {}
        self._emote_loaded_tabs = set()
        self._emote_tab_widgets = {}

        filtered = self._emote_filtered
        total = len(filtered)
        ps = EMOTE_PAGE_SIZE
        total_pages = max(1, (total + ps - 1) // ps)

        if self._emote_page < 0:
            self._emote_page = 0
        if self._emote_page >= total_pages:
            self._emote_page = total_pages - 1

        start = self._emote_page * ps
        end = min(start + ps, total)
        page_items = filtered[start:end]

        total_em = sum(len(ems) for _, ems in filtered)
        if widget_alive(self._emote_total_lbl):
            try:
                self._emote_total_lbl.config(
                    text=f"{total} 个分区 · {total_em} 个表情")
            except Exception:
                pass
        if widget_alive(self._emote_page_info_lbl):
            try:
                self._emote_page_info_lbl.config(
                    text=f"第 {self._emote_page + 1} "
                         f"/ {total_pages} 页")
            except Exception:
                pass

        can_prev = self._emote_page > 0
        can_next = self._emote_page < total_pages - 1
        if widget_alive(self._emote_prev_btn):
            try:
                self._emote_prev_btn.config(
                    state=tk.NORMAL if can_prev else tk.DISABLED,
                    bg=ACCENT if can_prev else BG_HOVER,
                    fg="#0d1117" if can_prev else FG_DIM)
            except Exception:
                pass
        if widget_alive(self._emote_next_btn):
            try:
                self._emote_next_btn.config(
                    state=tk.NORMAL if can_next else tk.DISABLED,
                    bg=ACCENT if can_next else BG_HOVER,
                    fg="#0d1117" if can_next else FG_DIM)
            except Exception:
                pass

        if not page_items:
            empty = tk.Frame(nb, bg=BG_PANEL)
            nb.add(empty, text="  无匹配  ")
            tk.Label(empty, text="没有匹配的表情",
                     fg=FG_DIM, bg=BG_PANEL,
                     font=FONT_BODY).pack(pady=60)
            return

        for pkg, ems in page_items:
            title = (pkg.get("display_name")
                     or pkg.get("pkg_name") or "表情")
            tab = tk.Frame(nb, bg=BG_PANEL)
            nb.add(tab, text=f"  {title} ({len(ems)})  ")
            self._emote_tab_widgets[id(tab)] = (pkg, ems)

            cover = pkg.get("cover") or ""
            if cover:
                if cover.startswith("http://"):
                    cover = "https://" + cover[7:]
                cached = self._emote_cover_refs.get(cover)
                if cached is not None:
                    try:
                        nb.tab(tab, image=cached,
                               compound="left")
                    except Exception:
                        pass
                else:
                    self._emote_cover_urls[id(tab)] = cover
                    self._load_emote_cover_async(id(tab), cover)

        try:
            nb.update_idletasks()
        except Exception:
            pass
        try:
            self.root.after(0, self._on_emote_tab_changed)
        except Exception:
            pass

    def _emote_prev_page(self):
        if self._emote_page > 0:
            self._emote_page -= 1
            self._render_emote_tabs_page()

    def _emote_next_page(self):
        total = len(self._emote_filtered)
        ps = EMOTE_PAGE_SIZE
        total_pages = max(1, (total + ps - 1) // ps)
        if self._emote_page < total_pages - 1:
            self._emote_page += 1
            self._render_emote_tabs_page()

    def _on_emote_tab_changed(self, _event=None):
        nb = self._emote_panel_nb
        if nb is None or not widget_alive(nb):
            return
        try:
            cur = nb.select()
        except Exception:
            return
        if not cur:
            return
        try:
            tab = nb.nametowidget(cur)
        except Exception:
            return
        key = id(tab)
        if key in self._emote_loaded_tabs:
            return
        info = self._emote_tab_widgets.get(key)
        if not info:
            return
        pkg, ems = info
        self._emote_loaded_tabs.add(key)
        self._build_emote_tab(tab, ems)

    # ============================================================
    #  单个 tab
    # ============================================================
    def _build_emote_tab(self, parent, emotes):
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        canvas = tk.Canvas(parent, bg=BG_PANEL,
                           highlightthickness=0, bd=0)
        sb = tk.Scrollbar(
            parent, orient=tk.VERTICAL,
            command=canvas.yview, bg=BG_PANEL,
            troughcolor=BG_PANEL,
            activebackground=BG_HOVER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        canvas.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        inner = tk.Frame(canvas, bg=BG_PANEL)
        win_id = canvas.create_window(
            (0, 0), window=inner, anchor=tk.NW)

        def _on_inner(_e):
            try:
                canvas.configure(
                    scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        def _on_canvas(e):
            try:
                canvas.itemconfigure(win_id, width=e.width)
            except Exception:
                pass

        inner.bind("<Configure>", _on_inner)
        canvas.bind("<Configure>", _on_canvas)
        canvas.configure(yscrollcommand=sb.set)
        try:
            bind_mousewheel(canvas, inner)
        except Exception:
            pass

        for c in range(4):
            inner.grid_columnconfigure(
                c, weight=1, uniform="emote")

        state = {"idx": 0, "inner": inner,
                 "emotes": emotes, "canvas": canvas,
                 "win_id": win_id, "key": id(inner)}
        self._fill_emote_batch(state)

    def _fill_emote_batch(self, state):
        inner = state["inner"]
        if not widget_alive(inner):
            self._emote_pending_after.pop(
                state.get("key"), None)
            return
        emotes = state["emotes"]
        idx = state["idx"]
        end = min(idx + 40, len(emotes))
        for i in range(idx, end):
            em = emotes[i]
            r, c = divmod(i, 4)
            try:
                self._build_emote_cell(inner, r, c, em)
            except Exception:
                pass
        state["idx"] = end
        if end < len(emotes):
            try:
                aid = inner.after(
                    0, lambda: self._fill_emote_batch(state))
                self._emote_pending_after[state["key"]] = aid
            except Exception:
                pass
        else:
            self._emote_pending_after.pop(
                state.get("key"), None)
            try:
                canvas = state["canvas"]
                canvas.update_idletasks()
                canvas.configure(
                    scrollregion=canvas.bbox("all"))
            except Exception:
                pass

    def _build_emote_cell(self, parent, r, c, em):
        cell = tk.Frame(parent, bg=BG_CARD, cursor="hand2",
                        highlightthickness=1,
                        highlightbackground=BORDER,
                        width=180, height=260)
        cell.grid(row=r, column=c, padx=6, pady=6,
                  sticky="nsew")
        cell.grid_propagate(False)

        img_wrap = tk.Frame(cell, bg=BG_CARD,
                            width=168, height=116)
        img_wrap.pack(fill=tk.X, padx=6, pady=(8, 0))
        img_wrap.pack_propagate(False)
        img_lbl = tk.Label(img_wrap, bg=BG_CARD, text="",
                           bd=0, cursor="hand2")
        img_lbl.pack(expand=True)

        name = (em.get("emoji")
                or em.get("descript") or "?")
        name = name.strip("[]")
        if not name:
            name = "?"
        if len(name) > 30:
            name = name[:28] + "…"
        name_lbl = tk.Label(
            cell, text=name, fg=FG_MAIN, bg=BG_CARD,
            font=("Microsoft YaHei UI", 10, "bold"),
            wraplength=164, justify=tk.CENTER,
            cursor="hand2", height=4)
        name_lbl.pack(fill=tk.X, padx=6, pady=(8, 10))

        def _pick(_e=None, target=em):
            self._on_emote_clicked(target)

        for w in (cell, img_wrap, img_lbl, name_lbl):
            w.bind("<Button-1>", _pick)
            w.bind("<Enter>",
                   lambda e, f=cell: f.config(
                       highlightbackground=ACCENT))
            w.bind("<Leave>",
                   lambda e, f=cell: f.config(
                       highlightbackground=BORDER))

        url = em.get("url") or ""
        if url:
            if url.startswith("http://"):
                url = "https://" + url[7:]
            cached_img = self._emote_image_refs.get(url)
            panel = self._emote_panel
            if cached_img is not None and panel is not None \
                    and panel.winfo_exists():
                try:
                    photo = ImageTk.PhotoImage(
                        cached_img, master=panel)
                    img_lbl.config(image=photo, text="")
                    img_lbl.image = photo
                    return
                except Exception:
                    pass
            self._load_emote_image_async(img_lbl, url)

    @staticmethod
    def _fit_image_by_ratio(img, max_w=168, max_h=100):
        try:
            iw, ih = img.size
        except Exception:
            return img
        if iw <= 0 or ih <= 0:
            return img
        scale = min(max_w / iw, max_h / ih)
        nw = max(1, int(iw * scale))
        nh = max(1, int(ih * scale))
        try:
            out = img.resize((nw, nh), Image.LANCZOS)
        except Exception:
            out = img
        try:
            if out.mode not in ("RGB", "RGBA"):
                out = out.convert("RGBA")
        except Exception:
            pass
        try:
            out = out.copy()
        except Exception:
            pass
        return out

    def _load_emote_image_async(self, label, url):
        def _worker():
            try:
                img = avatar_cache.load_image(url)
                if img is None:
                    return
                try:
                    if img.mode not in ("RGB", "RGBA"):
                        img = img.convert("RGBA")
                except Exception:
                    try:
                        img = img.convert("RGB")
                    except Exception:
                        return
                resized = self._fit_image_by_ratio(
                    img, 168, 100)
                self.q.put(("emote_image", label,
                            resized, url))
            except Exception:
                pass
        threading.Thread(target=_worker, daemon=True,
                         name="emote-img").start()

    def _load_emote_cover_async(self, tab_key, url):
        def _worker():
            try:
                img = avatar_cache.load_image(url)
                if img is None:
                    return
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
                resized = img.resize((20, 20), Image.LANCZOS)
                self.q.put(("emote_cover", tab_key,
                            resized, url))
            except Exception:
                pass
        threading.Thread(target=_worker, daemon=True,
                         name="emote-cover").start()

    # ============================================================
    #  点击处理
    # ============================================================
    def _on_emote_clicked(self, em):
        unique = em.get("unique") or ""
        emoji = em.get("emoji") or ""

        is_large = (unique.startswith("upower_")
                    or unique.startswith("room_"))
        if is_large:
            if not self.send_emoticon_cb:
                return
            try:
                res = self.send_emoticon_cb(
                    self.current_room, unique)
            except Exception as e:
                log_err(f"发送大表情异常: {e}")
                return
            if isinstance(res, tuple) and len(res) >= 1 \
                    and res[0] is False:
                err = res[1] if len(res) > 1 else "未知错误"
                log_err(f"发送大表情失败: {err}")
            self._close_emote_panel()
            return

        insert_text = emoji or unique
        if not insert_text:
            return
        try:
            cur = self.entry.index(tk.INSERT)
        except Exception:
            cur = tk.END
        try:
            self.entry.insert(cur, insert_text)
        except Exception:
            try:
                self.entry.insert(tk.END, insert_text)
            except Exception:
                pass
        try:
            txt = self.entry.get()
            if len(txt) > DANMU_MAX_LEN:
                extra = len(txt) - DANMU_MAX_LEN
                self.entry.delete(0, extra)
        except Exception:
            pass
        try:
            self.entry.focus_set()
        except Exception:
            pass

    def _close_emote_panel(self):
        for aid in list(self._emote_pending_after.values()):
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._emote_pending_after.clear()
        if self._emote_panel and \
                self._emote_panel.winfo_exists():
            try:
                self._emote_panel.destroy()
            except Exception:
                pass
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
        self._emote_filtered = []
        self._emote_page = 0
        self._emote_page_info_lbl = None
        self._emote_prev_btn = None
        self._emote_next_btn = None