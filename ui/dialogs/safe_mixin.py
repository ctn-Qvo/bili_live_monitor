
# -*- coding: utf-8 -*-
"""Toplevel 安全基类

功能：
1. 后台线程通过线程安全队列向 Tk 主线程提交 UI 回调。
2. Tkinter 控件只在主线程中访问。
3. 支持延迟执行和取消回调。
4. 窗口关闭后不再执行已排队的回调。
5. 不依赖第三方库。

使用方式：
    class MyWindow(_SafeToplevelMixin):
        def __init__(self, win):
            self.win = win
            self._safe_init()

    后台线程：
        self._safe_after(0, self.label.config, text="完成")
"""

import itertools
import queue
import threading
import time
from tkinter import messagebox


class _SafeToplevelMixin:
    """Tkinter Toplevel 线程安全辅助类。"""

    _SAFE_POLL_INTERVAL = 20
    _SAFE_MAX_CALLBACKS_PER_TICK = 200

    def _safe_init(self):
        """必须在 Tk 主线程中调用一次。"""
        if getattr(self, "_safe_initialized", False):
            return

        self._safe_initialized = True
        self.destroyed = False

        self._safe_main_thread = threading.current_thread()
        self._safe_queue = queue.PriorityQueue()
        self._safe_counter = itertools.count(1)
        self._safe_cancelled = set()
        self._safe_lock = threading.RLock()
        self._safe_poll_id = None

        self._safe_schedule_poll()

    def _safe_is_main_thread(self):
        return (
            threading.current_thread()
            is getattr(self, "_safe_main_thread", None)
        )

    def _safe_exists(self):
        """线程安全地检查窗口状态。

        后台线程不调用 winfo_exists，避免 Tkinter 跨线程访问。
        """
        if getattr(self, "destroyed", False):
            return False

        if not getattr(self, "_safe_initialized", False):
            return False

        if not self._safe_is_main_thread():
            return True

        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def _safe_schedule_poll(self):
        """仅由 Tk 主线程调用。"""
        if getattr(self, "destroyed", True):
            return

        try:
            self._safe_poll_id = self.win.after(
                self._SAFE_POLL_INTERVAL,
                self._safe_poll,
            )
        except Exception:
            self.destroyed = True
            self._safe_poll_id = None

    def _safe_poll(self):
        """主线程轮询回调队列。"""
        self._safe_poll_id = None

        if getattr(self, "destroyed", True):
            return

        now = time.monotonic()
        executed = 0

        while executed < self._SAFE_MAX_CALLBACKS_PER_TICK:
            try:
                due, callback_id, func, args = (
                    self._safe_queue.get_nowait()
                )
            except queue.Empty:
                break

            if due > now:
                self._safe_queue.put(
                    (due, callback_id, func, args)
                )
                break

            with self._safe_lock:
                if callback_id in self._safe_cancelled:
                    self._safe_cancelled.discard(callback_id)
                    continue

            if self.destroyed:
                break

            try:
                func(*args)
            except Exception as exc:
                try:
                    import traceback
                    traceback.print_exc()
                except Exception:
                    pass

            executed += 1

        self._safe_schedule_poll()

    def _safe_after(self, ms, func, *args):
        """线程安全地提交 UI 回调。

        注意：
        - 必须先在窗口主线程中调用 _safe_init()。
        - ms 单位为毫秒。
        - 返回回调 ID，可传给 _safe_after_cancel()。
        """
        if not callable(func):
            return None

        if getattr(self, "destroyed", True):
            return None

        if not getattr(self, "_safe_initialized", False):
            # 不允许后台线程初始化 Tk 调度器。
            if not self._safe_is_main_thread():
                return None

            self._safe_init()

        try:
            delay = max(0, int(ms)) / 1000.0
        except (TypeError, ValueError):
            delay = 0.0

        callback_id = next(self._safe_counter)
        due = time.monotonic() + delay

        try:
            self._safe_queue.put(
                (due, callback_id, func, args)
            )
            return callback_id
        except Exception:
            return None

    def _safe_after_cancel(self, callback_id):
        """取消尚未执行的回调。"""
        if callback_id is None:
            return False

        if not getattr(self, "_safe_initialized", False):
            return False

        try:
            with self._safe_lock:
                self._safe_cancelled.add(callback_id)
            return True
        except Exception:
            return False

    def _safe_msgbox(
        self,
        kind,
        title,
        message,
        default=None,
        **kwargs
    ):
        """安全显示消息框。

        消息框属于 Tk 操作，只允许在主线程调用。
        """
        if not self._safe_is_main_thread():
            return default

        if not self._safe_exists():
            return default

        try:
            fn = getattr(messagebox, kind)
            return fn(
                title,
                message,
                parent=self.win,
                **kwargs
            )
        except Exception:
            return default

    def _safe_close(self):
        """安全关闭窗口并停止回调调度。"""
        if getattr(self, "destroyed", False):
            return

        # 先设置标志，阻止新回调进入。
        self.destroyed = True

        if not getattr(self, "_safe_initialized", False):
            try:
                self.win.destroy()
            except Exception:
                pass
            return

        # 以下 Tk 操作必须在主线程执行。
        if not self._safe_is_main_thread():
            # 后台线程只标记关闭，不直接操作 Tk。
            return

        poll_id = getattr(self, "_safe_poll_id", None)
        self._safe_poll_id = None

        if poll_id is not None:
            try:
                self.win.after_cancel(poll_id)
            except Exception:
                pass

        # 丢弃未执行的回调。
        try:
            while True:
                self._safe_queue.get_nowait()
        except queue.Empty:
            pass
        except Exception:
            pass

        try:
            with self._safe_lock:
                self._safe_cancelled.clear()
        except Exception:
            pass

        try:
            self.win.destroy()
        except Exception:
            pass
