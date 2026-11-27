# -*- coding: utf-8 -*-
"""Toplevel 安全基类"""
from tkinter import messagebox


class _SafeToplevelMixin:
    def _safe_exists(self):
        try:
            if self.destroyed:
                return False
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, ms, func, *args):
        if not self._safe_exists():
            return None
        try:
            return self.win.after(ms, func, *args)
        except Exception:
            return None

    def _safe_msgbox(self, kind, title, message,
                     default=None, **kwargs):
        if not self._safe_exists():
            return default
        try:
            fn = getattr(messagebox, kind)
            return fn(title, message, parent=self.win, **kwargs)
        except Exception:
            return default

    def _safe_close(self):
        try:
            self.destroyed = True
        except Exception:
            pass
        try:
            self.win.destroy()
        except Exception:
            pass