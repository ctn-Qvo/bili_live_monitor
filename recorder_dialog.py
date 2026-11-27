# -*- coding: utf-8 -*-
"""录制配置对话框（UI 配置化，日期列表选择）

★ 不再配置时间段，全天有效。
   每场直播结束后会独立生成一个文件（即使跨天）。
"""
import json
import calendar
import tkinter as tk
from tkinter import messagebox, ttk
from datetime import datetime

from logger import log, log_err
from live_recorder import (
    load_recorder_config, save_recorder_config,
    _DEFAULT_TASK, recorder_manager,
)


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
SUCCESS = "#3fb950"
WARN = "#d29922"
DANGER = "#f85149"
INFO = "#58a6ff"

FONT_TITLE = ("Microsoft YaHei UI", 14, "bold")
FONT_HEAD = ("Microsoft YaHei UI", 11, "bold")
FONT_BODY = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_TINY = ("Microsoft YaHei UI", 8)
FONT_MONO = ("Consolas", 10)


class RecorderConfigDialog:
    def __init__(self, parent, room_ids, anchor_getter=None):
        self.parent = parent
        self.room_ids = [int(x) for x in room_ids]
        self.anchor_getter = anchor_getter
        self.destroyed = False

        self.config = load_recorder_config()
        self.tasks = self.config.setdefault("tasks", {})

        for rid in self.room_ids:
            key = str(rid)
            if key not in self.tasks:
                self.tasks[key] = dict(_DEFAULT_TASK)

        self.win = tk.Toplevel(parent)
        self.win.title("直播录制配置")
        self.win.configure(bg=BG_ROOT)
        self.win.geometry("980x680")
        self.win.minsize(820, 520)
        try:
            self.win.transient(parent)
        except Exception:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self._close)

        self._room_vars = {}

        self._build_ui()

    # ------------------------------------------------------------
    def _build_ui(self):
        header = tk.Frame(self.win, bg=BG_PANEL)
        header.pack(fill=tk.X)

        tk.Label(header, text="直播录制配置",
                 fg=ACCENT, bg=BG_PANEL,
                 font=FONT_TITLE).pack(side=tk.LEFT, padx=16, pady=12)
        tk.Label(header,
                 text="· 修改后点击「保存并生效」 · 配置持久化到 "
                      "rooms/live_recorder_config.json",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL).pack(side=tk.LEFT, padx=4)

        # ★ 已移除"关闭"按钮，直接点窗口右上角 X 关闭

        tk.Button(header, text="保存并生效",
                  command=self._save_and_apply,
                  bg=SUCCESS, fg="#0d1117",
                  activebackground="#27a844",
                  activeforeground="#0d1117",
                  font=FONT_HEAD, relief=tk.FLAT, bd=0,
                  padx=18, pady=6, cursor="hand2").pack(
            side=tk.RIGHT, padx=16, pady=8)

        # ---- 提示条 ----
        hint = tk.Frame(self.win, bg=BG_CARD)
        hint.pack(fill=tk.X, padx=12, pady=(8, 0))
        tk.Label(
            hint,
            text=("全天录制（无需配置时间段）：只要日期匹配，开播就录制；"
                  "下播才停止。跨天或一天内多场直播均生成独立文件。"),
            fg=INFO, bg=BG_CARD,
            font=FONT_SMALL, anchor=tk.W, justify=tk.LEFT
        ).pack(fill=tk.X, padx=12, pady=8)

        list_wrap = tk.Frame(self.win, bg=BG_PANEL)
        list_wrap.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        canvas = tk.Canvas(list_wrap, bg=BG_PANEL,
                           highlightthickness=0, bd=0)
        sb = tk.Scrollbar(list_wrap, orient=tk.VERTICAL,
                          command=canvas.yview, bg=BG_PANEL,
                          troughcolor=BG_PANEL,
                          activebackground=BG_HOVER, bd=0,
                          highlightthickness=0, width=8, relief=tk.FLAT)
        self.inner = tk.Frame(canvas, bg=BG_PANEL)
        self.inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.inner,
                             anchor=tk.NW, width=920)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        if not self.room_ids:
            tk.Label(self.inner,
                     text="暂无监控的直播间",
                     fg=FG_DIM, bg=BG_PANEL,
                     font=FONT_HEAD).pack(pady=80)
            return

        for rid in self.room_ids:
            self._build_room_card(rid)

    # ------------------------------------------------------------
    def _build_room_card(self, rid):
        key = str(rid)
        task = self.tasks.get(key) or dict(_DEFAULT_TASK)

        anchor_name = "未知主播"
        if self.anchor_getter:
            try:
                anchor_name = self.anchor_getter(rid) or "未知主播"
            except Exception:
                pass

        card = tk.Frame(self.inner, bg=BG_CARD,
                        highlightthickness=1,
                        highlightbackground=BORDER)
        card.pack(fill=tk.X, padx=8, pady=6)

        # ---- 第 1 行：房间号 + 主播名 + 启用开关 ----
        row1 = tk.Frame(card, bg=BG_CARD)
        row1.pack(fill=tk.X, padx=14, pady=(12, 6))
        tk.Label(row1, text=f"房间 {rid}", fg=FG_MAIN, bg=BG_CARD,
                 font=FONT_HEAD).pack(side=tk.LEFT)
        tk.Label(row1, text=f"  ·  {anchor_name}", fg=FG_SUB,
                 bg=BG_CARD, font=FONT_BODY).pack(side=tk.LEFT)
        enabled_var = tk.BooleanVar(
            value=bool(task.get("enabled", False)))
        tk.Checkbutton(row1, text="启用录制", variable=enabled_var,
                       bg=BG_CARD, fg=FG_MAIN,
                       activebackground=BG_CARD,
                       activeforeground=ACCENT,
                       selectcolor=BG_INPUT, font=FONT_HEAD,
                       cursor="hand2").pack(side=tk.RIGHT)

        # ---- 第 2 行：日期（列表式） ----
        date_state = self._build_date_widget(
            card, task.get("dates", ["*"]))

        # ---- 第 3 行：输出目录 ----
        row4 = tk.Frame(card, bg=BG_CARD)
        row4.pack(fill=tk.X, padx=14, pady=(3, 12))
        tk.Label(row4, text="输出目录", fg=FG_SUB, bg=BG_CARD,
                 font=FONT_SMALL, width=8,
                 anchor=tk.W).pack(side=tk.LEFT)
        outdir_var = tk.StringVar(
            value=task.get("output_dir", "recordings"))
        tk.Entry(row4, textvariable=outdir_var,
                 bg=BG_INPUT, fg=FG_MAIN,
                 insertbackground=FG_MAIN,
                 font=FONT_MONO, relief=tk.FLAT, bd=0).pack(
            side=tk.LEFT, fill=tk.X, expand=True,
            padx=6, ipady=5)

        self._room_vars[rid] = {
            "enabled": enabled_var,
            "date_state": date_state,
            "outdir": outdir_var,
        }

    # ------------------------------------------------------------
    #  日期列表控件
    # ------------------------------------------------------------
    def _build_date_widget(self, parent, initial_dates):
        """构建日期选择器：单选"每天 / 指定日期" + 列表 + 下拉添加。"""
        wrap = tk.Frame(parent, bg=BG_CARD)
        wrap.pack(fill=tk.X, padx=14, pady=(6, 6))

        tk.Label(wrap, text="日期", fg=FG_SUB, bg=BG_CARD,
                 font=FONT_SMALL, width=8, anchor=tk.W).pack(
            side=tk.LEFT, anchor=tk.N)

        body = tk.Frame(wrap, bg=BG_CARD)
        body.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)

        # ---- 规范化输入 ----
        dates = initial_dates or ["*"]
        if isinstance(dates, str):
            dates = [dates]
        specific_dates = []
        for d in dates:
            if isinstance(d, str):
                if d == "*":
                    continue
                specific_dates.append(d)
            elif isinstance(d, dict):
                try:
                    y = int(d.get("year") or 0)
                    m = int(d.get("month") or 0)
                    dd = int(d.get("day") or 0)
                    if y and m and dd:
                        specific_dates.append(
                            f"{y:04d}-{m:02d}-{dd:02d}")
                except Exception:
                    pass
        specific_dates = sorted(set(specific_dates))
        is_everyday = ("*" in dates) or (not specific_dates)

        # ---- 模式单选 ----
        mode_var = tk.StringVar(
            value="everyday" if is_everyday else "specific")
        mode_row = tk.Frame(body, bg=BG_CARD)
        mode_row.pack(fill=tk.X)
        tk.Radiobutton(mode_row, text="每天", variable=mode_var,
                       value="everyday", bg=BG_CARD, fg=FG_MAIN,
                       selectcolor=BG_INPUT,
                       activebackground=BG_CARD,
                       activeforeground=ACCENT,
                       font=FONT_SMALL, cursor="hand2").pack(side=tk.LEFT)
        tk.Radiobutton(mode_row, text="指定日期", variable=mode_var,
                       value="specific", bg=BG_CARD, fg=FG_MAIN,
                       selectcolor=BG_INPUT,
                       activebackground=BG_CARD,
                       activeforeground=ACCENT,
                       font=FONT_SMALL, cursor="hand2").pack(
            side=tk.LEFT, padx=(12, 0))

        spec = tk.Frame(body, bg=BG_CARD)

        # === 左侧：已选日期列表 ===
        left = tk.Frame(spec, bg=BG_CARD)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tk.Label(left, text="已选日期（可多选）", fg=FG_DIM,
                 bg=BG_CARD, font=FONT_TINY,
                 anchor=tk.W).pack(fill=tk.X)

        list_row = tk.Frame(left, bg=BG_CARD)
        list_row.pack(fill=tk.BOTH, expand=True, pady=(2, 0))
        lb = tk.Listbox(list_row, height=5, bg=BG_INPUT, fg=FG_MAIN,
                        selectbackground=ACCENT,
                        selectforeground="#0d1117",
                        font=FONT_MONO, relief=tk.FLAT, bd=0,
                        highlightthickness=0, activestyle="none",
                        exportselection=False)
        lb.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        lsb = tk.Scrollbar(list_row, orient=tk.VERTICAL,
                           command=lb.yview, bg=BG_PANEL,
                           troughcolor=BG_PANEL,
                           activebackground=BG_HOVER, bd=0,
                           highlightthickness=0, width=8,
                           relief=tk.FLAT)
        lsb.pack(side=tk.RIGHT, fill=tk.Y)
        lb.configure(yscrollcommand=lsb.set)
        for d in specific_dates:
            lb.insert(tk.END, d)

        # === 右侧：年 / 月 / 日 下拉 + 按钮 ===
        right = tk.Frame(spec, bg=BG_CARD)
        right.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0),
                   anchor=tk.N)
        tk.Label(right, text="添加新日期", fg=FG_DIM, bg=BG_CARD,
                 font=FONT_TINY, anchor=tk.W).pack(fill=tk.X)

        pick_row = tk.Frame(right, bg=BG_CARD)
        pick_row.pack(fill=tk.X, pady=(2, 4))

        now = datetime.now()
        year_var = tk.StringVar(value=str(now.year))
        month_var = tk.StringVar(value=f"{now.month:02d}")
        day_var = tk.StringVar(value=f"{now.day:02d}")

        years = [str(y) for y in range(now.year, now.year + 6)]

        y_cb = ttk.Combobox(pick_row, textvariable=year_var,
                            values=years, width=6, state="readonly")
        y_cb.pack(side=tk.LEFT, padx=2)
        tk.Label(pick_row, text="-", fg=FG_SUB,
                 bg=BG_CARD).pack(side=tk.LEFT)
        m_cb = ttk.Combobox(pick_row, textvariable=month_var,
                            values=[f"{m:02d}" for m in range(1, 13)],
                            width=4, state="readonly")
        m_cb.pack(side=tk.LEFT, padx=2)
        tk.Label(pick_row, text="-", fg=FG_SUB,
                 bg=BG_CARD).pack(side=tk.LEFT)
        d_cb = ttk.Combobox(pick_row, textvariable=day_var,
                            values=[], width=4, state="readonly")
        d_cb.pack(side=tk.LEFT, padx=2)

        def _refresh_days(*_):
            try:
                y = int(year_var.get())
                m = int(month_var.get())
                _, last = calendar.monthrange(y, m)
                vals = [f"{d:02d}" for d in range(1, last + 1)]
                d_cb.config(values=vals)
                if day_var.get() not in vals:
                    day_var.set(vals[-1])
            except Exception:
                pass

        _refresh_days()
        y_cb.bind("<<ComboboxSelected>>", _refresh_days)
        m_cb.bind("<<ComboboxSelected>>", _refresh_days)

        btn_row = tk.Frame(right, bg=BG_CARD)
        btn_row.pack(fill=tk.X, pady=(2, 0))

        def _add_date():
            try:
                d = (f"{year_var.get()}-"
                     f"{month_var.get()}-{day_var.get()}")
                existing = list(lb.get(0, tk.END))
                if d not in existing:
                    existing.append(d)
                    existing = sorted(set(existing))
                    lb.delete(0, tk.END)
                    for x in existing:
                        lb.insert(tk.END, x)
            except Exception as e:
                log_err(f"添加日期失败: {e}")

        def _remove_selected():
            try:
                sel = list(lb.curselection())
                for i in reversed(sel):
                    lb.delete(i)
            except Exception:
                pass

        def _clear_all():
            try:
                lb.delete(0, tk.END)
            except Exception:
                pass

        tk.Button(btn_row, text="添加", command=_add_date,
                  bg=ACCENT, fg="#0d1117",
                  activebackground="#26b8a4",
                  activeforeground="#0d1117",
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=12, pady=3, cursor="hand2").pack(
            side=tk.LEFT, padx=2)
        tk.Button(btn_row, text="删除选中", command=_remove_selected,
                  bg=BG_HOVER, fg=DANGER,
                  activebackground=BG_CARD, activeforeground=DANGER,
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=10, pady=3, cursor="hand2").pack(
            side=tk.LEFT, padx=2)
        tk.Button(btn_row, text="清空", command=_clear_all,
                  bg=BG_HOVER, fg=FG_SUB,
                  activebackground=BG_CARD,
                  activeforeground=FG_MAIN,
                  font=FONT_SMALL, relief=tk.FLAT, bd=0,
                  padx=10, pady=3, cursor="hand2").pack(
            side=tk.LEFT, padx=2)

        def _toggle_spec(*_):
            try:
                if mode_var.get() == "specific":
                    spec.pack(fill=tk.X, pady=(6, 0))
                else:
                    spec.pack_forget()
            except Exception:
                pass
        mode_var.trace_add("write", _toggle_spec)
        _toggle_spec()

        return {"mode": mode_var, "listbox": lb}

    # ------------------------------------------------------------
    def _collect(self):
        for rid in self.room_ids:
            key = str(rid)
            vars_ = self._room_vars.get(rid)
            if not vars_:
                continue
            task = self.tasks.setdefault(key, dict(_DEFAULT_TASK))
            try:
                task["enabled"] = bool(vars_["enabled"].get())
            except Exception:
                task["enabled"] = False

            # 日期
            try:
                ds = vars_.get("date_state") or {}
                mode = ds["mode"].get() if "mode" in ds else "everyday"
                if mode == "everyday":
                    task["dates"] = ["*"]
                else:
                    lb = ds.get("listbox")
                    items = list(lb.get(0, tk.END)) if lb else []
                    task["dates"] = items or ["*"]
            except Exception:
                task["dates"] = ["*"]

            try:
                task["output_dir"] = (
                    vars_["outdir"].get().strip() or "recordings")
            except Exception:
                task["output_dir"] = "recordings"

            if "filename_template" not in task:
                task["filename_template"] = \
                    _DEFAULT_TASK["filename_template"]

            # ★ 清理不再使用的字段
            task.pop("start_time", None)
            task.pop("end_time", None)

    def _save_and_apply(self):
        try:
            self._collect()
        except Exception as e:
            messagebox.showerror("保存失败", str(e), parent=self.win)
            return

        cfg = {"version": 1, "tasks": self.tasks}
        if not save_recorder_config(cfg):
            messagebox.showerror(
                "保存失败", "无法写入配置文件", parent=self.win)
            return

        enabled_count = 0
        for rid in self.room_ids:
            try:
                rec = recorder_manager.reload_room(rid)
                if getattr(rec, "enabled", False):
                    enabled_count += 1
            except Exception as e:
                log_err(f"重载房间 {rid} 录制器失败: {e}")

        log(f"录制配置已保存 · 共 {len(self.room_ids)} 个房间 · "
            f"启用 {enabled_count} 个", "REC")

        messagebox.showinfo(
            "保存成功",
            f"已保存并生效\n\n"
            f"监控房间：{len(self.room_ids)} 个\n"
            f"启用录制：{enabled_count} 个\n\n"
            f"注：不再需要配置时间段，全天有效。\n"
            f"每场直播都会生成独立文件。\n\n"
            f"下次启动自动加载",
            parent=self.win)

    def _close(self):
        self.destroyed = True
        try:
            self.win.destroy()
        except Exception:
            pass