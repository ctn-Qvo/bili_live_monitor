"""全局发送 / 上舰 / 灯牌 / 进场限流器。

★ 时钟统一为 time.time()（wall clock），与 send_danmu 的 deadline 参数
  语义一致。旧版 _acquire_send_slot 用 time.monotonic()、schedule_send_slot
  用 time.time()，两者混用会把 _SEND_GLOBAL_NEXT_TS 写坏，导致发送被
  无限卡住或绕过限流。
"""
import random
import threading
import time


_SEND_GLOBAL_LOCK = threading.Lock()
_SEND_GLOBAL_NEXT_TS = 0.0
_SEND_DELAY_MS_RANGE = (10000, 20000)
_SEND_DELAY_PRIORITY_MS_RANGE = (4000, 18000)

_GUARD_GLOBAL_LOCK = threading.Lock()
_GUARD_GLOBAL_LAST_TS = 0.0
_GUARD_GLOBAL_LAST_ROOM = 0

_MEDAL_GLOBAL_LOCK = threading.Lock()
_MEDAL_GLOBAL_LAST_TS = 0.0

_ENTER_GLOBAL_LOCK = threading.Lock()
_ENTER_GLOBAL_LAST_TS = 0.0


def _acquire_send_slot(priority=False):
    """预占发送槽位，返回需要等待的秒数。"""
    global _SEND_GLOBAL_NEXT_TS
    now = time.time()
    with _SEND_GLOBAL_LOCK:
        wait = max(0.0, _SEND_GLOBAL_NEXT_TS - now)
        rng = _SEND_DELAY_PRIORITY_MS_RANGE if priority else _SEND_DELAY_MS_RANGE
        delay = random.uniform(*rng) / 1000.0
        _SEND_GLOBAL_NEXT_TS = max(now, _SEND_GLOBAL_NEXT_TS) + delay
    return wait


def schedule_send_slot(deadline=None, priority=False):
    """预占发送槽位。返回 (wait_seconds, ok)。

    deadline: 绝对时间戳（time.time()），若预占时间超过 deadline 则 ok=False。
    """
    global _SEND_GLOBAL_NEXT_TS
    with _SEND_GLOBAL_LOCK:
        now = time.time()
        scheduled = max(now, _SEND_GLOBAL_NEXT_TS)
        if deadline is not None and scheduled > deadline:
            return 0.0, False
        lo, hi = (_SEND_DELAY_PRIORITY_MS_RANGE if priority
                  else _SEND_DELAY_MS_RANGE)
        interval = random.uniform(lo / 1000.0, hi / 1000.0)
        _SEND_GLOBAL_NEXT_TS = scheduled + interval
        wait = scheduled - now
    return wait, True


def try_acquire_guard_slot(interval_sec, room_id):
    global _GUARD_GLOBAL_LAST_TS, _GUARD_GLOBAL_LAST_ROOM
    now = time.time()
    with _GUARD_GLOBAL_LOCK:
        if now - _GUARD_GLOBAL_LAST_TS < interval_sec:
            return False
        _GUARD_GLOBAL_LAST_TS = now
        _GUARD_GLOBAL_LAST_ROOM = room_id
        return True


def release_guard_slot(room_id):
    global _GUARD_GLOBAL_LAST_TS
    with _GUARD_GLOBAL_LOCK:
        if _GUARD_GLOBAL_LAST_ROOM == room_id:
            _GUARD_GLOBAL_LAST_TS = 0.0


def get_medal_global_ts():
    with _MEDAL_GLOBAL_LOCK:
        return _MEDAL_GLOBAL_LAST_TS


def set_medal_global_ts(ts):
    global _MEDAL_GLOBAL_LAST_TS
    with _MEDAL_GLOBAL_LOCK:
        _MEDAL_GLOBAL_LAST_TS = ts


def try_acquire_enter_slot(global_min_interval):
    """返回占用时间戳；返回 None 表示被全局限流挡住。"""
    global _ENTER_GLOBAL_LAST_TS
    now = time.time()
    with _ENTER_GLOBAL_LOCK:
        if now - _ENTER_GLOBAL_LAST_TS < global_min_interval:
            return None
        _ENTER_GLOBAL_LAST_TS = now
        return now


def release_enter_slot(ts):
    global _ENTER_GLOBAL_LAST_TS
    with _ENTER_GLOBAL_LOCK:
        if _ENTER_GLOBAL_LAST_TS == ts:
            _ENTER_GLOBAL_LAST_TS = 0.0
