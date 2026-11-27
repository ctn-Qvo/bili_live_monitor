# -*- coding: utf-8 -*-
"""ttk 主题 + 居中 + 颜色工具"""
from tkinter import ttk

from .constants import (
    BG_MAIN, BG_PANEL, BG_INPUT, FG_MAIN, ACCENT,
    FONT_BTN, FONT_BODY,
)


def _center(win, w, h):
    try:
        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")
    except Exception:
        pass


def _ensure_dialog_style():
    if getattr(_ensure_dialog_style, "_done", False):
        return
    _ensure_dialog_style._done = True
    try:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("Dialog.TNotebook",
                        background=BG_MAIN, borderwidth=0)
        style.configure("Dialog.TNotebook.Tab",
                        background=BG_PANEL, foreground=FG_MAIN,
                        padding=[14, 8], font=FONT_BTN)
        style.map("Dialog.TNotebook.Tab",
                  background=[("selected", ACCENT),
                              ("active", "#3d566e")],
                  foreground=[("selected", "#0f1a20")])

        style.configure("Dialog.TCombobox",
                        fieldbackground=BG_INPUT,
                        background=BG_INPUT,
                        foreground=FG_MAIN,
                        arrowcolor=ACCENT,
                        bordercolor=BG_INPUT,
                        lightcolor=BG_INPUT,
                        darkcolor=BG_INPUT,
                        borderwidth=0,
                        relief="flat",
                        padding=(2, 6))
        style.map("Dialog.TCombobox",
                  fieldbackground=[("readonly", BG_INPUT),
                                    ("active", BG_INPUT),
                                    ("focus", BG_INPUT)],
                  foreground=[("readonly", FG_MAIN),
                              ("active", FG_MAIN)],
                  background=[("readonly", BG_INPUT),
                              ("active", BG_INPUT)],
                  arrowcolor=[("active", "#26d4bb"),
                              ("focus", "#26d4bb")])
    except Exception:
        pass


def _install_combobox_listbox_style(win):
    try:
        win.option_add("*TCombobox*Listbox.background", BG_PANEL)
        win.option_add("*TCombobox*Listbox.foreground", FG_MAIN)
        win.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        win.option_add("*TCombobox*Listbox.selectForeground", "#0f1a20")
        win.option_add("*TCombobox*Listbox.font", FONT_BODY)
        win.option_add("*TCombobox*Listbox.borderWidth", 0)
        win.option_add("*TCombobox*Listbox.highlightThickness", 0)
        win.option_add("*TCombobox*Listbox.relief", "flat")
    except Exception:
        pass


def _int_to_hex(v, fallback="#888888"):
    if isinstance(v, int) and v > 0:
        return "#{:06X}".format(v & 0xFFFFFF)
    return fallback


def _pick_text_color(bg_hex, fallback="#FFFFFF"):
    try:
        r = int(bg_hex[1:3], 16)
        g = int(bg_hex[3:5], 16)
        b = int(bg_hex[5:7], 16)
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        return "#000000" if luma > 160 else "#FFFFFF"
    except Exception:
        return fallback