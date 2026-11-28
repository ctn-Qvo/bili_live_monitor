
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线程安全日志模块

开关：
    ENABLE_PB = True    是否输出 PB 数据
    ENABLE_WS = True    是否输出 WS 数据

目录：
    logs/global_<时间>.log
    logs/room_<rid>/app_<时间>.log
    debug/PB/room_<rid>/pb_<时间>.jsonl
    debug/ws/room_<rid>/ws_<时间>.jsonl

特性：
    1. 所有文件写入和关闭操作统一加锁。
    2. 房间日志句柄懒加载。
    3. close() 后再次写入可以自动重新打开文件。
    4. 文件写入异常不会影响主程序。
    5. 保留原有 log/log_err/pb_write/ws_write/close 接口。
"""

import json
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta


# ============================================================
# 配置
# ============================================================

LOCAL_TZ = timezone(timedelta(hours=8))

ENABLE_PB = True
ENABLE_WS = True

LOG_ROOT = Path("logs")
DEBUG_ROOT = Path("debug")

PB_ROOT = DEBUG_ROOT / "PB"
WS_ROOT = DEBUG_ROOT / "ws"

for _directory in (LOG_ROOT, DEBUG_ROOT, PB_ROOT, WS_ROOT):
    _directory.mkdir(parents=True, exist_ok=True)


# ============================================================
# 时间
# ============================================================

def _now():
    return datetime.now(LOCAL_TZ)


def _now_iso():
    return _now().isoformat()


def _now_hm():
    return _now().strftime("%H:%M:%S")


_TS = _now().strftime("%Y-%m-%d_%H-%M-%S")


# ============================================================
# 全局状态
# ============================================================

# 使用一把可重入锁统一保护：
# 1. 全局日志句柄
# 2. 房间日志句柄
# 3. PB/WS 日志句柄
# 4. 所有写入操作
# 5. close 操作
#
# 这样可以避免写入过程中句柄被另一个线程关闭。

_lock = threading.RLock()

_global_fh = None

# room_id -> {"app": fh, "pb": fh, "ws": fh}
_room_handles = {}

_closed = False


# ============================================================
# 内部工具
# ============================================================

def _normalize_room_id(room_id):
    if room_id is None:
        return None

    try:
        return str(room_id).strip()
    except Exception:
        return None


def _open_file(path):
    """打开日志文件，失败时返回 None。"""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        return open(
            path,
            "a",
            encoding="utf-8",
            buffering=1,
        )
    except Exception:
        return None


def _ensure_global_locked():
    """确保全局日志句柄可用。

    调用者必须持有 _lock。
    """
    global _global_fh
    global _closed

    if _global_fh is not None:
        try:
            if not _global_fh.closed:
                _closed = False
                return _global_fh
        except Exception:
            pass

    _global_fh = _open_file(
        LOG_ROOT / f"global_{_TS}.log"
    )

    _closed = False
    return _global_fh


def _get_room_fhs_locked(room_id):
    """获取房间文件句柄。

    调用者必须持有 _lock。
    """
    room_id = _normalize_room_id(room_id)

    if room_id is None:
        return None

    existing = _room_handles.get(room_id)

    if existing is not None:
        # 检查句柄是否已经被关闭。
        valid = True

        for fh in existing.values():
            if fh is None:
                continue

            try:
                if fh.closed:
                    valid = False
                    break
            except Exception:
                valid = False
                break

        if valid:
            return existing

        # 旧句柄失效，清理后重新创建。
        for fh in existing.values():
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass

        _room_handles.pop(room_id, None)

    app_dir = LOG_ROOT / f"room_{room_id}"

    fhs = {
        "app": _open_file(
            app_dir / f"app_{_TS}.log"
        ),
        "pb": None,
        "ws": None,
    }

    if ENABLE_PB:
        fhs["pb"] = _open_file(
            PB_ROOT
            / f"room_{room_id}"
            / f"pb_{_TS}.jsonl"
        )

    if ENABLE_WS:
        fhs["ws"] = _open_file(
            WS_ROOT
            / f"room_{room_id}"
            / f"ws_{_TS}.jsonl"
        )

    _room_handles[room_id] = fhs
    return fhs


def _write_locked(fh, content):
    """安全写入并刷新。"""
    if fh is None:
        return False

    try:
        if fh.closed:
            return False

        fh.write(content)
        fh.flush()
        return True

    except Exception:
        return False


def _safe_print(content):
    try:
        print(content, flush=True)
    except Exception:
        pass


# ============================================================
# 应用日志
# ============================================================

def log(msg, tag="INFO", show=True, room_id=None):
    """写入全局日志和可选房间日志。

    参数保持兼容：
        log(msg)
        log(msg, "INFO")
        log(msg, "ERR", show=False)
        log(msg, "INFO", room_id=123)
    """
    room_id = _normalize_room_id(room_id)

    try:
        message = str(msg)
    except Exception:
        message = "<无法转换的日志内容>"

    try:
        tag = str(tag)
    except Exception:
        tag = "INFO"

    line = f"[{_now_iso()}][{tag}] {message}\n"

    with _lock:
        global_fh = _ensure_global_locked()
        _write_locked(global_fh, line)

        if room_id is not None:
            try:
                fhs = _get_room_fhs_locked(room_id)

                if fhs:
                    _write_locked(fhs.get("app"), line)

            except Exception:
                pass

    if show:
        prefix = f"[房间 {room_id}] " if room_id else ""
        _safe_print(
            f"[{_now_hm()}][{tag}] {prefix}{message}"
        )


def log_err(msg, room_id=None):
    """错误日志。"""
    log(
        msg,
        tag="ERR",
        show=True,
        room_id=room_id,
    )


# ============================================================
# PB 数据日志
# ============================================================

def pb_write(record, room_id=None):
    """写入 PB JSONL 数据。"""
    if not ENABLE_PB or room_id is None:
        return

    room_id = _normalize_room_id(room_id)

    if room_id is None:
        return

    try:
        if not isinstance(record, dict):
            record = {"data": record}

        rec = {
            "ts": _now_iso(),
            **record,
        }

        line = json.dumps(
            rec,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ) + "\n"

        with _lock:
            fhs = _get_room_fhs_locked(room_id)

            if not fhs:
                return

            _write_locked(fhs.get("pb"), line)

    except Exception:
        pass


# ============================================================
# WS 数据日志
# ============================================================

def ws_write(record, room_id=None):
    """写入 WS JSONL 数据。"""
    if not ENABLE_WS or room_id is None:
        return

    room_id = _normalize_room_id(room_id)

    if room_id is None:
        return

    try:
        if not isinstance(record, dict):
            record = {"data": record}

        rec = {
            "ts": _now_iso(),
            **record,
        }

        line = json.dumps(
            rec,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ) + "\n"

        with _lock:
            fhs = _get_room_fhs_locked(room_id)

            if not fhs:
                return

            _write_locked(fhs.get("ws"), line)

    except Exception:
        pass


# ============================================================
# 关闭与重新初始化
# ============================================================

def close():
    """关闭所有日志文件。

    可以重复调用。
    关闭后再次调用 log/pb_write/ws_write 会自动重新打开文件。
    """
    global _global_fh
    global _closed

    with _lock:
        if _global_fh is not None:
            try:
                _global_fh.flush()
                _global_fh.close()
            except Exception:
                pass

            _global_fh = None

        for fhs in list(_room_handles.values()):
            for fh in fhs.values():
                if fh is None:
                    continue

                try:
                    fh.flush()
                except Exception:
                    pass

                try:
                    fh.close()
                except Exception:
                    pass

        _room_handles.clear()
        _closed = True


def reopen():
    """主动重新初始化日志文件。"""
    global _closed

    with _lock:
        _closed = False
        return _ensure_global_locked() is not None


# ============================================================
# 模块初始化
# ============================================================

with _lock:
    _ensure_global_locked()
