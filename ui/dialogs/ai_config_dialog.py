# -*- coding: utf-8 -*-
"""AI 自动回复配置对话框（tkinter，多 API 端点 + 模型列表自动读取）

修复（本次）：
- 读取模型 / 测试连接：后台线程不再直接调 Tkinter 的 after，
  改为后台线程只写结果 dict，主线程用 win.after 轮询，彻底消除
  「后台线程跨线程操作 Tk → 回调被静默吞掉 / RuntimeError」的问题。
- 读取模型 30 秒兜底、测试连接 60 秒兜底，卡死也会明确提示超时。
- 后台线程显式 asyncio.set_event_loop(loop)，避免个别 SDK 拿错 loop。
- _on_models_fetched 用 configure(values=...) 设置下拉项，兼容性更好。

其他保留：
- 打开时先 invalidate_cache()，确保读到 ai_reply_config.json 最新内容。
- 所有默认值统一从 ai_reply._DEFAULT_CONFIG 读取，避免与后端漂移。
- context_size / trigger_only_on 默认值与后端一致。
- 保存后立刻 load_config 校验，确保写入成功。
- 提示文案不含表情符号（✅ ❌ ⚠️），改为纯文字。
"""
import asyncio
import threading
import time
import tkinter as tk
from tkinter import ttk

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
)
from .ttk_style import _center, _ensure_dialog_style
from .safe_mixin import _SafeToplevelMixin


