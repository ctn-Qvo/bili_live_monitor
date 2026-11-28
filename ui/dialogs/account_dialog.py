# -*- coding: utf-8 -*-
"""账号管理对话框
现代卡片式布局 + 自适应文字 + 滚动 + 异步状态刷新

本版本重点：
1. 账号信息动态刷新：账号切换 / 硬币 / 等级变化时自动重建账号页
2. 高级功能（点赞 / 红包 / AI）状态每 2 秒动态更新
3. 点赞卡片状态文字已移除房间数量（仅显示"准备中 / 监控中 / 自动点赞中 / 排队中 / 未启用"）
4. 点赞面板单例 + 多路径兼容加载（从 __name__ 逐级向上拼出所有候选）
5. 使用 self._root 作为点赞面板父窗口，关闭账号对话框不影响面板
"""

import asyncio
import threading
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
    BTN_INFO, BTN_INFO_HOVER,
    FONT_TITLE, FONT_HEAD, FONT_BODY, FONT_SMALL,
    FONT_TINY, FONT_BTN,
    _MEDAL_CACHE,
)

from .ttk_style import (
    _center,
    _ensure_dialog_style,
    _install_combobox_listbox_style,
    _int_to_hex,
    _pick_text_color,
)

from .safe_mixin import _SafeToplevelMixin
from .ip_zone import _fetch_ip_zone, _fmt_ip_zone

try:
    from auth import api_get_all_medals, api_wear_medal
except Exception:
    api_get_all_medals = None
    api_wear_medal = None


# ============================================================
# 兼容加载 LikePanel（从 __name__ 逐级向上拼出所有候选模块名）
# ============================================================

def _iter_candidate_module_names(suffix):
    """从 __name__ 逐级向上拼出所有候选模块名。

    例：__name__ = "ui.dialogs.account_dialog"
    会生成：
      ui.dialogs.account_dialog.<suffix>
      ui.dialogs.<suffix>
      ui.<suffix>
      <suffix>
    再补充常见的绝对路径：
      ui.<suffix>
      ui.dialogs.<suffix>
      ui.panels.<suffix>
    去重后按顺序返回。
    """
    names = []
    base = __name__
    while base:
        names.append(f"{base}.{suffix}")
        if "." not in base:
            break
        base = base.rsplit(".", 1)[0]

    for extra in (
        f"ui.{suffix}",
        f"ui.dialogs.{suffix}",
        f"ui.panels.{suffix}",
        suffix,
    ):
        names.append(extra)

    seen = set()
    out = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _load_like_panel_class():
    """依次尝试多个模块路径，返回 LikePanel 类；失败返回 None。"""
    errors = []

    for mod_name in _iter_candidate_module_names("like_panel"):
        try:
            mod = __import__(mod_name, fromlist=["LikePanel"])
            cls = getattr(mod, "LikePanel", None)
            if cls is not None:
                return cls
        except Exception as e:
            errors.append(f"{mod_name}: {e}")

    log_err("加载 LikePanel 失败: " + " | ".join(errors[:5]))
    return None


def _get_like_panel_status_module():
    """返回能提供 global_monitor_status / global_auto_like_status 的模块。"""
    for mod_name in _iter_candidate_module_names("like_panel"):
        try:
            mod = __import__(
                mod_name,
                fromlist=[
                    "global_monitor_status",
                    "global_auto_like_status",
                ],
            )
            if hasattr(mod, "global_monitor_status"):
                return mod
        except Exception:
            continue
    return None


def _account_signature():
    """当前登录账号签名。变化时触发账号页重建。"""
    try:
        info = account.account_info or {}
        if not info.get("is_login"):
            cur_mid = ""
            uname = ""
            coin = 0
            bcoin = 0
            level = 0
        else:
            cur_mid = str(info.get("mid", "") or "")
            uname = str(info.get("uname", "") or "")
            try:
                coin = int(info.get("coin", 0) or 0)
            except Exception:
                coin = 0
            try:
                bcoin = int(info.get("bcoin", 0) or 0)
            except Exception:
                bcoin = 0
            try:
                level = int(info.get("level", 0) or 0)
            except Exception:
                level = 0

        try:
            data = account.load_accounts() or {}
            accounts = data.get("accounts", {}) or {}
            count = len(accounts)
        except Exception:
            count = 0

        return (cur_mid, uname, coin, bcoin, level, count)

    except Exception:
        return None


