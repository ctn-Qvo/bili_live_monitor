# -*- coding: utf-8 -*-
"""可复用 Tk 组件工厂"""
import tkinter as tk

from .constants import (
    BG_PANEL, BG_CARD, BG_INPUT, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT,
    FONT_SMALL, FONT_TINY, FONT_BODY,
)
from .helpers import bind_mousewheel_recursive, widget_alive


def make_button(parent, text, command, bg=BG_CARD, fg=FG_MAIN,
                active_bg=BG_HOVER, active_fg=None,
                font=FONT_SMALL, padx=12, pady=4):
    """标准按钮"""
    return tk.Button(
        parent, text=text, command=command,
        bg=bg, fg=fg,
        activebackground=active_bg,
        activeforeground=active_fg if active_fg is not None else fg,
        font=font, relief=tk.FLAT, bd=0,
        padx=padx, pady=pady, cursor="hand2")


def make_label(parent, text, fg=FG_MAIN, bg=BG_PANEL,
               font=FONT_BODY, anchor=tk.W, **kwargs):
    """标准标签"""
    return tk.Label(
        parent, text=text, fg=fg, bg=bg,
        font=font, anchor=anchor, **kwargs)


def make_entry(parent, textvariable=None, bg=BG_INPUT, fg=FG_MAIN,
               font=FONT_BODY, width=None, validate=None,
               validatecommand=None):
    """标准输入框"""
    kwargs = dict(
        bg=bg, fg=fg, insertbackground=FG_MAIN,
        font=font, relief=tk.FLAT, bd=0,
    )
    if textvariable is not None:
        kwargs["textvariable"] = textvariable
    if width is not None:
        kwargs["width"] = width
    if validate is not None:
        kwargs["validate"] = validate
    if validatecommand is not None:
        kwargs["validatecommand"] = validatecommand
    return tk.Entry(parent, **kwargs)


def make_scrolled_canvas(parent, bg=BG_PANEL, inner_width=None):
    """可滚动 Canvas + 内部 Frame

    返回 dict:
      canvas : Canvas
      sb     : Scrollbar
      inner  : Frame（内容容器）
    """
    wrap = tk.Frame(parent, bg=bg)
    wrap.grid_rowconfigure(0, weight=1)
    wrap.grid_columnconfigure(0, weight=1)

    canvas = tk.Canvas(wrap, bg=bg, highlightthickness=0, bd=0)
    sb = tk.Scrollbar(
        wrap, orient=tk.VERTICAL, command=canvas.yview,
        bg=bg, troughcolor=bg, activebackground=BG_HOVER,
        bd=0, highlightthickness=0, width=8, relief=tk.FLAT)

    inner = tk.Frame(canvas, bg=bg)

    def _on_inner(_e):
        try:
            canvas.configure(scrollregion=canvas.bbox("all"))
        except Exception:
            pass

    inner.bind("<Configure>", _on_inner)
    kw = {"anchor": tk.NW}
    if inner_width is not None:
        kw["width"] = inner_width
    canvas.create_window((0, 0), window=inner, **kw)

    canvas.configure(yscrollcommand=sb.set)
    canvas.grid(row=0, column=0, sticky="nsew")
    sb.grid(row=0, column=1, sticky="ns")

    try:
        bind_mousewheel_recursive(canvas, inner)
    except Exception:
        pass

    return {"wrap": wrap, "canvas": canvas, "sb": sb, "inner": inner}


def make_capsule(parent, key):
    """顶部状态胶囊（label + value）"""
    f = tk.Frame(parent, bg=BG_CARD)
    f.pack(side=tk.LEFT, padx=(0, 6))
    tk.Label(f, text=key, fg=FG_DIM, bg=BG_CARD,
             font=FONT_TINY, padx=8, pady=3).pack(side=tk.LEFT)
    val = tk.Label(f, text="-", fg=FG_MAIN, bg=BG_CARD,
                   font=FONT_SMALL, padx=8, pady=3)
    val.pack(side=tk.LEFT)
    return {"frame": f, "val": val}


def make_hsep(parent, bg=BORDER, height=1):
    """水平分隔线"""
    return tk.Frame(parent, bg=bg, height=height)