class AIConfigDialog(_SafeToplevelMixin):
    # 后台任务兜底超时（秒）
    FETCH_MODELS_TIMEOUT = 30
    TEST_CONNECTION_TIMEOUT = 60

    def __init__(self, parent, on_saved=None):
        self.destroyed = False
        self._on_saved_cb = on_saved
        self._endpoint_cards = []

        # ---------- 读配置（强制读最新） ----------
        try:
            from ai_reply import (
                load_config, get_available_rooms, pick_model,
                invalidate_cache, _DEFAULT_PERSONA, _DEFAULT_CONFIG,
            )
            invalidate_cache()          # 忽略旧缓存，强制读盘
            _cfg = load_config()
            _avail_rooms = get_available_rooms()
            self._pick_model = pick_model
            self._default_persona = _DEFAULT_PERSONA
            self._defaults = dict(_DEFAULT_CONFIG)
        except Exception as e:
            log_err(f"加载 AI 配置失败: {e}")
            _cfg = {}
            _avail_rooms = []
            self._pick_model = lambda ep: ep.get("current_model", "")
            self._default_persona = ""
            self._defaults = {}

        # 用后端默认值做 fallback，保证 UI 与后端字段一致
        self._cfg = dict(self._defaults)
        self._cfg.update(_cfg or {})

        # ---------- 房间勾选状态 ----------
        _targets = []
        for r in (self._cfg.get("target_rooms") or []):
            try:
                _targets.append(int(r))
            except Exception:
                pass
        _all_rooms = list(dict.fromkeys(list(_avail_rooms) + _targets))
        self._all_rooms = _all_rooms
        self._available_rooms = list(_avail_rooms)
        self._room_vars = {}
        _target_set = set(_targets)

        # ---------- 窗口 ----------
        self.win = tk.Toplevel(parent)
        self.win.title("AI 自动回复（梦依依OVO）")
        self.win.configure(bg=BG_MAIN)
        try:
            self.win.transient(parent)
        except Exception:
            pass
        _center(self.win, 720, 900)
        self.win.minsize(640, 600)
        _ensure_dialog_style()

        # 标题
        tk.Label(self.win, text="AI 自动回复（梦依依OVO）",
                 fg=ACCENT, bg=BG_MAIN, font=FONT_TITLE).pack(
            anchor=tk.W, padx=20, pady=(14, 2))
        tk.Label(self.win,
                 text="支持多 API 端点，任一可用即生效；模型列表自动读取",
                 fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL).pack(
            anchor=tk.W, padx=20, pady=(0, 8))

        # 总开关
        self._enable_var = tk.BooleanVar(
            value=bool(self._cfg.get("enabled")))
        row0 = tk.Frame(self.win, bg=BG_MAIN)
        row0.pack(fill=tk.X, padx=20, pady=(0, 6))
        tk.Checkbutton(
            row0, text="启用 AI 自动回复", variable=self._enable_var,
            bg=BG_MAIN, fg=FG_MAIN, selectcolor=BG_INPUT,
            activebackground=BG_MAIN, activeforeground=ACCENT,
            font=FONT_BODY, bd=0, highlightthickness=0,
        ).pack(side=tk.LEFT)

        # ---------- 滚动主体 ----------
        wrap = tk.Frame(self.win, bg=BG_MAIN)
        wrap.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 4))

        canvas = tk.Canvas(wrap, bg=BG_MAIN, highlightthickness=0, bd=0)
        sb = tk.Scrollbar(
            wrap, orient=tk.VERTICAL, command=canvas.yview,
            bg=BG_PANEL, troughcolor=BG_PANEL,
            activebackground=BG_BORDER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        self._inner = tk.Frame(canvas, bg=BG_MAIN)
        self._inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        _wid = canvas.create_window((0, 0), window=self._inner, anchor=tk.NW)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfigure(_wid, width=e.width))

        # ---------- API 端点 ----------
        api_header = tk.Frame(self._inner, bg=BG_MAIN)
        api_header.pack(fill=tk.X, padx=4, pady=(6, 2))
        tk.Label(api_header, text="API 端点", fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_HEAD).pack(side=tk.LEFT)
        tk.Button(
            api_header, text="＋ 添加端点", command=self._on_add_endpoint,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=12, pady=3, cursor="hand2").pack(side=tk.RIGHT)

        tk.Label(self._inner,
                 text="按顺序逐个尝试；任一成功即返回，全部失败才放弃",
                 fg=FG_DIM, bg=BG_MAIN, font=FONT_TINY).pack(
            anchor=tk.W, padx=6, pady=(0, 4))

        self._ep_container = tk.Frame(self._inner, bg=BG_MAIN)
        self._ep_container.pack(fill=tk.X, padx=0, pady=(0, 8))

        # 加载已有端点（配置里为空时给个占位默认）
        _eps = self._cfg.get("api_endpoints") or []
        if not _eps:
            _eps = [{
                "api_base": "https://api.deepseek.com/v1",
                "api_key": "", "models": [], "current_model": "",
                "enabled": True,
            }]
        for ep in _eps:
            if isinstance(ep, dict):
                self._add_endpoint_card(ep)
        self._renumber_cards()

        # ---------- 全局参数（默认值全部从 _defaults 取） ----------
        tk.Label(self._inner, text="全局参数", fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_HEAD).pack(anchor=tk.W, padx=4, pady=(8, 2))

        self._temp_spin = self._add_spin(
            self._inner, "温度", 0.0, 2.0, 0.1,
            self._cfg_num("temperature", float, 0.9))
        self._max_tokens_spin = self._add_spin(
            self._inner, "max_tokens", 10, 2000, 10,
            self._cfg_num("max_tokens", int, 80))
        self._prob_spin = self._add_spin(
            self._inner, "回复概率", 0.0, 1.0, 0.05,
            self._cfg_num("reply_probability", float, 0.3))
        self._min_interval_spin = self._add_spin(
            self._inner, "最小间隔(秒)", 0, 3600, 5,
            self._cfg_num("min_interval", int, 60))
        self._max_per_hour_spin = self._add_spin(
            self._inner, "每小时上限", 1, 200, 1,
            self._cfg_num("max_per_hour", int, 20))
        self._max_chars_spin = self._add_spin(
            self._inner, "字数上限", 5, 200, 1,
            self._cfg_num("max_chars", int, 40))
        self._ctx_spin = self._add_spin(
            self._inner, "上下文条数", 1, 100, 1,
            self._cfg_num("context_size", int, 10))

        # 触发事件（默认值与后端一致）
        _trig = self._cfg.get("trigger_only_on") or [
            "danmu", "gift", "sc"]
        self._chk_danmu = tk.BooleanVar(value=("danmu" in _trig))
        self._chk_gift = tk.BooleanVar(value=("gift" in _trig))
        self._chk_sc = tk.BooleanVar(value=("sc" in _trig))
        self._add_check_group(self._inner, "触发事件", [
            ("弹幕", self._chk_danmu),
            ("礼物", self._chk_gift),
            ("SC", self._chk_sc)])

        # 触发关键词 / SESSDATA
        self._kw_entry = self._add_entry(
            self._inner, "触发关键词",
            ",".join(self._cfg.get("trigger_keywords") or []),
            ph="留空=不限制，多个用逗号分隔")
        self._sessdata_entry = self._add_entry(
            self._inner, "SESSDATA",
            self._cfg.get("sessdata", ""),
            show="●", ph="留空=自动从账号模块读取")

        # ---------- 目标房间 ----------
        tk.Label(self._inner, text="目标房间（勾选启用 AI 的房间）",
                 fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL).pack(
            anchor=tk.W, padx=4, pady=(10, 2))
        room_wrap = tk.Frame(self._inner, bg=BG_INPUT,
                             highlightthickness=1,
                             highlightbackground=BG_BORDER)
        room_wrap.pack(fill=tk.X, padx=4, pady=(0, 2))

        if not _all_rooms:
            tk.Label(room_wrap, text="暂无已添加的房间（先添加直播间）",
                     fg=FG_DIM, bg=BG_INPUT, font=FONT_SMALL).pack(
                anchor=tk.W, padx=10, pady=8)
        else:
            grid = tk.Frame(room_wrap, bg=BG_INPUT)
            grid.pack(fill=tk.X, padx=6, pady=6)
            for i, rid in enumerate(_all_rooms):
                var = tk.BooleanVar(value=(rid in _target_set))
                self._room_vars[rid] = var
                in_list = rid in self._available_rooms
                label = f"房间 {rid}"
                if not in_list:
                    label += "（已不在监听列表）"
                tk.Checkbutton(
                    grid, text=label, variable=var,
                    bg=BG_INPUT, fg=FG_MAIN, selectcolor=BG_PANEL,
                    activebackground=BG_INPUT, activeforeground=ACCENT,
                    font=FONT_SMALL, bd=0, highlightthickness=0,
                ).grid(row=i // 2, column=i % 2, sticky="w",
                       padx=(4, 16), pady=2)

        tk.Label(self._inner,
                 text="说明：不勾选任何房间 = 对所有房间生效",
                 fg=FG_DIM, bg=BG_MAIN, font=FONT_TINY).pack(
            anchor=tk.W, padx=6, pady=(0, 6))

        # ---------- 人设 ----------
        tk.Label(self._inner, text="人设", fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL).pack(anchor=tk.W, padx=4, pady=(8, 2))
        pw = tk.Frame(self._inner, bg=BG_INPUT, highlightthickness=1,
                      highlightbackground=BG_BORDER)
        pw.pack(fill=tk.X, padx=4, pady=(0, 8))
        self._persona_text = tk.Text(
            pw, bg=BG_INPUT, fg=FG_MAIN, insertbackground=ACCENT,
            font=FONT_BODY, height=8, wrap=tk.WORD,
            relief=tk.FLAT, bd=0, padx=8, pady=6)
        self._persona_text.pack(fill=tk.X)
        self._persona_text.insert(
            "1.0", self._cfg.get("persona") or self._default_persona)

        # ---------- 底部按钮 ----------
        bar = tk.Frame(self.win, bg=BG_MAIN)
        bar.pack(fill=tk.X, padx=16, pady=(4, 4))

        self._btn_test = tk.Button(
            bar, text="测试连接", command=self._on_test,
            bg=BTN_INFO, fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=14, pady=6, cursor="hand2")
        self._btn_test.pack(side=tk.LEFT)

        self._btn_default = tk.Button(
            bar, text="恢复默认人设", command=self._on_load_default,
            bg=BTN_NEUTRAL, fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=14, pady=6, cursor="hand2")
        self._btn_default.pack(side=tk.LEFT, padx=(6, 0))

        self._btn_save = tk.Button(
            bar, text="保存并应用", command=self._on_save,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=18, pady=6, cursor="hand2")
        self._btn_save.pack(side=tk.RIGHT)

        self._btn_cancel = tk.Button(
            bar, text="取消", command=self._close,
            bg=BTN_NEUTRAL, fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=18, pady=6, cursor="hand2")
        self._btn_cancel.pack(side=tk.RIGHT, padx=(0, 6))

        # 状态标签
        self._status_lbl = tk.Label(
            self.win, text="", fg=FG_SUB, bg=BG_MAIN,
            font=FONT_SMALL, anchor=tk.W, justify=tk.LEFT,
            wraplength=680)
        self._status_lbl.pack(fill=tk.X, padx=20, pady=(0, 10))

        self.win.protocol("WM_DELETE_WINDOW", self._close)

    # ============================================================
    #  配置默认值辅助
    # ============================================================
    def _cfg_num(self, key, cast, fallback):
        try:
            return cast(self._cfg.get(
                key, self._defaults.get(key, fallback)))
        except Exception:
            return fallback

    # ============================================================
    #  端点卡片
    # ============================================================
    def _add_endpoint_card(self, ep_data):
        card = {
            "models": list(ep_data.get("models") or []),
        }
        frame = tk.Frame(self._ep_container, bg=BG_CARD,
                         highlightthickness=1,
                         highlightbackground=BG_BORDER)
        frame.pack(fill=tk.X, padx=4, pady=4)
        card["frame"] = frame

        top = tk.Frame(frame, bg=BG_CARD)
        top.pack(fill=tk.X, padx=10, pady=(8, 4))

        idx_lbl = tk.Label(top, text="#? ", fg=ACCENT, bg=BG_CARD,
                           font=FONT_HEAD)
        idx_lbl.pack(side=tk.LEFT)
        card["index_label"] = idx_lbl

        enable_var = tk.BooleanVar(
            value=bool(ep_data.get("enabled", True)))
        tk.Checkbutton(
            top, text="启用", variable=enable_var,
            bg=BG_CARD, fg=FG_MAIN, selectcolor=BG_INPUT,
            activebackground=BG_CARD, activeforeground=ACCENT,
            font=FONT_SMALL, bd=0, highlightthickness=0,
        ).pack(side=tk.LEFT, padx=(4, 0))
        card["enable_var"] = enable_var

        tk.Button(
            top, text="删除",
            command=lambda c=card: self._on_remove_endpoint(c),
            bg=BTN_DANGER, fg="#ffffff",
            activebackground=BTN_DANGER_HOVER,
            activeforeground="#ffffff",
            font=FONT_TINY, relief=tk.FLAT, bd=0,
            padx=10, pady=2, cursor="hand2").pack(side=tk.RIGHT)

        row1 = tk.Frame(frame, bg=BG_CARD)
        row1.pack(fill=tk.X, padx=10, pady=2)
        tk.Label(row1, text="API Base", fg=FG_SUB, bg=BG_CARD,
                 font=FONT_SMALL, width=9, anchor=tk.E).pack(side=tk.LEFT)
        base_entry = self._entry_in_row(
            row1, ep_data.get("api_base", ""),
            ph="https://api.xxx.com/v1")
        card["base_entry"] = base_entry

        row2 = tk.Frame(frame, bg=BG_CARD)
        row2.pack(fill=tk.X, padx=10, pady=2)
        tk.Label(row2, text="API Key", fg=FG_SUB, bg=BG_CARD,
                 font=FONT_SMALL, width=9, anchor=tk.E).pack(side=tk.LEFT)
        key_entry = self._entry_in_row(
            row2, ep_data.get("api_key", ""), show="●")
        card["key_entry"] = key_entry

        row3 = tk.Frame(frame, bg=BG_CARD)
        row3.pack(fill=tk.X, padx=10, pady=2)
        tk.Label(row3, text="模型", fg=FG_SUB, bg=BG_CARD,
                 font=FONT_SMALL, width=9, anchor=tk.E).pack(side=tk.LEFT)

        model_var = tk.StringVar(value=ep_data.get("current_model") or "")
        card["model_var"] = model_var
        combo = ttk.Combobox(
            row3, textvariable=model_var,
            values=card["models"], width=30,
            font=FONT_SMALL)
        combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))
        card["model_combo"] = combo

        tk.Button(
            row3, text="读取模型",
            command=lambda c=card: self._on_fetch_models(c),
            bg=BTN_INFO, fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_TINY, relief=tk.FLAT, bd=0,
            padx=10, pady=2, cursor="hand2").pack(side=tk.RIGHT)

        status_lbl = tk.Label(frame, text="", fg=FG_DIM, bg=BG_CARD,
                              font=FONT_TINY, anchor=tk.W)
        status_lbl.pack(fill=tk.X, padx=10, pady=(0, 6))
        card["status_label"] = status_lbl

        self._endpoint_cards.append(card)
        self._renumber_cards()
        return card

    def _on_add_endpoint(self):
        self._add_endpoint_card({
            "api_base": "",
            "api_key": "",
            "models": [],
            "current_model": "",
            "enabled": True,
        })

    def _on_remove_endpoint(self, card):
        try:
            card["frame"].destroy()
        except Exception:
            pass
        try:
            self._endpoint_cards.remove(card)
        except ValueError:
            pass
        self._renumber_cards()

    def _renumber_cards(self):
        for i, card in enumerate(self._endpoint_cards):
            try:
                card["index_label"].config(text=f"#{i+1} ")
            except Exception:
                pass

    # ============================================================
    #  读取模型（线程安全：后台只写 dict，主线程轮询）
    # ============================================================
    def _on_fetch_models(self, card):
        base = self._entry_value(card["base_entry"])
        key = self._entry_value(card["key_entry"])
        if not base:
            card["status_label"].config(
                text="请先填写 API Base", fg=BTN_DANGER)
            return
        if not key:
            card["status_label"].config(
                text="请先填写 API Key", fg=BTN_DANGER)
            return

        card["status_label"].config(
            text="正在读取模型列表…", fg=FG_SUB)

        # 后台线程只写这个 dict，主线程轮询读取，避免跨线程操作 Tk
        result = {"done": False, "ok": False, "data": None}

        def _worker():
            try:
                from ai_reply import fetch_models_from_api
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)   # 显式设置，避免 SDK 拿错 loop
                try:
                    ok, data = loop.run_until_complete(
                        fetch_models_from_api(base, key))
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass
            except Exception as e:
                ok, data = False, f"异常: {e}"
            result["ok"] = ok
            result["data"] = data
            result["done"] = True

        threading.Thread(target=_worker, daemon=True,
                         name="ai-fetch-models").start()

        start = time.time()
        timeout = self.FETCH_MODELS_TIMEOUT

        def _poll():
            if self.destroyed:
                return
            if result["done"]:
                self._on_models_fetched(
                    card, result["ok"], result["data"])
                return
            if time.time() - start > timeout:
                try:
                    card["status_label"].config(
                        text=f"读取超时（>{timeout}s），"
                             f"请检查网络、代理或 API Base 是否可达",
                        fg=BTN_DANGER)
                except Exception:
                    pass
                return
            try:
                self.win.after(100, _poll)
            except Exception:
                pass

        try:
            self.win.after(100, _poll)
        except Exception:
            pass

    def _on_models_fetched(self, card, ok, data):
        if self.destroyed:
            return
        if ok:
            card["models"] = list(data)
            try:
                card["model_combo"].configure(values=card["models"])
                cur = card["model_var"].get().strip()
                if not cur or cur not in card["models"]:
                    if card["models"]:
                        card["model_var"].set(card["models"][0])
                card["status_label"].config(
                    text=f"已读取 {len(card['models'])} 个模型",
                    fg=ACCENT)
            except Exception:
                pass
        else:
            try:
                card["status_label"].config(
                    text=f"读取失败: {data}", fg=BTN_DANGER)
            except Exception:
                pass

    # ============================================================
    #  通用控件
    # ============================================================
    def _entry_in_row(self, parent, default="", show=None, ph=""):
        wrap = tk.Frame(parent, bg=BG_INPUT, highlightthickness=1,
                        highlightbackground=BG_BORDER)
        wrap.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))
        e = tk.Entry(wrap, bg=BG_INPUT, fg=FG_MAIN,
                     insertbackground=ACCENT, font=FONT_BODY,
                     relief=tk.FLAT, bd=0)
        if show:
            e.config(show=show)
        e.pack(fill=tk.X, padx=8, pady=4)
        e._ph = ph
        e._has_ph = False
        if ph:
            e.bind("<FocusIn>", lambda _e: self._ph_hide(e))
            e.bind("<FocusOut>", lambda _e: self._ph_show(e))
        if default:
            self._set_entry(e, default)
        elif ph:
            self._ph_show(e)
        return e

    def _row(self, parent, label, width=13):
        row = tk.Frame(parent, bg=BG_MAIN)
        row.pack(fill=tk.X, padx=4, pady=3)
        tk.Label(row, text=label, fg=FG_SUB, bg=BG_MAIN,
                 font=FONT_SMALL, width=width, anchor=tk.E).pack(
            side=tk.LEFT)
        return row

    def _add_entry(self, parent, label, default="", show=None, ph=""):
        row = self._row(parent, label)
        return self._entry_in_row(row, default, show=show, ph=ph)

    def _add_spin(self, parent, label, lo, hi, step, default):
        row = self._row(parent, label)
        wrap = tk.Frame(row, bg=BG_INPUT, highlightthickness=1,
                        highlightbackground=BG_BORDER)
        wrap.pack(side=tk.LEFT, padx=(4, 0))
        sb = tk.Spinbox(
            wrap, from_=lo, to=hi, increment=step, width=10,
            bg=BG_INPUT, fg=FG_MAIN, insertbackground=ACCENT,
            font=FONT_BODY, relief=tk.FLAT, bd=0,
            buttonbackground=BG_PANEL)
        sb.delete(0, tk.END)
        sb.insert(0, str(default))
        sb.pack(padx=4, pady=3)
        return sb

    def _add_check_group(self, parent, label, items):
        row = self._row(parent, label)
        for text, var in items:
            tk.Checkbutton(
                row, text=text, variable=var,
                bg=BG_MAIN, fg=FG_MAIN, selectcolor=BG_INPUT,
                activebackground=BG_MAIN, activeforeground=ACCENT,
                font=FONT_SMALL, bd=0, highlightthickness=0,
            ).pack(side=tk.LEFT, padx=(8, 0))

    @staticmethod
    def _ph_show(e):
        if e.get():
            return
        e.insert(0, e._ph)
        e.config(fg=FG_DIM)
        e._has_ph = True

    @staticmethod
    def _ph_hide(e):
        if getattr(e, "_has_ph", False):
            e.delete(0, tk.END)
            e.config(fg=FG_MAIN)
            e._has_ph = False

    @staticmethod
    def _entry_value(e):
        if getattr(e, "_has_ph", False):
            return ""
        return e.get().strip()

    @staticmethod
    def _set_entry(e, value):
        if getattr(e, "_has_ph", False):
            e.delete(0, tk.END)
            e.config(fg=FG_MAIN)
            e._has_ph = False
        e.delete(0, tk.END)
        e.insert(0, str(value))

    @staticmethod
    def _spin_val(sb, cast, default):
        try:
            return cast(sb.get())
        except Exception:
            return default

    # ============================================================
    #  采集 / 保存 / 测试
    # ============================================================
    def _collect(self):
        endpoints = []
        for card in self._endpoint_cards:
            base = self._entry_value(card["base_entry"])
            key = self._entry_value(card["key_entry"])
            model = card["model_var"].get().strip()
            models = list(card.get("models") or [])
            if model and model not in models:
                models.insert(0, model)
            endpoints.append({
                "api_base": base,
                "api_key": key,
                "models": models,
                "current_model": model,
                "enabled": bool(card["enable_var"].get()),
            })

        checked_rooms = sorted(
            rid for rid, var in self._room_vars.items() if var.get())

        trig = []
        if self._chk_danmu.get():
            trig.append("danmu")
        if self._chk_gift.get():
            trig.append("gift")
        if self._chk_sc.get():
            trig.append("sc")
        if not trig:
            trig = ["danmu"]

        return {
            "enabled": bool(self._enable_var.get()),
            "api_endpoints": endpoints,
            "temperature": self._spin_val(
                self._temp_spin, float,
                self._defaults.get("temperature", 0.9)),
            "max_tokens": self._spin_val(
                self._max_tokens_spin, int,
                self._defaults.get("max_tokens", 80)),
            "target_rooms": checked_rooms,
            "persona": self._persona_text.get("1.0", tk.END).strip(),
            "reply_probability": self._spin_val(
                self._prob_spin, float,
                self._defaults.get("reply_probability", 0.3)),
            "min_interval": self._spin_val(
                self._min_interval_spin, int,
                self._defaults.get("min_interval", 60)),
            "max_per_hour": self._spin_val(
                self._max_per_hour_spin, int,
                self._defaults.get("max_per_hour", 20)),
            "max_chars": self._spin_val(
                self._max_chars_spin, int,
                self._defaults.get("max_chars", 40)),
            "context_size": self._spin_val(
                self._ctx_spin, int,
                self._defaults.get("context_size", 10)),
            "trigger_only_on": trig,
            "trigger_keywords": [
                x.strip() for x in
                self._entry_value(self._kw_entry).split(",")
                if x.strip()],
            "sessdata": self._entry_value(self._sessdata_entry),
        }

    def _on_load_default(self):
        if not self._default_persona:
            return
        self._persona_text.delete("1.0", tk.END)
        self._persona_text.insert("1.0", self._default_persona)

    def _on_test(self):
        if self.destroyed:
            return
        new_cfg = self._collect()
        if not any(
            ep.get("enabled") and ep.get("api_base") and ep.get("api_key")
            for ep in new_cfg.get("api_endpoints", [])
        ):
            self._status_lbl.config(
                text="没有启用且填写完整的 API 端点", fg=BTN_DANGER)
            return

        try:
            self._btn_test.config(state=tk.DISABLED, text="测试中…")
            self._status_lbl.config(
                text="正在逐个测试端点…", fg=FG_SUB)
        except Exception:
            pass

        result = {"done": False, "ok": False, "msg": ""}

        def _worker():
            try:
                from ai_reply import ai_reply_manager
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    ok, msg = loop.run_until_complete(
                        ai_reply_manager.test_connection(new_cfg))
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass
            except Exception as e:
                ok, msg = False, f"异常: {e}"
            result["ok"] = ok
            result["msg"] = msg
            result["done"] = True

        threading.Thread(target=_worker, daemon=True,
                         name="ai-test").start()

        start = time.time()
        timeout = self.TEST_CONNECTION_TIMEOUT

        def _poll():
            if self.destroyed:
                return
            if result["done"]:
                self._on_test_done(result["ok"], result["msg"])
                return
            if time.time() - start > timeout:
                try:
                    self._btn_test.config(
                        state=tk.NORMAL, text="测试连接")
                    self._status_lbl.config(
                        text=f"测试超时（>{timeout}s），"
                             f"请检查网络、代理或 API Base 是否可达",
                        fg=WARN)
                except Exception:
                    pass
                return
            try:
                self.win.after(100, _poll)
            except Exception:
                pass

        try:
            self.win.after(100, _poll)
        except Exception:
            pass

    def _on_test_done(self, ok, msg):
        if self.destroyed:
            return
        try:
            self._btn_test.config(state=tk.NORMAL, text="测试连接")
            color = ACCENT if ok else WARN
            self._status_lbl.config(
                text=("全部通过\n" if ok else "部分失败\n") + msg,
                fg=color)
        except Exception:
            pass

    def _on_save(self):
        if self.destroyed:
            return
        try:
            from ai_reply import (
                ai_reply_manager, load_config, invalidate_cache,
            )
            new_cfg = self._collect()
            old_cfg = load_config()
            merged = dict(old_cfg)
            merged.update(new_cfg)

            # 保存 + 应用
            ai_reply_manager.apply_config(merged)

            # 立刻重新读盘校验，确保写盘成功
            invalidate_cache()
            verify = load_config()
            if verify.get("enabled") != merged.get("enabled"):
                raise RuntimeError("配置写入校验失败（enabled 不一致）")

            log("AI 配置已保存并应用", "AI", show=False)
            try:
                self._status_lbl.config(
                    text="已保存并应用", fg=ACCENT)
            except Exception:
                pass
            try:
                if self._on_saved_cb:
                    self._on_saved_cb()
            except Exception:
                pass
            self._safe_after(400, self._close)
        except Exception as e:
            log_err(f"保存 AI 配置失败: {e}")
            try:
                self._status_lbl.config(
                    text=f"保存失败: {e}", fg=BTN_DANGER)
            except Exception:
                pass

    def _close(self):
        self.destroyed = True
        try:
            self.win.destroy()
        except Exception:
            pass