class AccountDialog(_SafeToplevelMixin):

    def __init__(self, parent, callbacks, refresh_ui_cb=None):
        self.callbacks = callbacks or {}
        self.destroyed = False

        self._photos = {}
        self._pending = set()

        self._medal_items = []
        self._medal_search_var = None
        self._medal_list_inner = None
        self._medal_canvas_window = None
        self._medal_canvas = None
        self._medal_status_lbl = None

        self._medal_search_after_id = None
        self._medal_last_kw = None
        self._medal_max_render = 300

        self._entry_status_after_id = None
        self._card_desc_labels = []

        self._scroll_canvases = []

        # 动态账号刷新签名
        self._last_account_sig = None

        # root 引用 + 点赞面板单例
        try:
            self._root = parent.winfo_toplevel()
        except Exception:
            self._root = parent
        self._like_panel = None

        self.win = tk.Toplevel(parent)

        # 必须在 Toplevel 创建后立即初始化线程安全队列
        self._safe_init()

        self.win.title("账号管理")
        self.win.configure(bg=BG_MAIN)
        self.win.transient(parent)
        self.win.minsize(680, 580)

        try:
            screen_h = self.win.winfo_screenheight()
            screen_w = self.win.winfo_screenwidth()

            height = min(880, max(620, screen_h - 100))
            width = min(900, max(680, screen_w - 100))
        except Exception:
            width, height = 800, 720

        _center(self.win, width, height)

        _ensure_dialog_style()
        _install_combobox_listbox_style(self.win)

        self._build_bottom_bar()
        self._build_header()

        notebook_wrap = tk.Frame(
            self.win,
            bg=BG_MAIN
        )
        notebook_wrap.pack(
            fill=tk.BOTH,
            expand=True,
            padx=20,
            pady=(8, 6)
        )

        self.nb = ttk.Notebook(
            notebook_wrap,
            style="Dialog.TNotebook"
        )
        self.nb.pack(fill=tk.BOTH, expand=True)

        tab_account = tk.Frame(self.nb, bg=BG_MAIN)
        tab_medal = tk.Frame(self.nb, bg=BG_MAIN)
        tab_advanced = tk.Frame(self.nb, bg=BG_MAIN)

        self.nb.add(tab_account, text="账号管理")
        self.nb.add(tab_medal, text="粉丝团勋章")
        self.nb.add(tab_advanced, text="高级功能")

        self._build_account_tab(tab_account)
        self._build_medal_tab(tab_medal)
        self._build_advanced_tab(tab_advanced)

        self.win.protocol("WM_DELETE_WINDOW", self._close)

        self.win.bind(
            "<Configure>",
            self._on_window_resize,
            add="+"
        )

        self._refresh()

        # 记录刷新后的账号签名，避免首次 status 轮询触发重建
        try:
            self._last_account_sig = _account_signature()
        except Exception:
            self._last_account_sig = None

        self._safe_after(
            200,
            lambda: self._load_medals(force=False)
        )

        self._safe_after(
            100,
            self._load_ip_zone
        )

        self._refresh_entry_status()

    # =========================================================
    # 通用辅助
    # =========================================================

    def _exists(self, widget):
        try:
            return (
                not self.destroyed
                and widget is not None
                and widget.winfo_exists()
            )
        except Exception:
            return False

    def _set_label(self, widget, **kwargs):
        if self._exists(widget):
            try:
                widget.configure(**kwargs)
            except tk.TclError:
                pass

    def _on_window_resize(self, event=None):
        if self.destroyed:
            return

        try:
            if event and event.widget != self.win:
                return

            width = self.win.winfo_width()
            if width <= 1:
                return

            wrap_width = max(300, width - 110)

            for label in self._card_desc_labels:
                if self._exists(label):
                    label.configure(wraplength=wrap_width)
        except Exception:
            pass

    def _register_scroll(self, canvas):
        """注册滚动区域。"""
        if canvas not in self._scroll_canvases:
            self._scroll_canvases.append(canvas)

        def _wheel(event):
            try:
                if not canvas.winfo_exists():
                    return

                if getattr(event, "delta", 0):
                    amount = -int(event.delta / 120)

                    if amount == 0:
                        amount = -1 if event.delta > 0 else 1

                    canvas.yview_scroll(amount, "units")
                    return "break"
            except Exception:
                pass

        def _wheel_linux_up(event):
            try:
                canvas.yview_scroll(-1, "units")
                return "break"
            except Exception:
                pass

        def _wheel_linux_down(event):
            try:
                canvas.yview_scroll(1, "units")
                return "break"
            except Exception:
                pass

        canvas.bind("<Enter>", lambda e: self._bind_mousewheel(canvas))
        canvas.bind("<Leave>", lambda e: self._unbind_mousewheel(canvas))

        canvas.bind("<Button-4>", _wheel_linux_up)
        canvas.bind("<Button-5>", _wheel_linux_down)

    def _bind_mousewheel(self, canvas):
        if self.destroyed:
            return

        self._unbind_mousewheel(canvas)

        try:
            canvas.bind_all(
                "<MouseWheel>",
                lambda e: self._canvas_wheel(canvas, e)
            )
        except Exception:
            pass

    def _unbind_mousewheel(self, canvas):
        try:
            canvas.unbind_all("<MouseWheel>")
        except Exception:
            pass

    def _canvas_wheel(self, canvas, event):
        try:
            if not canvas.winfo_exists():
                return

            delta = getattr(event, "delta", 0)
            if delta:
                amount = -int(delta / 120)
                if amount == 0:
                    amount = -1 if delta > 0 else 1

                canvas.yview_scroll(amount, "units")
                return "break"
        except Exception:
            pass

    def _create_scroll_area(self, parent, bg=None):
        """创建自适应滚动区域。"""
        bg = bg or BG_MAIN

        outer = tk.Frame(parent, bg=bg)
        outer.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(
            outer,
            bg=bg,
            highlightthickness=0,
            bd=0
        )

        scrollbar = tk.Scrollbar(
            outer,
            orient=tk.VERTICAL,
            command=canvas.yview
        )

        inner = tk.Frame(canvas, bg=bg)

        window_id = canvas.create_window(
            (0, 0),
            window=inner,
            anchor=tk.NW
        )

        def _update_scrollregion(event=None):
            try:
                canvas.configure(
                    scrollregion=canvas.bbox("all")
                )
            except Exception:
                pass

        def _resize_inner(event):
            try:
                canvas.itemconfigure(
                    window_id,
                    width=event.width
                )
            except Exception:
                pass

        inner.bind("<Configure>", _update_scrollregion)
        canvas.bind("<Configure>", _resize_inner)

        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self._register_scroll(canvas)

        return canvas, inner

    # =========================================================
    # 顶部区域
    # =========================================================

    def _build_header(self):
        header = tk.Frame(self.win, bg=BG_MAIN)
        header.pack(fill=tk.X, padx=24, pady=(18, 4))

        title_row = tk.Frame(header, bg=BG_MAIN)
        title_row.pack(fill=tk.X)

        tk.Label(
            title_row,
            text="账号管理",
            fg=ACCENT,
            bg=BG_MAIN,
            font=FONT_TITLE
        ).pack(side=tk.LEFT)

        tk.Label(
            header,
            text="管理登录账号、粉丝团勋章和扩展功能",
            fg=FG_SUB,
            bg=BG_MAIN,
            font=FONT_SMALL
        ).pack(anchor=tk.W, pady=(4, 8))

        self.ip_zone_frame = tk.Frame(
            self.win,
            bg=BG_CARD,
            highlightthickness=1,
            highlightbackground=BG_BORDER
        )
        self.ip_zone_frame.pack(fill=tk.X, padx=24, pady=(2, 4))

        ip_content = tk.Frame(self.ip_zone_frame, bg=BG_CARD)
        ip_content.pack(fill=tk.X, padx=14, pady=9)

        ip_info = tk.Frame(ip_content, bg=BG_CARD)
        ip_info.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Label(
            ip_info,
            text="IP 属地",
            fg=FG_MAIN,
            bg=BG_CARD,
            font=FONT_SMALL
        ).pack(anchor=tk.W)

        self.ip_zone_lbl = tk.Label(
            ip_info,
            text="正在获取 IP 属地...",
            fg=FG_SUB,
            bg=BG_CARD,
            font=FONT_BODY,
            anchor=tk.W,
            justify=tk.LEFT
        )
        self.ip_zone_lbl.pack(fill=tk.X, pady=(2, 0))

        self.ip_zone_detail_lbl = tk.Label(
            ip_info,
            text="",
            fg=FG_DIM,
            bg=BG_CARD,
            font=FONT_TINY,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=600
        )
        self.ip_zone_detail_lbl.pack(fill=tk.X, pady=(2, 0))

        tk.Button(
            ip_content,
            text="刷新",
            command=self._load_ip_zone,
            bg=BTN_NEUTRAL,
            fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL,
            relief=tk.FLAT,
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2"
        ).pack(side=tk.RIGHT, padx=(10, 0))

    # =========================================================
    # IP 属地
    # =========================================================

    def _load_ip_zone(self):
        if self.destroyed:
            return

        self._set_label(
            self.ip_zone_lbl,
            text="正在获取 IP 属地...",
            fg=FG_SUB
        )

        self._set_label(self.ip_zone_detail_lbl, text="")

        def _worker():
            try:
                loop = asyncio.new_event_loop()
                try:
                    info = loop.run_until_complete(_fetch_ip_zone())
                finally:
                    loop.close()
            except Exception as e:
                log_err(f"获取 IP 属地失败: {e}")
                info = None

            self._safe_after(0, lambda: self._on_ip_zone_ready(info))

        threading.Thread(
            target=_worker,
            daemon=True,
            name="ip-zone-fetch"
        ).start()

    def _on_ip_zone_ready(self, info):
        if self.destroyed:
            return

        if not info:
            self._set_label(
                self.ip_zone_lbl,
                text="IP 属地获取失败",
                fg=FG_SUB
            )
            return

        try:
            short, details = _fmt_ip_zone(info)

            self._set_label(self.ip_zone_lbl, text=short, fg=ACCENT)
            self._set_label(
                self.ip_zone_detail_lbl,
                text=details or ""
            )
        except Exception as e:
            log_err(f"渲染 IP 属地失败: {e}")

    # =========================================================
    # 关闭窗口
    # =========================================================

    def _close(self):
        if self.destroyed:
            return

        for after_id in (
            self._medal_search_after_id,
            self._entry_status_after_id
        ):
            if after_id:
                self._safe_after_cancel(after_id)

        self._medal_search_after_id = None
        self._entry_status_after_id = None

        try:
            self.win.unbind_all("<MouseWheel>")
        except Exception:
            pass

        self._safe_close()

    # =========================================================
    # Tab 1：账号管理
    # =========================================================

    def _build_account_tab(self, parent):
        self.current_frame = tk.Frame(
            parent,
            bg=BG_CARD,
            highlightthickness=1,
            highlightbackground=BG_BORDER
        )
        self.current_frame.pack(fill=tk.X, padx=12, pady=(12, 8))

        section_title = tk.Frame(parent, bg=BG_MAIN)
        section_title.pack(fill=tk.X, padx=14, pady=(5, 5))

        tk.Label(
            section_title,
            text="已保存账号",
            fg=ACCENT,
            bg=BG_MAIN,
            font=FONT_HEAD
        ).pack(side=tk.LEFT)

        self.account_count_lbl = tk.Label(
            section_title,
            text="",
            fg=FG_SUB,
            bg=BG_MAIN,
            font=FONT_SMALL
        )
        self.account_count_lbl.pack(side=tk.RIGHT)

        list_wrap = tk.Frame(
            parent,
            bg=BG_PANEL,
            highlightthickness=1,
            highlightbackground=BG_BORDER
        )
        list_wrap.pack(
            fill=tk.BOTH,
            expand=True,
            padx=12,
            pady=(2, 10)
        )

        canvas, inner = self._create_scroll_area(list_wrap, BG_PANEL)

        self.canvas = canvas
        self.list_inner = inner

    def _refresh(self):
        if self.destroyed:
            return

        if not self._exists(self.current_frame):
            return
        if not self._exists(self.list_inner):
            return

        for widget in self.current_frame.winfo_children():
            widget.destroy()

        for widget in self.list_inner.winfo_children():
            widget.destroy()

        if account.account_info.get("is_login"):
            self._build_current_account()
        else:
            tk.Label(
                self.current_frame,
                text="当前未登录",
                fg=FG_SUB,
                bg=BG_CARD,
                font=FONT_BODY
            ).pack(pady=30)

        data = account.load_accounts() or {}
        accounts = data.get("accounts", {}) or {}
        current = data.get("current")

        self._set_label(
            self.account_count_lbl,
            text=f"共 {len(accounts)} 个账号"
        )

        if not accounts:
            tk.Label(
                self.list_inner,
                text="暂无保存的账号",
                fg=FG_SUB,
                bg=BG_PANEL,
                font=FONT_BODY
            ).pack(pady=40)
            return

        for mid, acc in accounts.items():
            self._build_account_row(
                mid,
                acc,
                str(mid) == str(current)
            )

    def _build_current_account(self):
        row = tk.Frame(self.current_frame, bg=BG_CARD)
        row.pack(fill=tk.X, padx=14, pady=12)

        avatar = tk.Label(
            row,
            bg=BG_CARD,
            width=64,
            height=64,
            text="",
            relief=tk.FLAT,
            bd=0
        )
        avatar.pack(side=tk.LEFT, padx=(0, 14))

        self._load_avatar(
            account.account_info.get("face", ""),
            avatar,
            64
        )

        info = tk.Frame(row, bg=BG_CARD)
        info.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        tk.Label(
            info,
            text="当前登录账号",
            fg=ACCENT,
            bg=BG_CARD,
            font=FONT_SMALL
        ).pack(anchor=tk.W)

        uname = account.account_info.get("uname", "") or "未知账号"

        tk.Label(
            info,
            text=uname,
            fg=FG_MAIN,
            bg=BG_CARD,
            font=("Microsoft YaHei UI", 13, "bold"),
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=580
        ).pack(fill=tk.X, anchor=tk.W, pady=(2, 3))

        coin = account.account_info.get("coin", 0)
        bcoin = account.account_info.get("bcoin", 0)
        mid = account.account_info.get("mid", "")
        level = account.account_info.get("level", 0)

        sub = (
            f"UID {mid}  |  Lv{level}\n"
            f"硬币 {coin}  |  B币 {bcoin}"
        )

        tk.Label(
            info,
            text=sub,
            fg=FG_SUB,
            bg=BG_CARD,
            font=FONT_SMALL,
            anchor=tk.W,
            justify=tk.LEFT
        ).pack(fill=tk.X, pady=(2, 0))

        if account.account_info.get("vip_status"):
            tk.Label(
                info,
                text=account.account_info.get("vip_label", "大会员"),
                fg="#ff69b4",
                bg=BG_CARD,
                font=FONT_SMALL
            ).pack(anchor=tk.W, pady=(3, 0))

    def _build_account_row(self, mid, acc, is_cur):
        bg = BG_CARD if is_cur else BG_PANEL

        row = tk.Frame(
            self.list_inner,
            bg=bg,
            highlightthickness=1 if is_cur else 0,
            highlightbackground=BG_BORDER
        )
        row.pack(fill=tk.X, padx=5, pady=3)

        avatar = tk.Label(
            row,
            bg=bg,
            width=48,
            height=48,
            text="",
            relief=tk.FLAT,
            bd=0
        )
        avatar.pack(side=tk.LEFT, padx=(12, 10), pady=9)

        self._load_avatar(acc.get("face", ""), avatar, 48)

        info = tk.Frame(row, bg=bg)
        info.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True,
            padx=(0, 8),
            pady=9
        )

        uname = acc.get("uname") or f"UID {mid}"

        tk.Label(
            info,
            text=uname,
            fg=ACCENT if is_cur else FG_MAIN,
            bg=bg,
            font=(
                "Microsoft YaHei UI",
                11,
                "bold" if is_cur else "normal"
            ),
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=520
        ).pack(fill=tk.X, anchor=tk.W)

        tk.Label(
            info,
            text=f"UID {mid}",
            fg=FG_SUB,
            bg=bg,
            font=FONT_SMALL,
            anchor=tk.W
        ).pack(fill=tk.X, pady=(3, 0))

        btns = tk.Frame(row, bg=bg)
        btns.pack(side=tk.RIGHT, padx=(4, 12))

        if not is_cur:
            tk.Button(
                btns,
                text="切换账号",
                command=lambda m=mid: self._switch(m),
                bg=BTN_INFO,
                fg="#ffffff",
                activebackground=BTN_INFO_HOVER,
                activeforeground="#ffffff",
                font=FONT_SMALL,
                relief=tk.FLAT,
                padx=13,
                pady=5,
                cursor="hand2",
                bd=0
            ).pack()
        else:
            tk.Label(
                btns,
                text="当前使用",
                fg=ACCENT,
                bg=bg,
                font=FONT_SMALL
            ).pack(padx=8)

    # =========================================================
    # Tab 2：粉丝团勋章
    # =========================================================

    def _build_medal_tab(self, parent):
        header = tk.Frame(parent, bg=BG_MAIN)
        header.pack(fill=tk.X, padx=14, pady=(12, 6))

        tk.Label(
            header,
            text="粉丝团勋章",
            fg=ACCENT,
            bg=BG_MAIN,
            font=FONT_HEAD
        ).pack(anchor=tk.W)

        tk.Label(
            header,
            text="选择需要佩戴的勋章",
            fg=FG_SUB,
            bg=BG_MAIN,
            font=FONT_SMALL
        ).pack(anchor=tk.W, pady=(3, 0))

        search_row = tk.Frame(parent, bg=BG_MAIN)
        search_row.pack(fill=tk.X, padx=12, pady=(5, 7))

        self._medal_search_var = tk.StringVar()

        tk.Label(
            search_row,
            text="搜索",
            fg=FG_SUB,
            bg=BG_MAIN,
            font=FONT_SMALL
        ).pack(side=tk.LEFT, padx=(0, 8))

        search_wrap = tk.Frame(
            search_row,
            bg=BG_INPUT,
            highlightthickness=1,
            highlightbackground=BG_BORDER
        )
        search_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Entry(
            search_wrap,
            textvariable=self._medal_search_var,
            bg=BG_INPUT,
            fg=FG_MAIN,
            insertbackground=ACCENT,
            font=FONT_BODY,
            relief=tk.FLAT,
            bd=0
        ).pack(fill=tk.X, padx=10, pady=7)

        self._medal_search_var.trace_add(
            "write",
            self._on_medal_search_changed
        )

        tk.Button(
            search_row,
            text="清空",
            command=lambda: self._medal_search_var.set(""),
            bg=BTN_NEUTRAL,
            fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL,
            relief=tk.FLAT,
            padx=11,
            pady=5,
            cursor="hand2",
            bd=0
        ).pack(side=tk.LEFT, padx=(7, 0))

        tk.Button(
            search_row,
            text="刷新",
            command=lambda: self._load_medals(force=True),
            bg=BTN_INFO,
            fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL,
            relief=tk.FLAT,
            padx=11,
            pady=5,
            cursor="hand2",
            bd=0
        ).pack(side=tk.LEFT, padx=(7, 0))

        list_wrap = tk.Frame(
            parent,
            bg=BG_PANEL,
            highlightthickness=1,
            highlightbackground=BG_BORDER
        )
        list_wrap.pack(fill=tk.BOTH, expand=True, padx=12, pady=(2, 5))

        canvas, inner = self._create_scroll_area(list_wrap, BG_PANEL)

        self._medal_canvas = canvas
        self._medal_list_inner = inner

        self._medal_status_lbl = tk.Label(
            parent,
            text="正在加载勋章列表...",
            fg=FG_SUB,
            bg=BG_MAIN,
            font=FONT_SMALL,
            anchor=tk.W,
            justify=tk.LEFT
        )
        self._medal_status_lbl.pack(fill=tk.X, padx=14, pady=(2, 8))

    def _on_medal_search_changed(self, *args):
        if self.destroyed:
            return

        if self._medal_search_after_id:
            self._safe_after_cancel(self._medal_search_after_id)
            self._medal_search_after_id = None

        self._medal_search_after_id = self._safe_after(
            250,
            self._render_medal_list
        )

    def _set_medal_status(self, text, color=FG_SUB):
        self._set_label(self._medal_status_lbl, text=text, fg=color)

    def _load_medals(self, force=False):
        if self.destroyed:
            return

        if not api_get_all_medals:
            self._set_medal_status(
                "auth 模块未提供勋章接口",
                BTN_DANGER
            )
            return

        if not account.has_login():
            self._set_medal_status("请先登录后再选择勋章", WARN)
            self._medal_last_kw = None
            self._render_medal_list(force=True)
            return

        if not force and _MEDAL_CACHE.get("loaded"):
            self._medal_items = _MEDAL_CACHE.get("items") or []
            self._prepare_medal_search_keys()
            self._medal_last_kw = None
            self._render_medal_list(force=True)
            self._set_medal_status(
                f"共 {len(self._medal_items)} 枚勋章（已缓存）",
                ACCENT
            )
            return

        if _MEDAL_CACHE.get("loading"):
            self._set_medal_status("正在加载中...", WARN)
            return

        _MEDAL_CACHE["loading"] = True
        self._set_medal_status("正在加载勋章列表...", WARN)

        def _worker():
            loop = asyncio.new_event_loop()

            try:
                result = loop.run_until_complete(api_get_all_medals())
                if not isinstance(result, dict):
                    result = {
                        "ok": False,
                        "msg": "接口返回格式错误",
                        "items": []
                    }
            except Exception as e:
                result = {"ok": False, "msg": str(e), "items": []}
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

            _MEDAL_CACHE["loading"] = False

            if result.get("ok"):
                _MEDAL_CACHE["items"] = result.get("items", []) or []
                _MEDAL_CACHE["loaded"] = True

            self._safe_after(0, lambda: self._on_medals_loaded(result))

        threading.Thread(
            target=_worker,
            daemon=True,
            name="medal-fetch"
        ).start()

    def _prepare_medal_search_keys(self):
        for medal in self._medal_items:
            try:
                name = (
                    medal.get("target_name")
                    or medal.get("uname")
                    or ""
                ).lower()
                medal_name = (
                    medal.get("medal_name") or ""
                ).lower()
                medal["_search_key"] = name + " " + medal_name
            except Exception:
                medal["_search_key"] = ""

    def _on_medals_loaded(self, result):
        if self.destroyed or not self._safe_exists():
            return

        if not result.get("ok"):
            self._set_medal_status(
                f"加载失败：{result.get('msg', '')}",
                BTN_DANGER
            )
            self._medal_items = []
            self._medal_last_kw = None
            self._render_medal_list(force=True)
            return

        self._medal_items = result.get("items", []) or []
        self._prepare_medal_search_keys()
        self._medal_last_kw = None
        self._render_medal_list(force=True)
        self._set_medal_status(
            f"共 {len(self._medal_items)} 枚勋章",
            ACCENT
        )

    def _render_medal_list(self, force=False):
        self._medal_search_after_id = None

        if self.destroyed:
            return

        if not self._exists(self._medal_list_inner):
            return

        try:
            kw = (self._medal_search_var.get() or "").strip().lower()
        except Exception:
            kw = ""

        if (
            not force
            and kw == self._medal_last_kw
            and self._medal_list_inner.winfo_children()
        ):
            return

        self._medal_last_kw = kw

        for widget in self._medal_list_inner.winfo_children():
            widget.destroy()

        if not account.has_login():
            tk.Label(
                self._medal_list_inner,
                text="请先登录账号",
                fg=FG_SUB,
                bg=BG_PANEL,
                font=FONT_BODY
            ).pack(pady=40)
            return

        if not self._medal_items:
            tk.Label(
                self._medal_list_inner,
                text="暂无粉丝团勋章",
                fg=FG_SUB,
                bg=BG_PANEL,
                font=FONT_BODY
            ).pack(pady=40)
            return

        matched = []
        for medal in self._medal_items:
            if kw:
                key = medal.get("_search_key", "")
                if kw not in key:
                    continue
            matched.append(medal)

        total = len(matched)

        if total == 0:
            tk.Label(
                self._medal_list_inner,
                text=f"没有匹配“{kw}”的勋章",
                fg=FG_SUB,
                bg=BG_PANEL,
                font=FONT_BODY
            ).pack(pady=40)
            return

        for medal in matched[:self._medal_max_render]:
            self._build_medal_row(medal)

        if total > self._medal_max_render:
            tk.Label(
                self._medal_list_inner,
                text=(
                    f"还有 {total - self._medal_max_render} 枚未显示，"
                    "请缩小搜索范围"
                ),
                fg=FG_DIM,
                bg=BG_PANEL,
                font=FONT_SMALL,
                pady=10
            ).pack(fill=tk.X)

        if kw:
            self._set_medal_status(
                f"匹配 {total} / {len(self._medal_items)} 枚",
                ACCENT
            )

        try:
            self._medal_canvas.yview_moveto(0)
        except Exception:
            pass

    def _build_medal_row(self, medal):
        row_idx = len(self._medal_list_inner.winfo_children())
        bg = BG_CARD if row_idx % 2 == 0 else BG_PANEL

        row = tk.Frame(self._medal_list_inner, bg=bg)
        row.pack(fill=tk.X, padx=3, pady=2)

        border = _int_to_hex(medal.get("medal_color_border", 0))
        start = _int_to_hex(medal.get("medal_color_start", 0))

        badge_wrap = tk.Frame(row, bg=border, width=120, height=36)
        badge_wrap.pack(side=tk.LEFT, padx=(9, 7), pady=9)
        badge_wrap.pack_propagate(False)

        badge = tk.Frame(badge_wrap, bg=start)
        badge.pack(fill=tk.BOTH, expand=True, padx=2, pady=2)

        medal_name = medal.get("medal_name", "未知勋章")
        medal_level = medal.get("level", 0)

        tk.Label(
            badge,
            text=f"{medal_name}  Lv{medal_level}",
            fg=_pick_text_color(start),
            bg=start,
            font=FONT_SMALL,
            anchor=tk.CENTER
        ).pack(fill=tk.BOTH, expand=True)

        info_col = tk.Frame(row, bg=bg)
        info_col.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True,
            padx=(3, 5),
            pady=7
        )

        uname = (
            medal.get("target_name")
            or medal.get("uname")
            or "未知主播"
        )

        tk.Label(
            info_col,
            text=uname,
            fg=FG_MAIN,
            bg=bg,
            font=FONT_BODY,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=420
        ).pack(fill=tk.X, anchor=tk.W)

        intimacy = medal.get("intimacy", 0) or 0
        next_int = medal.get("next_intimacy", 0) or 0
        feed = medal.get("today_feed", 0) or 0
        day_limit = medal.get("day_limit", 0) or 0
        room_id = medal.get("roomid", 0) or 0

        parts = [f"亲密度 {intimacy}"]
        if next_int:
            parts.append(f"下一等级 {next_int}")
        if day_limit:
            parts.append(f"今日 {feed}/{day_limit}")
        if room_id:
            parts.append(f"房间 {room_id}")

        tk.Label(
            info_col,
            text="  |  ".join(parts),
            fg=FG_SUB,
            bg=bg,
            font=FONT_TINY,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=420
        ).pack(fill=tk.X, pady=(3, 0))

        right = tk.Frame(row, bg=bg)
        right.pack(side=tk.RIGHT, padx=(3, 9))

        lit = medal.get("is_lighted", 0)

        tk.Label(
            right,
            text="已点亮" if lit else "未点亮",
            fg=ACCENT if lit else FG_SUB,
            bg=bg,
            font=FONT_TINY
        ).pack(pady=(0, 5))

        medal_id = medal.get("medal_id", 0)

        btn = tk.Button(
            right,
            text="佩戴",
            bg=BTN_INFO,
            fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL,
            relief=tk.FLAT,
            bd=0,
            padx=12,
            pady=4,
            cursor="hand2"
        )

        btn.config(
            command=lambda mid=medal_id, b=btn: self._wear_medal(mid, b)
        )

        btn.pack()

    def _wear_medal(self, medal_id, btn):
        if self.destroyed:
            return

        if not api_wear_medal or not medal_id:
            self._set_medal_status(
                "无法佩戴：勋章接口不可用",
                BTN_DANGER
            )
            return

        try:
            if btn.winfo_exists():
                btn.config(state=tk.DISABLED, text="佩戴中...")
        except Exception:
            pass

        self._set_medal_status(
            f"正在佩戴勋章 {medal_id}...",
            WARN
        )

        def _worker():
            loop = asyncio.new_event_loop()

            try:
                result = loop.run_until_complete(api_wear_medal(medal_id))
                if not isinstance(result, dict):
                    result = {"ok": False, "msg": "接口返回格式错误"}
            except Exception as e:
                result = {"ok": False, "msg": str(e)}
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

            self._safe_after(0, lambda: self._on_wear_done(result, btn))

        threading.Thread(
            target=_worker,
            daemon=True,
            name="medal-wear"
        ).start()

    def _on_wear_done(self, result, btn):
        if self.destroyed or not self._safe_exists():
            return

        if result.get("ok"):
            self._set_medal_status(
                f"佩戴成功：{result.get('msg', '')}",
                ACCENT
            )
            try:
                if btn.winfo_exists():
                    btn.config(
                        state=tk.NORMAL,
                        text="已佩戴",
                        bg=BTN_NEUTRAL
                    )
            except Exception:
                pass
        else:
            self._set_medal_status(
                f"佩戴失败：{result.get('msg', '')}",
                BTN_DANGER
            )
            try:
                if btn.winfo_exists():
                    btn.config(
                        state=tk.NORMAL,
                        text="佩戴",
                        bg=BTN_INFO
                    )
            except Exception:
                pass

    # =========================================================
    # Tab 3：高级功能
    # =========================================================

    def _build_advanced_tab(self, parent):
        canvas, inner = self._create_scroll_area(parent, BG_MAIN)

        self.advanced_canvas = canvas

        self._like_entry_status_lbl = self._make_card(
            inner,
            title="点赞管理",
            desc="UA 管理、手动点赞、自动点赞",
            btn_text="打开点赞面板",
            on_click=self._open_like_panel,
            btn_color=BTN_PRIMARY,
            btn_hover=BTN_PRIMARY_HOVER
        )

        self._rp_entry_status_lbl = self._make_card(
            inner,
            title="红包管理",
            desc="自动抢红包、天选时刻、中奖记录",
            btn_text="打开红包面板",
            on_click=self._open_red_packet_panel,
            btn_color=BTN_INFO,
            btn_hover=BTN_INFO_HOVER
        )

        self._ai_status_lbl = self._make_card(
            inner,
            title="AI 自动回复",
            desc="人设、API、目标房间、回复频率及字数限制",
            btn_text="打开 AI 配置",
            on_click=self._open_ai_config,
            btn_color=BTN_INFO,
            btn_hover=BTN_INFO_HOVER
        )

        tk.Frame(inner, bg=BG_MAIN, height=16).pack(fill=tk.X)

        self._refresh_ai_status()

    def _make_card(
        self,
        parent,
        title,
        desc,
        btn_text,
        on_click,
        btn_color=BTN_INFO,
        btn_hover=BTN_INFO_HOVER
    ):
        card = tk.Frame(
            parent,
            bg=BG_CARD,
            highlightthickness=1,
            highlightbackground=BG_BORDER
        )
        card.pack(fill=tk.X, padx=14, pady=(10, 1))

        content = tk.Frame(card, bg=BG_CARD)
        content.pack(fill=tk.X, padx=16, pady=13)

        top = tk.Frame(content, bg=BG_CARD)
        top.pack(fill=tk.X)

        title_lbl = tk.Label(
            top,
            text=title,
            fg=FG_MAIN,
            bg=BG_CARD,
            font=FONT_HEAD,
            anchor=tk.W,
            justify=tk.LEFT
        )
        title_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        status_lbl = tk.Label(
            top,
            text="",
            fg=FG_SUB,
            bg=BG_CARD,
            font=FONT_SMALL,
            anchor=tk.E
        )
        status_lbl.pack(side=tk.RIGHT, padx=(8, 0))

        desc_lbl = tk.Label(
            content,
            text=desc,
            fg=FG_SUB,
            bg=BG_CARD,
            font=FONT_SMALL,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=680
        )
        desc_lbl.pack(fill=tk.X, pady=(7, 11))

        self._card_desc_labels.append(desc_lbl)

        button_row = tk.Frame(content, bg=BG_CARD)
        button_row.pack(fill=tk.X)

        tk.Button(
            button_row,
            text=btn_text,
            command=on_click,
            bg=btn_color,
            fg="#ffffff",
            activebackground=btn_hover,
            activeforeground="#ffffff",
            font=FONT_BTN,
            relief=tk.FLAT,
            bd=0,
            padx=16,
            pady=7,
            cursor="hand2"
        ).pack(side=tk.RIGHT)

        return status_lbl

    # =========================================================
    # 状态刷新
    # =========================================================

    def _refresh_entry_status(self):
        if self.destroyed:
            return

        # ---------- 账号信息动态刷新 ----------
        try:
            cur_sig = _account_signature()
            if (
                cur_sig is not None
                and self._last_account_sig is not None
                and cur_sig != self._last_account_sig
            ):
                self._last_account_sig = cur_sig
                self._refresh()
            elif cur_sig is not None and self._last_account_sig is None:
                self._last_account_sig = cur_sig
        except Exception as e:
            log_err(f"账号签名检查失败: {e}")

        # ---------- 点赞 / 自动点赞 ----------
        # 状态仅显示文字，不再拼接房间数量
        lk_text, lk_color = "未启用", FG_SUB
        auto_running = False
        monitor_running = False
        monitor_preparing = False
        monitor_prepared = 0
        monitor_total = 0
        monitor_count = 0
        has_rooms = True
        current_room = None
        pending_count = 0

        try:
            from like_report import auto_like_manager
            auto_running = auto_like_manager.is_enabled()
        except Exception:
            auto_running = False

        try:
            gp_mod = _get_like_panel_status_module()
            if gp_mod is not None:
                try:
                    mon = gp_mod.global_monitor_status()
                    if mon.get("preparing"):
                        monitor_preparing = True
                        monitor_prepared = int(
                            mon.get("prepared_count", 0))
                        monitor_total = int(mon.get("total_count", 0))
                    elif mon.get("running"):
                        monitor_running = True
                        monitor_count = len(
                            mon.get("selected_rids", []))
                    has_rooms = bool(mon.get("has_rooms", True))
                except Exception:
                    pass
                try:
                    auto = gp_mod.global_auto_like_status()
                    current_room = auto.get("current_room")
                    pending_count = len(auto.get("pending", []))
                except Exception:
                    pass
        except Exception:
            pass

        if not has_rooms:
            lk_text = "未找到房间配置"
            lk_color = BTN_DANGER
        elif monitor_preparing:
            lk_text = "准备中"
            lk_color = WARN
        elif monitor_running:
            lk_text = "监控中"
            lk_color = ACCENT
        elif current_room:
            lk_text = "自动点赞中"
            lk_color = ACCENT
        elif auto_running:
            lk_text = "运行中"
            lk_color = ACCENT
        elif pending_count > 0:
            lk_text = "排队中"
            lk_color = WARN
        else:
            lk_text = "未启用"
            lk_color = FG_SUB

        self._set_label(
            self._like_entry_status_lbl,
            text=lk_text,
            fg=lk_color
        )

        # ---------- 红包 ----------
        try:
            from red_packet import red_packet_manager

            if red_packet_manager.is_enabled():
                rp_text, rp_color = "运行中", ACCENT
            elif red_packet_manager.is_pref_enabled():
                rp_text, rp_color = "已开启，等待登录", WARN
            else:
                rp_text, rp_color = "未开启", FG_SUB
        except Exception:
            rp_text, rp_color = "读取失败", BTN_DANGER

        self._set_label(
            self._rp_entry_status_lbl,
            text=rp_text,
            fg=rp_color
        )

        # ---------- AI ----------
        self._refresh_ai_status()

        try:
            self._entry_status_after_id = self._safe_after(
                2000,
                self._refresh_entry_status
            )
        except Exception:
            pass

    def _refresh_ai_status(self):
        try:
            from ai_reply import load_config

            cfg = load_config() or {}
            enabled = bool(cfg.get("enabled"))

            running = False
            try:
                from ai_reply import ai_reply_manager
                running = ai_reply_manager.is_enabled()
            except Exception:
                pass

            targets = cfg.get("target_rooms") or []
            target_text = (
                f"目标 {len(targets)} 间"
                if targets else "全部房间"
            )

            if running:
                text, color = f"运行中 · {target_text}", ACCENT
            elif enabled:
                text, color = f"已配置，未启动 · {target_text}", WARN
            else:
                text, color = "未开启", FG_SUB
        except Exception:
            text, color = "读取失败", BTN_DANGER

        self._set_label(
            getattr(self, "_ai_status_lbl", None),
            text=text,
            fg=color
        )

    # =========================================================
    # 房间列表
    # =========================================================

    def _get_rooms_for_like(self):
        """供点赞面板读取房间列表。使用 self._root，账号对话框关闭后仍可用。"""
        rooms = []

        try:
            root = getattr(self, "_root", None)
            if root is None or not root.winfo_exists():
                return rooms

            room_ids = getattr(root, "room_ids", []) or []
            rooms_state = getattr(root, "rooms_state", {}) or {}

            for rid in room_ids:
                state = rooms_state.get(rid, {}) or {}

                rooms.append({
                    "room_id": rid,
                    "anchor_name": (
                        state.get("anchor_name", "") or ""
                    ),
                    "anchor_uid": (
                        state.get("anchor_uid", 0) or 0
                    )
                })
        except Exception as e:
            log_err(f"获取房间列表失败: {e}")

        return rooms

    # =========================================================
    # 独立功能面板
    # =========================================================

    def _open_like_panel(self):
        if self.destroyed:
            return

        # 已打开 → lift
        if self._like_panel is not None:
            try:
                win = getattr(self._like_panel, "win", None)
                if win is not None and win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    try:
                        win.focus_force()
                    except Exception:
                        pass
                    return
            except Exception:
                pass
            self._like_panel = None

        LikePanel = _load_like_panel_class()

        if LikePanel is None:
            self._safe_msgbox(
                "showerror",
                "错误",
                "无法加载点赞面板：未找到 like_panel 模块。\n"
                "请确认存在 ui/like_panel.py 或 ui/dialogs/like_panel.py",
            )
            return

        try:
            panel = LikePanel(
                self._root,
                room_provider=self._get_rooms_for_like,
            )
            self._like_panel = panel
        except Exception as e:
            log_err(f"打开点赞面板失败: {e}")
            self._safe_msgbox("showerror", "错误", str(e))

    def _open_red_packet_panel(self):
        if self.destroyed:
            return

        try:
            from .red_packet_panel import RedPacketPanel
        except Exception as e:
            self._safe_msgbox(
                "showerror", "错误",
                f"无法加载红包面板：{e}"
            )
            return

        try:
            RedPacketPanel(self.win)
        except Exception as e:
            log_err(f"打开红包面板失败: {e}")
            self._safe_msgbox("showerror", "错误", str(e))

    def _open_ai_config(self):
        if self.destroyed:
            return

        try:
            from .ai_config_dialog import AIConfigDialog
        except Exception as e:
            self._safe_msgbox(
                "showerror", "错误",
                f"无法加载 AI 配置：{e}"
            )
            return

        try:
            AIConfigDialog(self.win, on_saved=self._refresh_ai_status)
        except Exception as e:
            log_err(f"打开 AI 配置失败: {e}")
            self._safe_msgbox("showerror", "错误", str(e))

    # =========================================================
    # 底部操作栏
    # =========================================================

    def _build_bottom_bar(self):
        bottom = tk.Frame(self.win, bg=BG_MAIN)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=20, pady=(5, 16))

        left = tk.Frame(bottom, bg=BG_MAIN)
        left.pack(side=tk.LEFT)

        right = tk.Frame(bottom, bg=BG_MAIN)
        right.pack(side=tk.RIGHT)

        tk.Button(
            left,
            text="添加账号",
            command=self._add_account,
            bg=BTN_PRIMARY,
            fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN,
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
            bd=0
        ).pack(side=tk.LEFT, padx=(0, 7))

        tk.Button(
            left,
            text="重新登录",
            command=self._relogin,
            bg=BTN_INFO,
            fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN,
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
            bd=0
        ).pack(side=tk.LEFT)

        tk.Button(
            right,
            text="关闭",
            command=self._close,
            bg=BTN_NEUTRAL,
            fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN,
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
            bd=0
        ).pack(side=tk.RIGHT)

        tk.Button(
            right,
            text="退出登录",
            command=self._logout_current,
            bg=BTN_DANGER,
            fg="#ffffff",
            activebackground=BTN_DANGER_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN,
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
            bd=0
        ).pack(side=tk.RIGHT, padx=(0, 7))

    # =========================================================
    # 头像加载
    # =========================================================

    def _load_avatar(self, url, label, size):
        if not url or self.destroyed:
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

        def _worker():
            try:
                img = avatar_cache.load_image(url)
                if img is None:
                    return

                resized = img.resize((size, size), Image.LANCZOS)

                def _apply():
                    if self.destroyed:
                        return

                    try:
                        if not self.win.winfo_exists():
                            return
                        if not label.winfo_exists():
                            return

                        photo = ImageTk.PhotoImage(
                            resized,
                            master=self.win
                        )

                        self._photos[key] = photo

                        label.config(image=photo, text="")
                    except Exception:
                        pass

                self._safe_after(0, _apply)
            except Exception as e:
                log(f"账号头像加载失败: {e}", "WARN", show=False)
            finally:
                self._pending.discard(key)

        threading.Thread(
            target=_worker,
            daemon=True,
            name="account-avatar"
        ).start()

    # =========================================================
    # 账号操作
    # =========================================================

    def _add_account(self):
        cb = self.callbacks.get("login")
        self._close()

        if cb:
            try:
                cb()
            except Exception as e:
                log_err(f"添加账号回调异常: {e}")

    def _relogin(self):
        cb = self.callbacks.get("login")
        self._close()

        if cb:
            try:
                cb()
            except Exception as e:
                log_err(f"重新登录回调异常: {e}")

    def _switch(self, mid):
        cb = self.callbacks.get("switch")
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

        data = account.load_accounts() or {}
        accounts = data.get("accounts", {}) or {}

        acc = accounts.get(cur_mid, {})

        uname = (
            acc.get("uname")
            or account.account_info.get("uname")
            or f"UID {cur_mid}"
        )

        ok = self._safe_msgbox(
            "askyesno",
            "退出登录",
            (
                f"确定退出账号 {uname}？\n\n"
                "该账号将从当前保存列表移除，"
                "并执行程序原有的退出登录流程。"
            ),
            default=False
        )

        if not ok:
            return

        cb = self.callbacks.get("logout")

        if not cb:
            self._safe_msgbox(
                "showerror",
                "错误",
                (
                    "程序未注入 logout 回调。\n"
                    "请检查 main.py 中 AccountDialog "
                    "的 callbacks 是否包含 logout。"
                )
            )
            return

        self._close()

        try:
            cb()
        except Exception as e:
            log_err(f"退出登录回调异常: {e}")