# -*- coding: utf-8 -*-
"""点赞面板：UA 管理 + 手动任务 + 多主播开播自动点赞

关键设计：
1. rooms.json 使用 mtime 缓存，变化才重读，避免反复 IO 与状态错乱
2. 预取线程常驻，每 30 秒检查 mtime 与缓存过期（5 分钟），自动拾取新房间
3. selected_rooms_set 显式标记：区分"用户从未设置"与"用户明确清空"
4. UI 参数与选中房间严格只读 like_config.json，不被全局运行态覆盖
5. _refresh_auto_room_list 每次刷新前都做 mtime 检查，主程序写新房间即可感知
6. _close / _on_auto_toggle 保存时显式置 selected_rooms_set=True
7. _load_like_config 保留 selected_rooms_set 的真实值
8. 房间列表为空时显示诊断信息（路径 + 是否存在 + 期望格式）
9. 监控启动采用"准备 + 运行"两阶段，数据就绪才进入监控
10. 全局后台监控：关闭窗口后继续运行
11. UI 文案已彻底移除房间数量，只保留状态词
"""

import os
import sys as _sys
import re
import json
import time
import queue
import threading
import asyncio
import tkinter as tk
from tkinter import ttk

from logger import log_err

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

from .ttk_style import (
    _center,
    _ensure_dialog_style,
    _install_combobox_listbox_style,
)

from .safe_mixin import _SafeToplevelMixin


# ============================================================
# 常量
# ============================================================

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/148.0.0.0 Safari/537.36"
)

BILI_ROOM_INFO_URL = (
    "https://api.live.bilibili.com/room/v1/Room/get_info"
)

DEFAULT_LIKE_COUNT = 1000
PERIODIC_REFRESH_INTERVAL = 90
PERIODIC_REFRESH_ROOM_GAP = 1.5
ROOM_INFO_CACHE_TTL = 300
PREFETCH_IDLE_SLEEP = 30

SEARCH_UP_LEVELS = 20
_PROJECT_MARKERS = (
    "main.py",
    "requirements.txt",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    ".git",
    ".gitignore",
    "rooms",
)
_ENV_HOME = "BILI_LIVE_HOME"
_ENV_ROOMS_JSON = "BILI_ROOMS_JSON"


def _log(msg, tag="LIKE", show=False):
    try:
        from logger import log
        log(msg, tag, show=show)
    except Exception:
        pass


# ============================================================
# 配置文件路径查找
# ============================================================

def _add_unique(lst, seen, path):
    if not path:
        return
    try:
        path = os.path.abspath(path)
    except Exception:
        return
    if path not in seen:
        seen.add(path)
        lst.append(path)


def _iter_roots():
    roots = []
    seen = set()

    env_home = (os.environ.get(_ENV_HOME) or "").strip()
    if env_home:
        _add_unique(roots, seen, env_home)

    if getattr(_sys, "frozen", False):
        try:
            _add_unique(roots, seen, os.path.dirname(_sys.executable))
        except Exception:
            pass
        meipass = getattr(_sys, "_MEIPASS", None)
        if meipass:
            _add_unique(roots, seen, meipass)

    try:
        if _sys.argv and _sys.argv[0] and _sys.argv[0] != "-c":
            argv0 = _sys.argv[0]
            if os.path.exists(argv0):
                _add_unique(roots, seen, os.path.dirname(
                    os.path.abspath(argv0)))
    except Exception:
        pass

    try:
        _add_unique(roots, seen, os.path.dirname(
            os.path.abspath(__file__)))
    except Exception:
        pass

    try:
        _add_unique(roots, seen, os.getcwd())
    except Exception:
        pass

    return roots


def _find_project_root_from(start):
    try:
        base = os.path.abspath(start)
    except Exception:
        return None

    for _ in range(SEARCH_UP_LEVELS):
        for marker in _PROJECT_MARKERS:
            try:
                if os.path.exists(os.path.join(base, marker)):
                    return base
            except Exception:
                continue
        parent = os.path.dirname(base)
        if parent == base:
            break
        base = parent
    return None


def _iter_rooms_json_candidates():
    out = []
    seen = set()

    env_rooms = (os.environ.get(_ENV_ROOMS_JSON) or "").strip()
    if env_rooms:
        _add_unique(out, seen, env_rooms)

    for root in _iter_roots():
        proj = _find_project_root_from(root)
        if proj:
            _add_unique(out, seen, os.path.join(proj, "rooms", "rooms.json"))

    for root in _iter_roots():
        try:
            base = os.path.abspath(root)
        except Exception:
            continue
        for _ in range(SEARCH_UP_LEVELS):
            _add_unique(out, seen, os.path.join(base, "rooms", "rooms.json"))
            parent = os.path.dirname(base)
            if parent == base:
                break
            base = parent

    return out


def _find_rooms_json():
    candidates = _iter_rooms_json_candidates()

    for path in candidates:
        try:
            if os.path.isfile(path):
                return path
        except Exception:
            continue

    if candidates:
        chosen = candidates[0]
        try:
            os.makedirs(os.path.dirname(chosen), exist_ok=True)
        except Exception:
            pass
        return chosen

    return os.path.join(os.getcwd(), "rooms", "rooms.json")


def _find_rooms_dir():
    return os.path.dirname(_find_rooms_json())


def get_rooms_json_path():
    return _find_rooms_json()


def get_rooms_json_candidates():
    return _iter_rooms_json_candidates()


def _parse_room_int(value):
    try:
        if value is None:
            return 0
        if isinstance(value, int):
            return value
        s = str(value).strip()
        if not s:
            return 0
        m = re.match(r"^(\d+)", s)
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


# ============================================================
# like_config.json
# ============================================================

_LIKE_CONFIG_LOCK = threading.Lock()
_LIKE_CONFIG_LOADED = False
_LIKE_CONFIG = {
    "ua_profile": "",
    "ua_custom": "",
    "count": DEFAULT_LIKE_COUNT,
    "interval": 60.0,
    "cooldown": 300.0,
    "selected_rooms": [],
    "selected_rooms_set": False,
}


def get_like_config_path():
    return _like_config_path()


def _like_config_path():
    return os.path.join(_find_rooms_dir(), "like_config.json")


def _read_json_file(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def _atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    try:
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


def _ensure_rooms_json_file():
    path = _find_rooms_json()
    if os.path.isfile(path):
        return path

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write_json(path, {"rooms": []})
        _log(f"已创建默认 rooms.json: {path}", show=True)
    except Exception as e:
        log_err(f"创建 rooms.json 失败 ({path}): {e}")

    return path


def _ensure_like_config_file():
    path = _like_config_path()
    if os.path.isfile(path):
        return path

    # 首次创建时不写 selected_rooms 字段，表示"用户未设置"
    default = {
        "version": 1,
        "ua": {"profile": "", "custom": ""},
        "auto_task": {
            "count": DEFAULT_LIKE_COUNT,
            "interval": 60.0,
            "cooldown": 300.0,
        },
    }

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write_json(path, default)
        _log(f"已创建默认 like_config.json: {path}", show=False)
    except Exception as e:
        log_err(f"创建 like_config.json 失败 ({path}): {e}")

    return path


def reload_like_config():
    return _load_like_config(force=True)


def _load_like_config(force=False):
    global _LIKE_CONFIG_LOADED

    with _LIKE_CONFIG_LOCK:
        if _LIKE_CONFIG_LOADED and not force:
            return dict(_LIKE_CONFIG)

        path = _ensure_like_config_file()

        if not os.path.isfile(path):
            log_err(f"like_config.json 不存在且无法创建: {path}")
            _LIKE_CONFIG_LOADED = True
            return dict(_LIKE_CONFIG)

        try:
            data = _read_json_file(path)

            if not isinstance(data, dict):
                log_err(f"like_config.json 内容不是 JSON 对象: {path}")
                _LIKE_CONFIG_LOADED = True
                return dict(_LIKE_CONFIG)

            ua = data.get("ua") or {}
            if isinstance(ua, dict):
                _LIKE_CONFIG["ua_profile"] = str(
                    ua.get("profile", "") or ""
                )
                _LIKE_CONFIG["ua_custom"] = str(
                    ua.get("custom", "") or ""
                )

            at = data.get("auto_task") or {}
            if isinstance(at, dict):
                try:
                    _LIKE_CONFIG["count"] = max(
                        1, min(1000, int(at.get(
                            "count", DEFAULT_LIKE_COUNT)))
                    )
                except Exception:
                    pass
                try:
                    _LIKE_CONFIG["interval"] = max(
                        10.0, float(at.get("interval", 60.0))
                    )
                except Exception:
                    pass
                try:
                    _LIKE_CONFIG["cooldown"] = max(
                        60.0, float(at.get("cooldown", 300.0))
                    )
                except Exception:
                    pass

                # 判断 selected_rooms 字段是否显式存在
                if "selected_rooms" in at:
                    _LIKE_CONFIG["selected_rooms_set"] = True
                    rooms = at.get("selected_rooms") or []
                    if isinstance(rooms, list):
                        _LIKE_CONFIG["selected_rooms"] = [
                            _parse_room_int(r) for r in rooms
                            if _parse_room_int(r) > 0
                        ]
                    else:
                        _LIKE_CONFIG["selected_rooms"] = []
                else:
                    _LIKE_CONFIG["selected_rooms_set"] = False
                    _LIKE_CONFIG["selected_rooms"] = []

            _log(
                f"已读取 like_config.json: {path} "
                f"（count={_LIKE_CONFIG['count']} "
                f"interval={_LIKE_CONFIG['interval']} "
                f"cooldown={_LIKE_CONFIG['cooldown']} "
                f"selected_set={_LIKE_CONFIG['selected_rooms_set']} "
                f"selected={len(_LIKE_CONFIG['selected_rooms'])}）",
                show=True,
            )

        except json.JSONDecodeError as e:
            log_err(f"like_config.json 格式错误 ({path}): {e}")
        except Exception as e:
            log_err(f"读取 like_config.json 失败 ({path}): {e}")

        _LIKE_CONFIG_LOADED = True

        # 同步到全局参数缓存（供 _global_start_next_auto_like 兜底使用）
        if not _GLOBAL_MONITOR.get("running") and not _GLOBAL_MONITOR.get("preparing"):
            try:
                _GLOBAL_MONITOR["params"] = {
                    "count": _LIKE_CONFIG["count"],
                    "interval": _LIKE_CONFIG["interval"],
                    "cooldown": _LIKE_CONFIG["cooldown"],
                }
            except Exception:
                pass

        return dict(_LIKE_CONFIG)


def _save_like_config(**updates):
    with _LIKE_CONFIG_LOCK:
        # 传了 selected_rooms 就显式置位
        if "selected_rooms" in updates:
            _LIKE_CONFIG["selected_rooms_set"] = True

        for k, v in updates.items():
            if k in _LIKE_CONFIG:
                _LIKE_CONFIG[k] = v
        cfg = dict(_LIKE_CONFIG)

    if not _GLOBAL_MONITOR.get("running") and not _GLOBAL_MONITOR.get("preparing"):
        try:
            _GLOBAL_MONITOR["params"] = {
                "count": int(cfg.get("count", DEFAULT_LIKE_COUNT)),
                "interval": float(cfg.get("interval", 60.0)),
                "cooldown": float(cfg.get("cooldown", 300.0)),
            }
        except Exception:
            pass

    path = _like_config_path()

    auto_task = {
        "count": int(cfg.get("count", DEFAULT_LIKE_COUNT)),
        "interval": float(cfg.get("interval", 60.0)),
        "cooldown": float(cfg.get("cooldown", 300.0)),
    }
    # 只有用户显式设置过才写 selected_rooms 字段
    if cfg.get("selected_rooms_set"):
        auto_task["selected_rooms"] = list(
            cfg.get("selected_rooms", [])
        )

    data = {
        "version": 1,
        "ua": {
            "profile": cfg.get("ua_profile", "") or "",
            "custom": cfg.get("ua_custom", "") or "",
        },
        "auto_task": auto_task,
    }

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write_json(path, data)
    except Exception as e:
        log_err(f"保存 like_config.json 失败 ({path}): {e}")


# ============================================================
# 全局状态
# ============================================================

_GLOBAL_LOCK = threading.Lock()

_GLOBAL_ROOMS = {}
_GLOBAL_ROOM_INFO = {}
_GLOBAL_ROOMS_LOADED = False
_GLOBAL_ROOMS_MTIME = 0.0
_GLOBAL_ROOMS_PATH = ""
_GLOBAL_PREFETCH_STARTED = False
_GLOBAL_PERIODIC_REFRESH_STARTED = False

_GLOBAL_MONITOR = {
    "running": False,
    "preparing": False,
    "prepared_count": 0,
    "total_count": 0,
    "thread": None,
    "stop_event": threading.Event(),
    "selected_rids": [],
    "params": {
        "count": DEFAULT_LIKE_COUNT,
        "interval": 60.0,
        "cooldown": 300.0,
    },
    "handled": set(),
}

_GLOBAL_AUTO_QUEUE_LOCK = threading.Lock()
_GLOBAL_AUTO_PENDING = []
_GLOBAL_CURRENT_AUTO_ROOM = None
_GLOBAL_CURRENT_AUTO_START = 0.0
_GLOBAL_MANAGER_SEEN_RUNNING = False

_GLOBAL_UI_SUBSCRIBERS = set()
_GLOBAL_UI_SUB_LOCK = threading.Lock()


# ============================================================
# 解析工具
# ============================================================

def _get_info_data(info):
    if not isinstance(info, dict):
        return {}
    data = info.get("data")
    if isinstance(data, dict):
        return data
    return info


def _extract_room_uid_from_info(info):
    if not isinstance(info, dict):
        return 0
    data = _get_info_data(info)
    for key in ("uid", "anchor_uid", "room_uid"):
        v = data.get(key)
        if v is None:
            continue
        try:
            uid = int(v)
            if uid > 0:
                return uid
        except Exception:
            continue
    return 0


def _parse_live_from_info(info):
    if not isinstance(info, dict):
        return None
    data = _get_info_data(info)

    for key in ("live_status", "liveStatus"):
        if key in data:
            v = data.get(key)
            try:
                return int(v) == 1
            except Exception:
                return bool(v)

    for key in ("is_live", "isLive", "living", "live"):
        if key in data:
            v = data.get(key)
            try:
                if isinstance(v, str):
                    return v.lower() in (
                        "1", "true", "yes", "live", "直播中", "开播",
                    )
                return bool(v)
            except Exception:
                return False

    for key in ("data", "room_info", "roomInfo", "room"):
        nested = data.get(key)
        if isinstance(nested, dict):
            return _parse_live_from_info(nested)

    return None


# ============================================================
# B 站房间信息请求
# ============================================================

def _fetch_room_info_sync(rid):
    rid = _parse_room_int(rid)
    if rid <= 0:
        return {}

    async def fetch():
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=12)
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": f"https://live.bilibili.com/{rid}",
            "Origin": "https://live.bilibili.com",
            "Accept": "application/json, text/plain, */*",
        }

        try:
            from like_report import get_current_ua
            ua = get_current_ua()
            if ua:
                headers["User-Agent"] = ua
        except Exception:
            pass

        async with aiohttp.ClientSession(
            timeout=timeout, headers=headers,
        ) as session:
            async with session.get(
                BILI_ROOM_INFO_URL, params={"room_id": rid},
            ) as resp:
                if resp.status != 200:
                    log_err(f"房间信息 HTTP {resp.status} room={rid}")
                    return {}
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    return {}
                if not isinstance(payload, dict):
                    return {}
                if int(payload.get("code", 0) or 0) != 0:
                    log_err(
                        f"房间信息错误 room={rid} "
                        f"code={payload.get('code')} "
                        f"msg={payload.get('message')}"
                    )
                return payload

    try:
        return asyncio.run(fetch())
    except Exception as e:
        log_err(f"请求房间信息失败 room={rid}: {e}")
        return {}


# ============================================================
# 全局房间表（mtime 缓存，幂等加载）
# ============================================================

def _load_rooms_json_to_global(force=True):
    """从 rooms.json 读取房间。

    - force=True: 强制重读
    - force=False: 只在文件 mtime 变化时重读

    返回 True 表示发生了重读，False 表示命中缓存。
    """
    global _GLOBAL_ROOMS_LOADED, _GLOBAL_ROOMS_MTIME, _GLOBAL_ROOMS_PATH

    path = _ensure_rooms_json_file()

    try:
        mtime = os.path.getmtime(path) if os.path.isfile(path) else 0.0
    except Exception:
        mtime = 0.0

    with _GLOBAL_LOCK:
        if (
            not force
            and _GLOBAL_ROOMS_LOADED
            and _GLOBAL_ROOMS_PATH == path
            and _GLOBAL_ROOMS_MTIME == mtime
        ):
            return False

    if not os.path.isfile(path):
        log_err(f"rooms.json 不存在: {path}")
        with _GLOBAL_LOCK:
            _GLOBAL_ROOMS.clear()
            _GLOBAL_ROOM_INFO.clear()
            _GLOBAL_ROOMS_LOADED = True
            _GLOBAL_ROOMS_PATH = path
            _GLOBAL_ROOMS_MTIME = 0.0
        return True

    try:
        data = _read_json_file(path)
    except json.JSONDecodeError as e:
        log_err(f"rooms.json 格式错误 ({path}): {e}")
        with _GLOBAL_LOCK:
            _GLOBAL_ROOMS.clear()
            _GLOBAL_ROOM_INFO.clear()
            _GLOBAL_ROOMS_LOADED = True
            _GLOBAL_ROOMS_PATH = path
            _GLOBAL_ROOMS_MTIME = mtime
        return True
    except Exception as e:
        log_err(f"读取 rooms.json 失败 ({path}): {e}")
        with _GLOBAL_LOCK:
            _GLOBAL_ROOMS.clear()
            _GLOBAL_ROOM_INFO.clear()
            _GLOBAL_ROOMS_LOADED = True
            _GLOBAL_ROOMS_PATH = path
            _GLOBAL_ROOMS_MTIME = mtime
        return True

    raw_rooms = data.get("rooms", []) if isinstance(data, dict) else data
    if not isinstance(raw_rooms, list):
        log_err(f"rooms.json 中 rooms 不是数组: {path}")
        raw_rooms = []

    new_rooms = {}
    for item in raw_rooms:
        if isinstance(item, (int, str)):
            rid = _parse_room_int(item)
            uid = 0
            name = ""
        elif isinstance(item, dict):
            rid = _parse_room_int(
                item.get("room_id") or item.get("roomid")
                or item.get("roomId") or item.get("id")
            )
            uid = item.get("anchor_uid") or item.get("uid") or 0
            name = item.get("anchor_name") or item.get("name") or ""
        else:
            continue

        if rid <= 0:
            continue

        try:
            uid_int = int(uid or 0)
        except Exception:
            uid_int = 0

        new_rooms[rid] = {
            "room_id": rid,
            "anchor_uid": uid_int,
            "anchor_name": str(name or ""),
        }

    candidates = _iter_rooms_json_candidates()
    preview = candidates[:5]
    if preview and force:
        _log(
            "rooms.json 候选路径（前 5 个）:\n  "
            + "\n  ".join(preview),
            show=False,
        )
    if force:
        _log(f"rooms.json 最终路径: {path}", show=True)

    with _GLOBAL_LOCK:
        # 只清理已删除房间的缓存，保留其他房间的开播状态缓存
        removed = set(_GLOBAL_ROOMS.keys()) - set(new_rooms.keys())
        for rid in removed:
            _GLOBAL_ROOM_INFO.pop(rid, None)

        _GLOBAL_ROOMS.clear()
        _GLOBAL_ROOMS.update(new_rooms)
        _GLOBAL_ROOMS_LOADED = True
        _GLOBAL_ROOMS_PATH = path
        _GLOBAL_ROOMS_MTIME = mtime
        count = len(_GLOBAL_ROOMS)

    if count > 0 and force:
        _log(f"已读取房间配置：{count} 个房间（{path}）", show=True)
    elif count == 0 and force:
        log_err(
            f"rooms.json 中没有任何有效房间号: {path}。"
            '请编辑该文件，形如 {"rooms": [1768500100]}'
        )

    return True


def _ensure_global_rooms_loaded():
    with _GLOBAL_LOCK:
        loaded = _GLOBAL_ROOMS_LOADED
    _load_rooms_json_to_global(force=not loaded)


def _upsert_global_room(rid, uid=0, name=""):
    """仅更新已存在房间的信息，不新增房间。"""
    rid = _parse_room_int(rid)
    if rid <= 0:
        return
    with _GLOBAL_LOCK:
        room = _GLOBAL_ROOMS.get(rid)
        if room is None:
            return
        if uid:
            try:
                room["anchor_uid"] = int(uid)
            except Exception:
                pass
        if name:
            room["anchor_name"] = str(name)


def _get_global_rooms_snapshot():
    with _GLOBAL_LOCK:
        return [dict(room) for room in _GLOBAL_ROOMS.values()]


def _get_global_room(rid):
    rid = _parse_room_int(rid)
    with _GLOBAL_LOCK:
        room = _GLOBAL_ROOMS.get(rid)
        return dict(room) if room else None


def _set_global_room_info(rid, uid, live):
    rid = _parse_room_int(rid)
    if rid <= 0:
        return
    with _GLOBAL_LOCK:
        cached = _GLOBAL_ROOM_INFO.get(rid) or {}
        if uid:
            cached["uid"] = int(uid)
        if live is not None:
            cached["live"] = bool(live)
        cached["ts"] = time.time()
        _GLOBAL_ROOM_INFO[rid] = cached

        room = _GLOBAL_ROOMS.get(rid)
        if room is not None and uid:
            room["anchor_uid"] = int(uid)


def _get_global_room_info(rid):
    rid = _parse_room_int(rid)
    with _GLOBAL_LOCK:
        cached = _GLOBAL_ROOM_INFO.get(rid)
        return dict(cached) if cached else {}


def _room_info_expired(rid):
    rid = _parse_room_int(rid)
    if rid <= 0:
        return True
    with _GLOBAL_LOCK:
        cached = _GLOBAL_ROOM_INFO.get(rid)
        if not cached or "live" not in cached:
            return True
        try:
            ts = float(cached.get("ts", 0) or 0)
        except Exception:
            ts = 0.0
        return (time.time() - ts) > ROOM_INFO_CACHE_TTL


# ============================================================
# 通知
# ============================================================

def _notify_all_subscribers():
    with _GLOBAL_UI_SUB_LOCK:
        subs = list(_GLOBAL_UI_SUBSCRIBERS)
    for cb in subs:
        try:
            cb()
        except Exception as e:
            log_err(f"UI 订阅通知失败: {e}")


# ============================================================
# 自动点赞队列
# ============================================================

def _global_enqueue_auto_like(rid, uid=0):
    rid = _parse_room_int(rid)
    if rid <= 0:
        return

    with _GLOBAL_AUTO_QUEUE_LOCK:
        if rid == _GLOBAL_CURRENT_AUTO_ROOM:
            return
        for pending_rid, _ in _GLOBAL_AUTO_PENDING:
            if pending_rid == rid:
                return
        _GLOBAL_AUTO_PENDING.append((rid, int(uid or 0)))

    _notify_all_subscribers()
    _global_start_next_auto_like()


def _global_start_next_auto_like():
    global _GLOBAL_CURRENT_AUTO_ROOM
    global _GLOBAL_CURRENT_AUTO_START
    global _GLOBAL_MANAGER_SEEN_RUNNING

    with _GLOBAL_AUTO_QUEUE_LOCK:
        if _GLOBAL_CURRENT_AUTO_ROOM is not None:
            return
        if not _GLOBAL_AUTO_PENDING:
            return
        rid, uid = _GLOBAL_AUTO_PENDING.pop(0)
        _GLOBAL_CURRENT_AUTO_ROOM = rid
        _GLOBAL_CURRENT_AUTO_START = time.time()
        _GLOBAL_MANAGER_SEEN_RUNNING = False

    # 始终从配置文件读取参数
    cfg = _load_like_config()
    count = cfg.get("count", DEFAULT_LIKE_COUNT)
    interval = cfg.get("interval", 60.0)
    cooldown = cfg.get("cooldown", 300.0)

    _notify_all_subscribers()

    def worker():
        ok = False
        error = ""
        try:
            from like_report import auto_like_manager
            auto_like_manager.set_target(
                rid, count=count,
                interval=interval, cooldown=cooldown,
            )
            ok = bool(auto_like_manager.start())
        except Exception as e:
            error = str(e)

        if ok:
            _notify_all_subscribers()
            _global_schedule_poll()
        else:
            log_err(f"房间 {rid} 自动点赞启动失败: {error or '未知错误'}")
            global _GLOBAL_CURRENT_AUTO_ROOM
            with _GLOBAL_AUTO_QUEUE_LOCK:
                _GLOBAL_CURRENT_AUTO_ROOM = None
            _notify_all_subscribers()
            _global_start_next_auto_like()

    threading.Thread(
        target=worker, daemon=True,
        name=f"GlobalAutoLikeStart-{rid}",
    ).start()


def _global_schedule_poll():
    threading.Thread(
        target=_global_poll_worker, daemon=True,
        name="GlobalAutoLikePoll",
    ).start()


def _global_poll_worker():
    global _GLOBAL_CURRENT_AUTO_ROOM
    global _GLOBAL_MANAGER_SEEN_RUNNING

    while True:
        with _GLOBAL_AUTO_QUEUE_LOCK:
            rid = _GLOBAL_CURRENT_AUTO_ROOM
        if rid is None:
            return

        try:
            from like_report import auto_like_manager
            running = bool(auto_like_manager.is_enabled())
        except Exception:
            running = False

        now = time.time()
        if running:
            _GLOBAL_MANAGER_SEEN_RUNNING = True
            time.sleep(1.0)
            continue
        if (
            not _GLOBAL_MANAGER_SEEN_RUNNING
            and now - _GLOBAL_CURRENT_AUTO_START < 5.0
        ):
            time.sleep(1.0)
            continue

        with _GLOBAL_AUTO_QUEUE_LOCK:
            _GLOBAL_CURRENT_AUTO_ROOM = None
        _notify_all_subscribers()
        _global_start_next_auto_like()
        return


# ============================================================
# 全局开播监控
# ============================================================

def _global_live_monitor_worker(selected_rids, params, stop_event):
    interval = max(10.0, float(params.get("interval", 60.0)))

    with _GLOBAL_LOCK:
        handled = _GLOBAL_MONITOR["handled"]

    while not stop_event.is_set():
        for rid in selected_rids:
            if stop_event.is_set():
                break
            try:
                info = _fetch_room_info_sync(rid)
                uid = _extract_room_uid_from_info(info)
                live = _parse_live_from_info(info)
                _set_global_room_info(rid, uid, live)
                _notify_all_subscribers()

                if live is True:
                    with _GLOBAL_LOCK:
                        already = rid in handled
                        if not already:
                            handled.add(rid)
                    if not already:
                        _global_enqueue_auto_like(rid, uid)
                elif live is False:
                    with _GLOBAL_LOCK:
                        handled.discard(rid)
            except Exception as e:
                log_err(f"开播检测失败 room={rid}: {e}")

            if stop_event.wait(0.25):
                break

        if stop_event.wait(interval):
            break

    with _GLOBAL_LOCK:
        _GLOBAL_MONITOR["running"] = False
        _GLOBAL_MONITOR["thread"] = None

    _notify_all_subscribers()


def _prepare_rooms_for_monitor(selected_rids, stop_event):
    remain = list(selected_rids)

    with _GLOBAL_LOCK:
        _GLOBAL_MONITOR["prepared_count"] = 0
        _GLOBAL_MONITOR["total_count"] = len(remain)

    _notify_all_subscribers()

    ok_rids = []
    rounds = 0
    max_rounds = 5

    while remain and rounds < max_rounds:
        if stop_event.is_set():
            return []

        rounds += 1
        next_remain = []

        for rid in remain:
            if stop_event.is_set():
                return []

            try:
                info = _fetch_room_info_sync(rid)
                uid = _extract_room_uid_from_info(info)
                live = _parse_live_from_info(info)

                if info and ("live_status" in _get_info_data(info)
                             or uid > 0):
                    _set_global_room_info(rid, uid, live)
                    ok_rids.append(rid)

                    with _GLOBAL_LOCK:
                        _GLOBAL_MONITOR["prepared_count"] = len(ok_rids)

                    _notify_all_subscribers()
                else:
                    next_remain.append(rid)

            except Exception as e:
                log_err(f"准备房间数据失败 room={rid}: {e}")
                next_remain.append(rid)

            if stop_event.wait(0.3):
                return []

        if next_remain and not stop_event.is_set():
            if stop_event.wait(3.0):
                return []
            remain = next_remain

    return ok_rids


def _global_prepare_and_monitor_worker(
    selected_rids, params, stop_event,
):
    ok_rids = _prepare_rooms_for_monitor(selected_rids, stop_event)

    if stop_event.is_set():
        with _GLOBAL_LOCK:
            _GLOBAL_MONITOR["preparing"] = False
            _GLOBAL_MONITOR["running"] = False
        _notify_all_subscribers()
        return

    if not ok_rids:
        log_err(
            f"监控启动失败：{len(selected_rids)} 个房间均未拿到数据，"
            "请检查网络或房间号"
        )
        with _GLOBAL_LOCK:
            _GLOBAL_MONITOR["preparing"] = False
            _GLOBAL_MONITOR["running"] = False
            _GLOBAL_MONITOR["thread"] = None
        _notify_all_subscribers()
        return

    with _GLOBAL_LOCK:
        _GLOBAL_MONITOR["preparing"] = False
        _GLOBAL_MONITOR["running"] = True
        _GLOBAL_MONITOR["selected_rids"] = list(ok_rids)
        _GLOBAL_MONITOR["handled"] = set()

    _notify_all_subscribers()

    _global_live_monitor_worker(ok_rids, params, stop_event)


def global_start_live_monitor(selected_rids, params):
    with _GLOBAL_LOCK:
        m = _GLOBAL_MONITOR

        if m.get("preparing") or m.get("running"):
            m["stop_event"].set()

        m["selected_rids"] = list(selected_rids)
        m["params"] = {
            "count": max(1, min(1000, int(
                params.get("count", DEFAULT_LIKE_COUNT)))),
            "interval": max(10.0, float(params.get("interval", 60.0))),
            "cooldown": max(60.0, float(params.get("cooldown", 300.0))),
        }
        m["handled"] = set()
        m["preparing"] = True
        m["running"] = False
        m["prepared_count"] = 0
        m["total_count"] = len(selected_rids)

        stop_event = threading.Event()
        m["stop_event"] = stop_event

        thread = threading.Thread(
            target=_global_prepare_and_monitor_worker,
            args=(list(selected_rids), dict(m["params"]), stop_event),
            daemon=True, name="GlobalLiveMonitor",
        )
        m["thread"] = thread
        thread.start()

    _notify_all_subscribers()


def global_stop_live_monitor():
    with _GLOBAL_LOCK:
        m = _GLOBAL_MONITOR
        m["stop_event"].set()
        m["running"] = False
        m["preparing"] = False
        m["thread"] = None
        m["selected_rids"] = []
    _notify_all_subscribers()


def global_monitor_status():
    with _GLOBAL_LOCK:
        m = _GLOBAL_MONITOR
        has_rooms = len(_GLOBAL_ROOMS) > 0
        return {
            "running": bool(m["running"]),
            "preparing": bool(m.get("preparing")),
            "prepared_count": int(m.get("prepared_count", 0)),
            "total_count": int(m.get("total_count", 0)),
            "selected_rids": list(m["selected_rids"]),
            "params": dict(m["params"]),
            "has_rooms": has_rooms,
            "rooms_count": len(_GLOBAL_ROOMS),
        }


def global_auto_like_status():
    with _GLOBAL_AUTO_QUEUE_LOCK:
        return {
            "current_room": _GLOBAL_CURRENT_AUTO_ROOM,
            "pending": list(_GLOBAL_AUTO_PENDING),
        }


# ============================================================
# 预取 & 周期刷新（预取线程常驻）
# ============================================================

def _ensure_global_prefetch():
    global _GLOBAL_PREFETCH_STARTED
    with _GLOBAL_LOCK:
        if _GLOBAL_PREFETCH_STARTED:
            return
        _GLOBAL_PREFETCH_STARTED = True

    def worker():
        while True:
            try:
                # 每次循环先检查 rooms.json 是否变化
                changed = _load_rooms_json_to_global(force=False)

                rooms = _get_global_rooms_snapshot()
                pending = []
                for room in rooms:
                    rid = _parse_room_int(room.get("room_id"))
                    if rid <= 0:
                        continue
                    if _room_info_expired(rid):
                        pending.append(rid)

                if pending:
                    for rid in pending:
                        try:
                            info = _fetch_room_info_sync(rid)
                            uid = _extract_room_uid_from_info(info)
                            live = _parse_live_from_info(info)
                            _set_global_room_info(rid, uid, live)
                            _notify_all_subscribers()
                        except Exception as e:
                            log_err(f"预取房间信息失败 room={rid}: {e}")
                        time.sleep(0.5)

                    if changed:
                        _log(
                            f"rooms.json 变化后已预取 "
                            f"{len(pending)} 个房间",
                            show=False,
                        )
                else:
                    # 无待预取时，等待一段时间再检查 mtime
                    time.sleep(PREFETCH_IDLE_SLEEP)

            except Exception as e:
                log_err(f"预取线程异常: {e}")
                try:
                    time.sleep(10)
                except Exception:
                    return

    threading.Thread(
        target=worker, daemon=True,
        name="GlobalRoomPrefetch",
    ).start()


def _global_periodic_refresh_worker():
    while True:
        try:
            time.sleep(PERIODIC_REFRESH_INTERVAL)
        except Exception:
            return

        try:
            mon = global_monitor_status()
            monitored = set(mon.get("selected_rids", [])) \
                if mon.get("running") else set()
            rooms = _get_global_rooms_snapshot()

            for room in rooms:
                rid = _parse_room_int(room.get("room_id"))
                if rid <= 0 or rid in monitored:
                    continue
                try:
                    info = _fetch_room_info_sync(rid)
                    uid = _extract_room_uid_from_info(info)
                    live = _parse_live_from_info(info)
                    _set_global_room_info(rid, uid, live)
                    _notify_all_subscribers()
                except Exception as e:
                    log_err(f"周期刷新房间 {rid} 失败: {e}")
                try:
                    time.sleep(PERIODIC_REFRESH_ROOM_GAP)
                except Exception:
                    return
        except Exception as e:
            log_err(f"周期刷新异常: {e}")


def _ensure_periodic_refresh():
    global _GLOBAL_PERIODIC_REFRESH_STARTED
    with _GLOBAL_LOCK:
        if _GLOBAL_PERIODIC_REFRESH_STARTED:
            return
        _GLOBAL_PERIODIC_REFRESH_STARTED = True

    threading.Thread(
        target=_global_periodic_refresh_worker,
        daemon=True, name="GlobalPeriodicRefresh",
    ).start()


def prefetch_like_panel_data():
    _log(f"点赞面板配置文件路径: {_find_rooms_json()}", show=True)
    _log(f"点赞面板配置路径: {_like_config_path()}", show=True)

    _ensure_rooms_json_file()
    _ensure_like_config_file()
    _load_rooms_json_to_global(force=True)
    _load_like_config(force=True)
    _ensure_global_prefetch()
    _ensure_periodic_refresh()

    rooms = _get_global_rooms_snapshot()
    if rooms:
        _log(f"点赞面板预取启动：{len(rooms)} 个房间", show=False)
    else:
        log_err(
            f"点赞面板预取未启动：房间列表为空。"
            f"请编辑 {_find_rooms_json()}"
        )


# ============================================================
# LikePanel
# ============================================================

class LikePanel(_SafeToplevelMixin):
    """点赞面板：UA 管理、手动任务、多主播开播自动点赞。"""

    def __init__(self, parent, room_provider=None):
        # room_provider 保留兼容，但不再使用
        self.room_provider = room_provider

        self.destroyed = False
        self._closing = False

        self._pending_uid = {}
        self._uid_lock = threading.Lock()
        self._like_lock = threading.Lock()
        self._manual_busy = False
        self._uid_request_generation = 0

        self._ui_queue = queue.Queue()
        self._ui_pump_id = None

        self._auto_list_initialized = False
        self._auto_room_list_rooms = []

        self._scroll_canvas = None
        self._scroll_frame = None
        self._scroll_window_id = None

        self._global_subscriber = self._on_global_state_changed
        self._global_refresh_after_id = None

        # 强制重读磁盘配置
        self._like_config = _load_like_config(force=True)

        self.win = tk.Toplevel(parent)
        self.win.title("点赞管理")
        self.win.configure(bg=BG_MAIN)
        self.win.transient(parent)

        try:
            screen_height = self.win.winfo_screenheight()
            window_height = min(860, max(640, screen_height - 100))
        except Exception:
            window_height = 760

        _center(self.win, 860, window_height)
        self.win.minsize(760, 600)

        _ensure_dialog_style()
        _install_combobox_listbox_style(self.win)
        self._configure_styles()

        # 强制重读 rooms.json
        _load_rooms_json_to_global(force=True)
        _ensure_global_prefetch()
        _ensure_periodic_refresh()

        self._build_bottom_bar()
        self._build_scroll_area()
        self._build_header()
        self._build_ua_section()
        self._build_manual_like_section()
        self._build_auto_like_section()

        self.win.protocol("WM_DELETE_WINDOW", self._close)
        self._start_ui_pump()

        with _GLOBAL_UI_SUB_LOCK:
            _GLOBAL_UI_SUBSCRIBERS.add(self._global_subscriber)

        try:
            from like_report import auto_like_manager
            auto_like_manager.set_status_callback(self._on_auto_status)
        except Exception as e:
            log_err(f"LikePanel 初始化失败: {e}")

        # 立即执行一次，避免首次打开面板时短暂显示默认值
        self._refresh_all()
        self._restore_global_state_to_ui()

        # 随后再定时兜底一次
        self._safe_after(50, self._refresh_all)
        self._safe_after(120, self._restore_global_state_to_ui)

    # ============================================================
    # 样式
    # ============================================================

    def _configure_styles(self):
        style = ttk.Style(self.win)
        try:
            style.configure(
                "LikePanel.TCombobox",
                fieldbackground=BG_INPUT,
                background=BG_INPUT,
                foreground=FG_MAIN,
                arrowcolor=ACCENT,
                bordercolor=BG_BORDER,
                lightcolor=BG_BORDER,
                darkcolor=BG_BORDER,
                padding=(8, 5),
                font=FONT_SMALL,
            )
            style.map(
                "LikePanel.TCombobox",
                fieldbackground=[
                    ("readonly", BG_INPUT),
                    ("disabled", BG_PANEL),
                ],
                foreground=[
                    ("readonly", FG_MAIN),
                    ("disabled", FG_DIM),
                ],
                selectbackground=[("readonly", ACCENT)],
                selectforeground=[("readonly", "#ffffff")],
            )
        except Exception:
            pass

    # ============================================================
    # 滚动
    # ============================================================

    def _build_scroll_area(self):
        container = tk.Frame(self.win, bg=BG_MAIN)
        container.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        self._scroll_canvas = tk.Canvas(
            container, bg=BG_MAIN, highlightthickness=0, bd=0,
        )
        self._scroll_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        scrollbar = tk.Scrollbar(
            container, orient=tk.VERTICAL,
            command=self._scroll_canvas.yview,
        )
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._scroll_canvas.configure(yscrollcommand=scrollbar.set)

        self._scroll_frame = tk.Frame(self._scroll_canvas, bg=BG_MAIN)
        self._scroll_window_id = self._scroll_canvas.create_window(
            (0, 0), window=self._scroll_frame, anchor="nw",
        )

        self._scroll_frame.bind(
            "<Configure>", self._on_scroll_content_config,
        )
        self._scroll_canvas.bind(
            "<Configure>", self._on_scroll_canvas_config,
        )
        self._scroll_canvas.bind("<MouseWheel>", self._on_scroll_wheel)
        self._scroll_frame.bind("<MouseWheel>", self._on_scroll_wheel)

    def _on_scroll_content_config(self, event=None):
        try:
            self._scroll_canvas.configure(
                scrollregion=self._scroll_canvas.bbox("all"),
            )
        except Exception:
            pass

    def _on_scroll_canvas_config(self, event):
        try:
            self._scroll_canvas.itemconfigure(
                self._scroll_window_id, width=event.width,
            )
        except Exception:
            pass

    def _on_scroll_wheel(self, event):
        if not self._ui_alive():
            return
        try:
            y0, y1 = self._scroll_canvas.yview()
            if (y1 - y0) >= 0.999:
                return
            delta = getattr(event, "delta", 0)
            if delta == 0:
                return
            if abs(delta) >= 120:
                step = -int(delta / 120)
            else:
                step = -1 if delta > 0 else 1
            self._scroll_canvas.yview_scroll(step, "units")
        except Exception:
            pass

    # ============================================================
    # UI 队列
    # ============================================================

    def _ui_alive(self):
        return not self.destroyed and not self._closing

    def _start_ui_pump(self):
        if not self._ui_alive():
            return
        try:
            self._ui_pump_id = self.win.after(30, self._pump_ui_queue)
        except Exception:
            self._ui_pump_id = None

    def _pump_ui_queue(self):
        self._ui_pump_id = None
        if not self._ui_alive():
            self._discard_ui_queue()
            return

        processed = 0
        while processed < 200:
            try:
                callback = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            if not self._ui_alive():
                self._discard_ui_queue()
                return
            try:
                callback()
            except Exception as e:
                log_err(f"UI 回调执行失败: {e}")

        if self._ui_alive():
            try:
                self._ui_pump_id = self.win.after(30, self._pump_ui_queue)
            except Exception:
                self._ui_pump_id = None

    def _discard_ui_queue(self):
        while True:
            try:
                self._ui_queue.get_nowait()
            except queue.Empty:
                break

    def _ui_call(self, callback):
        if not self._ui_alive():
            return
        try:
            self._ui_queue.put(callback)
        except Exception:
            pass

    # ============================================================
    # 全局订阅
    # ============================================================

    def _on_global_state_changed(self):
        if not self._ui_alive():
            return
        if self._global_refresh_after_id is not None:
            return
        try:
            self._global_refresh_after_id = self.win.after(
                60, self._dispatch_global_refresh,
            )
        except Exception:
            self._global_refresh_after_id = None

    def _dispatch_global_refresh(self):
        self._global_refresh_after_id = None
        if not self._ui_alive():
            return
        self._ui_call(self._apply_global_refresh)

    def _apply_global_refresh(self):
        if not self._ui_alive():
            return
        try:
            self._refresh_auto_btn()
            self._refresh_auto_room_list()
            self._refresh_auto_state_labels()
        except Exception as e:
            log_err(f"全局状态刷新失败: {e}")

    def _refresh_auto_state_labels(self):
        """状态提示标签：只显示状态词，不再拼接房间数量。"""
        if not self._ui_alive():
            return
        mon = global_monitor_status()
        auto = global_auto_like_status()

        try:
            if not mon.get("has_rooms"):
                self._auto_status_lbl.config(
                    text="未找到房间配置",
                    fg=BTN_DANGER,
                )
            elif mon.get("preparing"):
                self._auto_status_lbl.config(
                    text="准备中", fg=WARN,
                )
            elif mon.get("running"):
                self._auto_status_lbl.config(
                    text="监控中", fg=ACCENT,
                )
            elif auto["current_room"]:
                self._auto_status_lbl.config(
                    text="自动点赞中", fg=ACCENT,
                )
            elif auto["pending"]:
                self._auto_status_lbl.config(
                    text="排队中", fg=WARN,
                )
            else:
                self._auto_status_lbl.config(
                    text="未启用", fg=FG_SUB,
                )
        except Exception:
            pass

    def _restore_global_state_to_ui(self):
        """从配置文件恢复 UI。严格只用 like_config.json。"""
        if not self._ui_alive():
            return

        auto = global_auto_like_status()
        cfg = self._like_config or {}

        # ---- 参数：只用配置文件 ----
        try:
            count_val = cfg.get("count", DEFAULT_LIKE_COUNT)
            interval_val = cfg.get("interval", 60.0)
            cooldown_val = cfg.get("cooldown", 300.0)

            self._auto_count_spin.delete(0, tk.END)
            self._auto_count_spin.insert(0, str(int(count_val)))
            self._interval_spin.delete(0, tk.END)
            self._interval_spin.insert(0, str(int(interval_val)))
            self._cooldown_spin.delete(0, tk.END)
            self._cooldown_spin.insert(0, str(int(cooldown_val)))
        except Exception:
            pass

        # 选中房间由 _refresh_auto_room_list 处理（首次打开时从配置恢复）
        # 这里不做重复选中，避免和 _refresh_auto_room_list 打架

        # ---- UA：只用配置文件 ----
        self._apply_saved_ua()

        try:
            self._config_path_lbl.config(
                text=f"配置文件：{get_like_config_path()}"
            )
            self._rooms_path_lbl.config(
                text=f"房间配置：{get_rooms_json_path()}"
            )
        except Exception:
            pass

        self._refresh_auto_btn()
        self._refresh_auto_state_labels()

        # ---- 日志文案：不再附带房间数量 ----
        if auto["current_room"]:
            self._append_auto_log("正在执行自动点赞")
        elif auto["pending"]:
            self._append_auto_log("自动点赞任务排队中")

    def _apply_saved_ua(self):
        if not self._ui_alive():
            return
        cfg = self._like_config or {}

        try:
            from like_report import (
                current_ua_name, get_current_ua,
                set_ua_profile, set_custom_ua,
            )

            profile = cfg.get("ua_profile", "") or ""
            custom = cfg.get("ua_custom", "") or ""

            if profile:
                if current_ua_name() != profile:
                    try:
                        if not set_ua_profile(profile):
                            log_err(f"恢复 UA profile 失败: {profile}")
                    except Exception as e:
                        log_err(f"应用保存的 UA profile 失败: {e}")
            elif custom:
                if get_current_ua() != custom:
                    try:
                        set_custom_ua(custom)
                    except Exception as e:
                        log_err(f"应用保存的自定义 UA 失败: {e}")

            self._refresh_ua_label()
            try:
                self._ua_var.set(current_ua_name())
            except Exception:
                pass
        except Exception as e:
            log_err(f"应用保存的 UA 失败: {e}")

    def _append_auto_log(self, text):
        if not self._ui_alive():
            return
        try:
            self._auto_log_lbl.config(text=text, fg=FG_SUB)
        except Exception:
            pass

    # ============================================================
    # 辅助
    # ============================================================

    def _format_room_label(self, room):
        rid = room.get("room_id", "")
        name = room.get("anchor_name", "") or ""
        return f"{rid} · {name}" if name else str(rid)

    def _parse_room_input(self, value):
        return _parse_room_int(value)

    def _find_room(self, rid):
        return _get_global_room(rid)

    # ============================================================
    # UID 查询
    # ============================================================

    def _on_manual_room_changed(self, event=None):
        if not self._ui_alive():
            return
        rid = self._parse_room_input(self._manual_room_combo.get())
        if rid <= 0:
            return

        room = _get_global_room(rid)
        if room:
            uid = room.get("anchor_uid", 0)
            if uid:
                self._apply_uid(self._manual_uid_combo, uid)
                return

        cached = _get_global_room_info(rid)
        if cached and cached.get("uid"):
            self._apply_uid(self._manual_uid_combo, int(cached["uid"]))
            return

        self._async_lookup_uid(rid, self._manual_uid_combo)

    def _async_lookup_uid(self, rid, target_combo=None):
        rid = _parse_room_int(rid)
        if rid <= 0:
            return

        generation = None
        with self._uid_lock:
            if target_combo is self._manual_uid_combo:
                self._uid_request_generation += 1
                generation = self._uid_request_generation
            waiters = self._pending_uid.get(rid)
            if waiters is not None:
                waiters.append((target_combo, generation))
                return
            self._pending_uid[rid] = [(target_combo, generation)]

        def worker():
            info = {}
            try:
                info = _fetch_room_info_sync(rid)
            except Exception as e:
                log_err(f"房间信息查询失败 room={rid}: {e}")

            uid = _extract_room_uid_from_info(info)
            live = _parse_live_from_info(info) if info else None
            _set_global_room_info(rid, uid, live)
            _notify_all_subscribers()

            with self._uid_lock:
                waiters = self._pending_uid.pop(rid, [])

            def dispatch():
                if not self._ui_alive():
                    return
                for target, waiter_gen in waiters:
                    if waiter_gen is not None:
                        if waiter_gen != self._uid_request_generation:
                            continue
                        current_room = self._parse_room_input(
                            self._manual_room_combo.get(),
                        )
                        if current_room != rid:
                            continue
                    if uid > 0 and target is not None:
                        self._apply_uid(target, uid)
                self._refresh_auto_room_list()

            self._ui_call(dispatch)

        threading.Thread(
            target=worker, daemon=True,
            name=f"UIDLookup-{rid}",
        ).start()

    def _apply_uid(self, target_combo, uid):
        if not self._ui_alive() or target_combo is None:
            return
        try:
            if target_combo.winfo_exists():
                target_combo.set(str(uid))
        except Exception:
            pass

    # ============================================================
    # 自动任务开关
    # ============================================================

    def _on_auto_toggle(self):
        if not self._ui_alive():
            return

        mon = global_monitor_status()
        if mon["running"] or mon.get("preparing"):
            global_stop_live_monitor()
            return

        if not mon.get("has_rooms"):
            self._auto_log_lbl.config(
                text=(
                    "未找到任何房间配置。\n"
                    f"请编辑：{get_rooms_json_path()}\n"
                    '内容形如 {"rooms": [1768500100]}'
                ),
                fg=BTN_DANGER,
            )
            return

        selected = self._get_selected_rids()
        if not selected:
            self._auto_log_lbl.config(
                text="请先在列表中选择至少一个需要监控的房间",
                fg=BTN_DANGER,
            )
            return

        params = self._read_auto_params()

        _save_like_config(
            count=params["count"],
            interval=params["interval"],
            cooldown=params["cooldown"],
            selected_rooms=list(selected),
        )
        self._like_config = _load_like_config()

        global_start_live_monitor(selected, params)

        self._auto_log_lbl.config(
            text=(
                "启动中，正在读取各房间数据。"
                "数据就绪后自动进入监控。"
                "关闭本窗口后监控仍会继续运行。"
            ),
            fg=FG_SUB,
        )

    def _read_auto_params(self):
        try:
            count = int(self._auto_count_spin.get())
        except Exception:
            count = DEFAULT_LIKE_COUNT
        try:
            interval = float(self._interval_spin.get())
        except Exception:
            interval = 60.0
        try:
            cooldown = float(self._cooldown_spin.get())
        except Exception:
            cooldown = 300.0

        count = max(1, min(1000, count))
        interval = max(10.0, interval)
        cooldown = max(60.0, cooldown)

        return {"count": count, "interval": interval, "cooldown": cooldown}

    # ============================================================
    # 自动房间列表
    # ============================================================

    def _refresh_auto_room_list(self, event=None):
        if not self._ui_alive():
            return

        # 每次刷新前做一次 mtime 检查（开销极小）
        try:
            _load_rooms_json_to_global(force=False)
        except Exception as e:
            log_err(f"检查 rooms.json 变化失败: {e}")

        try:
            old_rids = set()
            try:
                for i in self._auto_room_listbox.curselection():
                    if 0 <= i < len(self._auto_room_list_rooms):
                        old_rids.add(self._auto_room_list_rooms[i])
            except Exception:
                pass

            first_init = not self._auto_list_initialized

            self._auto_room_listbox.delete(0, tk.END)
            self._auto_room_list_rooms = []

            rooms = _get_global_rooms_snapshot()

            if not rooms:
                try:
                    path = get_rooms_json_path()
                    exists = os.path.isfile(path)
                    self._auto_room_listbox.insert(
                        tk.END,
                        f"（rooms.json 存在={exists}，"
                        f"解析到 0 个房间）",
                    )
                    self._auto_room_listbox.insert(
                        tk.END, f"路径：{path}"
                    )
                    self._auto_room_listbox.insert(
                        tk.END,
                        '内容形如：{"rooms": [1768500100, 1756758622]}',
                    )
                except Exception:
                    self._auto_room_listbox.insert(
                        tk.END, "（未找到房间配置）"
                    )
                self._auto_list_initialized = True
                return

            for room in rooms:
                rid = _parse_room_int(room.get("room_id"))
                name = room.get("anchor_name", "") or ""

                info = _get_global_room_info(rid)
                uid = info.get("uid") or room.get("anchor_uid", 0) or 0
                live = info.get("live")

                if live is True:
                    live_text = "开播"
                elif live is False:
                    live_text = "未开播"
                else:
                    live_text = "未知"

                uid_text = str(uid) if uid else "查询中/未知"
                line = f"{rid}    UID:{uid_text}    状态:{live_text}"
                if name:
                    line += f"    主播:{name}"

                self._auto_room_listbox.insert(tk.END, line)
                self._auto_room_list_rooms.append(rid)

            selected = []
            cfg = self._like_config or {}

            if first_init:
                # 首次初始化：严格按配置文件
                if cfg.get("selected_rooms_set"):
                    saved = set(cfg.get("selected_rooms") or [])
                    selected = [
                        i for i, rid in enumerate(
                            self._auto_room_list_rooms)
                        if rid in saved
                    ]
                else:
                    # 配置文件未设置 → 默认全选前 50
                    selected = list(
                        range(len(self._auto_room_list_rooms))
                    )[:50]
            else:
                # 后续刷新：保持旧选择，只保留还存在的房间
                for i, rid in enumerate(self._auto_room_list_rooms):
                    if rid in old_rids:
                        selected.append(i)

            for i in selected:
                self._auto_room_listbox.selection_set(i)

            self._auto_list_initialized = True
        except Exception as e:
            log_err(f"刷新自动房间列表失败: {e}")

    def _on_select_all_rooms(self):
        if not self._ui_alive():
            return
        try:
            self._auto_room_listbox.selection_set(0, tk.END)
        except Exception:
            pass

    def _on_clear_room_selection(self):
        if not self._ui_alive():
            return
        try:
            self._auto_room_listbox.selection_clear(0, tk.END)
        except Exception:
            pass

    def _on_auto_list_double_click(self, event=None):
        if not self._ui_alive():
            return
        try:
            selection = self._auto_room_listbox.curselection()
            if not selection:
                return
            index = selection[0]
            if 0 <= index < len(self._auto_room_list_rooms):
                rid = self._auto_room_list_rooms[index]
                room = _get_global_room(rid)
                if room:
                    self._manual_room_combo.set(
                        self._format_room_label(room),
                    )
                    self._on_manual_room_changed()
        except Exception:
            pass

    def _get_selected_rids(self):
        result = []
        try:
            for i in self._auto_room_listbox.curselection():
                if 0 <= i < len(self._auto_room_list_rooms):
                    result.append(self._auto_room_list_rooms[i])
        except Exception:
            pass
        return list(dict.fromkeys(result))

    # ============================================================
    # 滚轮
    # ============================================================

    def _bind_combo_wheel(self, combo):
        def on_wheel(event):
            try:
                values = list(combo.cget("values"))
                if not values:
                    return "break"
                current = combo.get()
                try:
                    index = values.index(current)
                except ValueError:
                    index = -1
                delta = -1 if event.delta > 0 else 1
                new_index = (index + delta) % len(values)
                combo.set(values[new_index])
                combo.event_generate("<<ComboboxSelected>>")
            except Exception:
                pass
            return "break"
        combo.bind("<MouseWheel>", on_wheel)

    def _bind_spinbox_wheel(self, spin):
        def on_wheel(event):
            try:
                value = int(spin.get())
                low = int(float(spin.cget("from")))
                high = int(float(spin.cget("to")))
                delta = 1 if event.delta > 0 else -1
                value = max(low, min(high, value + delta))
                spin.delete(0, tk.END)
                spin.insert(0, str(value))
            except Exception:
                pass
            return "break"
        spin.bind("<MouseWheel>", on_wheel)

    # ============================================================
    # UA
    # ============================================================

    def _refresh_ua_label(self):
        if not self._ui_alive():
            return
        try:
            from like_report import (
                current_ua_name, get_current_ua, is_probe_done,
            )
            name = current_ua_name()
            probe = "探测完成" if is_probe_done() else "探测中"
            self._ua_status_lbl.config(
                text=f"{name}  |  {probe}", fg=ACCENT,
            )
            self._ua_input.delete(0, tk.END)
            self._ua_input.insert(0, get_current_ua())
        except Exception as e:
            log_err(f"刷新 UA 状态失败: {e}")

    def _on_ua_selected(self, event=None):
        try:
            self._ua_status_lbl.config(
                text=(
                    f"已选择 {self._ua_var.get()}，"
                    "请点击应用配置"
                ),
                fg=WARN,
            )
        except Exception:
            pass

    def _on_apply_ua(self):
        name = self._ua_var.get()
        if not name:
            return
        try:
            from like_report import set_ua_profile
            if set_ua_profile(name):
                self._refresh_ua_label()
                _save_like_config(ua_profile=name, ua_custom="")
                self._like_config = _load_like_config()
            else:
                self._ua_status_lbl.config(
                    text=f"未找到配置：{name}", fg=BTN_DANGER,
                )
        except Exception as e:
            self._ua_status_lbl.config(
                text=f"应用失败：{e}", fg=BTN_DANGER,
            )

    def _on_random_ua(self):
        try:
            from like_report import (
                apply_generated_ua, current_ua_name,
            )
            profile = apply_generated_ua()
            self._refresh_ua_label()

            try:
                name = current_ua_name()
                _save_like_config(ua_profile=name, ua_custom="")
                self._like_config = _load_like_config()
            except Exception:
                pass

            self._ua_status_lbl.config(
                text=f"已生成配置：{profile['name']}", fg=ACCENT,
            )
        except Exception as e:
            self._ua_status_lbl.config(
                text=f"生成失败：{e}", fg=BTN_DANGER,
            )

    def _on_apply_custom(self):
        ua = self._ua_input.get().strip()
        if not ua:
            self._ua_status_lbl.config(text="请输入 UA", fg=WARN)
            return
        try:
            from like_report import set_custom_ua
            if set_custom_ua(ua):
                self._refresh_ua_label()
                _save_like_config(ua_profile="", ua_custom=ua)
                self._like_config = _load_like_config()
                self._ua_status_lbl.config(
                    text="自定义 UA 已应用", fg=ACCENT,
                )
            else:
                self._ua_status_lbl.config(
                    text="自定义 UA 应用失败", fg=BTN_DANGER,
                )
        except Exception as e:
            self._ua_status_lbl.config(
                text=f"应用失败：{e}", fg=BTN_DANGER,
            )

    def _on_reset_ua(self):
        try:
            from like_report import reset_ua
            reset_ua()
            self._refresh_ua_label()
            _save_like_config(ua_profile="", ua_custom="")
            self._like_config = _load_like_config()
            self._ua_status_lbl.config(
                text="已恢复默认 UA", fg=ACCENT,
            )
        except Exception as e:
            self._ua_status_lbl.config(
                text=f"恢复失败：{e}", fg=BTN_DANGER,
            )

    def _on_reprobe(self):
        try:
            from like_report import start_probe_sync
            start_probe_sync()
            self._ua_status_lbl.config(
                text="正在重新探测", fg=WARN,
            )
            self._safe_after(1500, self._refresh_ua_label)
        except Exception as e:
            self._ua_status_lbl.config(
                text=f"探测失败：{e}", fg=BTN_DANGER,
            )

    # ============================================================
    # 手动任务
    # ============================================================

    def _on_manual_like(self):
        if not self._ui_alive():
            return
        room = self._parse_room_input(self._manual_room_combo.get())
        if room <= 0:
            self._manual_status_lbl.config(
                text="请先选择或输入有效房间号", fg=BTN_DANGER,
            )
            return

        with self._like_lock:
            if self._manual_busy:
                return
            self._manual_busy = True

        anchor_text = self._manual_uid_combo.get().strip()
        try:
            anchor = int(anchor_text) if anchor_text else 0
        except ValueError:
            anchor = 0
        try:
            count = int(self._manual_count_spin.get())
        except ValueError:
            count = DEFAULT_LIKE_COUNT
        count = max(1, min(1000, count))

        self._manual_status_lbl.config(
            text=f"正在准备任务，房间号：{room}", fg=WARN,
        )
        self._like_btn.config(state=tk.DISABLED, text="处理中")

        def worker():
            try:
                from like_report import _get_account
                try:
                    my_uid = int(getattr(_get_account(), "UID", 0) or 0)
                except Exception:
                    my_uid = 0

                if my_uid <= 0:
                    self._ui_call(lambda: self._on_like_done(
                        False, "无法获取当前账号 UID",
                    ))
                    return
                if anchor <= 0:
                    self._ui_call(lambda: self._on_like_done(
                        False, "无法确认主播 UID，请先完成房间信息查询",
                    ))
                    return

                self._ui_call(lambda: self._on_like_done(
                    False, "手动任务执行接口未接入，任务未执行",
                ))
            except Exception as e:
                err = str(e)
                self._ui_call(lambda: self._on_like_done(False, err))

        threading.Thread(
            target=worker, daemon=True,
            name=f"ManualTask-{room}",
        ).start()

    def _on_like_done(self, ok, msg):
        with self._like_lock:
            self._manual_busy = False
        if not self._ui_alive():
            return
        try:
            self._like_btn.config(state=tk.NORMAL, text="立即执行")
            self._manual_status_lbl.config(
                text=msg, fg=ACCENT if ok else BTN_DANGER,
            )
        except Exception:
            pass

    # ============================================================
    # 状态回调
    # ============================================================

    def _on_auto_status(self, status):
        if not self._ui_alive():
            return
        status = dict(status or {})

        def apply():
            if not self._ui_alive():
                return
            try:
                msg = status.get("last_msg", "")
                if msg:
                    self._auto_log_lbl.config(text=msg, fg=FG_SUB)

                rid = _parse_room_int(status.get("room_id", 0))
                if rid > 0 and not self._manual_room_combo.get().strip():
                    room = _get_global_room(rid)
                    if room:
                        self._manual_room_combo.set(
                            self._format_room_label(room),
                        )
                        self._on_manual_room_changed()
            except Exception as e:
                log_err(f"自动任务状态更新失败: {e}")

        self._ui_call(apply)

    def _refresh_all(self):
        if not self._ui_alive():
            return
        self._refresh_ua_label()
        self._refresh_auto_btn()
        self._refresh_auto_room_list()
        self._refresh_auto_state_labels()
        try:
            from like_report import current_ua_name
            self._ua_var.set(current_ua_name())
        except Exception:
            pass

    def _refresh_auto_btn(self):
        if not self._ui_alive():
            return
        try:
            mon = global_monitor_status()
            if mon["running"] or mon.get("preparing"):
                self._auto_toggle_btn.config(
                    text="停止监控",
                    bg=BTN_DANGER,
                    fg="#ffffff",
                    activebackground=BTN_DANGER_HOVER,
                )
            else:
                self._auto_toggle_btn.config(
                    text="开始监控开播",
                    bg=BTN_PRIMARY,
                    fg="#ffffff",
                    activebackground=BTN_PRIMARY_HOVER,
                )
        except Exception:
            pass

    # ============================================================
    # 页面构建
    # ============================================================

    def _build_header(self):
        header = tk.Frame(self._scroll_frame, bg=BG_MAIN)
        header.pack(fill=tk.X, padx=24, pady=(18, 10))

        tk.Label(
            header, text="点赞管理", fg=ACCENT, bg=BG_MAIN,
            font=FONT_TITLE,
        ).pack(anchor=tk.W)

        tk.Label(
            header, text="UA 配置、手动任务、多主播开播自动点赞",
            fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL,
        ).pack(anchor=tk.W, pady=(5, 0))

    def _build_ua_section(self):
        wrap = self._create_card(self._scroll_frame, pady=(0, 10))
        self._create_section_header(wrap, "UA 管理", "客户端请求配置")

        row1 = tk.Frame(wrap, bg=BG_CARD)
        row1.pack(fill=tk.X, padx=16, pady=(0, 8))
        self._create_label(row1, "预置", width=7).pack(side=tk.LEFT)

        try:
            from like_report import list_ua_profiles
            self._ua_values = list_ua_profiles()
        except Exception:
            self._ua_values = []

        self._ua_var = tk.StringVar()
        self._ua_combo = ttk.Combobox(
            row1, textvariable=self._ua_var,
            values=self._ua_values, state="readonly",
            width=23, font=FONT_SMALL,
            style="LikePanel.TCombobox",
        )
        self._ua_combo.pack(side=tk.LEFT, padx=(0, 8))
        self._ua_combo.bind(
            "<<ComboboxSelected>>", self._on_ua_selected,
        )

        self._mk_btn(
            row1, "应用", self._on_apply_ua,
            BTN_PRIMARY, BTN_PRIMARY_HOVER,
        ).pack(side=tk.LEFT, padx=(0, 6))
        self._mk_btn(
            row1, "随机配置", self._on_random_ua,
            BTN_INFO, BTN_INFO_HOVER,
        ).pack(side=tk.LEFT, padx=(0, 6))
        self._mk_btn(
            row1, "重新探测", self._on_reprobe,
            BTN_NEUTRAL, BTN_NEUTRAL_HOVER,
        ).pack(side=tk.LEFT)

        row2 = tk.Frame(wrap, bg=BG_CARD)
        row2.pack(fill=tk.X, padx=16, pady=(0, 8))
        self._create_label(row2, "自定义", width=7).pack(side=tk.LEFT)

        self._ua_input = self._make_input(row2)
        self._ua_input.pack(
            side=tk.LEFT, fill=tk.X, expand=True,
            padx=(0, 8), ipady=5,
        )

        self._mk_btn(
            row2, "应用配置", self._on_apply_custom,
            BTN_PRIMARY, BTN_PRIMARY_HOVER,
        ).pack(side=tk.LEFT, padx=(0, 6))
        self._mk_btn(
            row2, "恢复默认", self._on_reset_ua,
            BTN_NEUTRAL, BTN_NEUTRAL_HOVER,
        ).pack(side=tk.LEFT)

        self._ua_status_lbl = tk.Label(
            wrap, text="等待初始化", fg=FG_SUB, bg=BG_CARD,
            font=FONT_SMALL, anchor=tk.W,
        )
        self._ua_status_lbl.pack(
            fill=tk.X, padx=16, pady=(0, 8),
        )

        self._config_path_lbl = tk.Label(
            wrap,
            text=f"配置文件：{get_like_config_path()}",
            fg=FG_DIM, bg=BG_CARD,
            font=FONT_TINY, anchor=tk.W,
            wraplength=760, justify=tk.LEFT,
        )
        self._config_path_lbl.pack(
            fill=tk.X, padx=16, pady=(0, 4),
        )

        self._rooms_path_lbl = tk.Label(
            wrap,
            text=f"房间配置：{get_rooms_json_path()}",
            fg=FG_DIM, bg=BG_CARD,
            font=FONT_TINY, anchor=tk.W,
            wraplength=760, justify=tk.LEFT,
        )
        self._rooms_path_lbl.pack(
            fill=tk.X, padx=16, pady=(0, 12),
        )

    def _build_manual_like_section(self):
        wrap = self._create_card(self._scroll_frame)
        self._create_section_header(
            wrap, "手动任务", "手动配置单房间任务",
        )

        form = tk.Frame(wrap, bg=BG_CARD)
        form.pack(fill=tk.X, padx=16, pady=(0, 8))
        form.grid_columnconfigure(1, weight=1)
        form.grid_columnconfigure(3, weight=1)

        self._create_label(form, "房间号").grid(
            row=0, column=0, sticky="w",
            padx=(0, 8), pady=5,
        )

        self._manual_room_combo = self._make_room_combo(form)
        self._manual_room_combo.grid(
            row=0, column=1, sticky="ew",
            padx=(0, 14), pady=5,
        )
        self._manual_room_combo.bind(
            "<<ComboboxSelected>>", self._on_manual_room_changed,
        )
        self._manual_room_combo.bind(
            "<FocusOut>", self._on_manual_room_changed,
        )
        self._manual_room_combo.bind(
            "<Return>", self._on_manual_room_changed,
        )

        self._create_label(form, "主播 UID").grid(
            row=0, column=2, sticky="w",
            padx=(0, 8), pady=5,
        )
        self._manual_uid_combo = self._make_uid_combo(form)
        self._manual_uid_combo.grid(
            row=0, column=3, sticky="ew", pady=5,
        )

        self._create_label(form, "数量").grid(
            row=1, column=0, sticky="w",
            padx=(0, 8), pady=5,
        )
        self._manual_count_spin = self._make_spinbox(
            form, from_=1, to=1000,
            initial=DEFAULT_LIKE_COUNT, width=10,
        )
        self._manual_count_spin.grid(
            row=1, column=1, sticky="w", pady=5,
        )

        bottom = tk.Frame(wrap, bg=BG_CARD)
        bottom.pack(fill=tk.X, padx=16, pady=(4, 12))

        self._manual_status_lbl = tk.Label(
            bottom, text="等待操作", fg=FG_DIM, bg=BG_CARD,
            font=FONT_SMALL, anchor=tk.W,
            wraplength=520, justify=tk.LEFT,
        )
        self._manual_status_lbl.pack(
            side=tk.LEFT, fill=tk.X, expand=True,
        )

        self._like_btn = tk.Button(
            bottom, text="立即执行",
            command=self._on_manual_like,
            bg=BTN_PRIMARY, fg="#ffffff",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=22, pady=6, cursor="hand2",
        )
        self._like_btn.pack(side=tk.RIGHT)

        self._safe_after(120, self._on_manual_room_changed)

    def _build_auto_like_section(self):
        wrap = self._create_card(self._scroll_frame)
        self._create_section_header(
            wrap, "自动任务",
            "多选房间，检测到开播后自动执行点赞",
        )

        toolbar = tk.Frame(wrap, bg=BG_CARD)
        toolbar.pack(fill=tk.X, padx=16, pady=(0, 6))

        self._auto_list_hint = tk.Label(
            toolbar, text="房间列表（可多选）",
            fg=FG_SUB, bg=BG_CARD, font=FONT_SMALL, anchor=tk.W,
        )
        self._auto_list_hint.pack(side=tk.LEFT)

        self._mk_btn(
            toolbar, "全选", self._on_select_all_rooms,
            BTN_NEUTRAL, BTN_NEUTRAL_HOVER, padx=9,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        self._mk_btn(
            toolbar, "清空选择", self._on_clear_room_selection,
            BTN_NEUTRAL, BTN_NEUTRAL_HOVER, padx=9,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        self._mk_btn(
            toolbar, "重新加载", self._on_reload_rooms,
            BTN_INFO, BTN_INFO_HOVER, padx=9,
        ).pack(side=tk.RIGHT, padx=(6, 0))

        list_frame = tk.Frame(wrap, bg=BG_CARD)
        list_frame.pack(fill=tk.X, padx=16, pady=(0, 8))

        self._auto_room_listbox = tk.Listbox(
            list_frame, height=6,
            bg=BG_INPUT, fg=FG_MAIN,
            selectbackground=ACCENT,
            selectforeground="#ffffff",
            activestyle="none",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            highlightthickness=1,
            highlightbackground=BG_BORDER,
            highlightcolor=ACCENT,
            selectmode=tk.MULTIPLE,
            exportselection=False,
        )
        self._auto_room_listbox.pack(
            side=tk.LEFT, fill=tk.X, expand=True,
        )

        scrollbar = tk.Scrollbar(
            list_frame, orient=tk.VERTICAL,
            command=self._auto_room_listbox.yview,
        )
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._auto_room_listbox.config(
            yscrollcommand=scrollbar.set,
        )

        self._auto_room_listbox.bind(
            "<Double-Button-1>", self._on_auto_list_double_click,
        )

        form = tk.Frame(wrap, bg=BG_CARD)
        form.pack(fill=tk.X, padx=16, pady=(0, 8))
        form.grid_columnconfigure(1, weight=1)
        form.grid_columnconfigure(3, weight=1)

        self._create_label(form, "数量").grid(
            row=0, column=0, sticky="w",
            padx=(0, 8), pady=5,
        )
        self._auto_count_spin = self._make_spinbox(
            form, from_=1, to=1000,
            initial=DEFAULT_LIKE_COUNT, width=8,
        )
        self._auto_count_spin.grid(
            row=0, column=1, sticky="w", pady=5,
        )

        self._create_label(form, "监控间隔（秒）").grid(
            row=0, column=2, sticky="w",
            padx=(14, 8), pady=5,
        )
        self._interval_spin = self._make_spinbox(
            form, from_=10, to=3600, initial=60, width=8,
        )
        self._interval_spin.grid(
            row=0, column=3, sticky="w", pady=5,
        )

        self._create_label(form, "冷却（秒）").grid(
            row=1, column=0, sticky="w",
            padx=(0, 8), pady=5,
        )
        self._cooldown_spin = self._make_spinbox(
            form, from_=60, to=86400, initial=300, width=8,
        )
        self._cooldown_spin.grid(
            row=1, column=1, sticky="w", pady=5,
        )

        bottom = tk.Frame(wrap, bg=BG_CARD)
        bottom.pack(fill=tk.X, padx=16, pady=(6, 8))

        self._auto_status_lbl = tk.Label(
            bottom, text="未启用",
            fg=FG_SUB, bg=BG_CARD,
            font=FONT_BODY, anchor=tk.W,
        )
        self._auto_status_lbl.pack(side=tk.LEFT)

        self._auto_toggle_btn = tk.Button(
            bottom, text="开始监控开播",
            command=self._on_auto_toggle,
            bg=BTN_PRIMARY, fg="#ffffff",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=20, pady=6, cursor="hand2",
        )
        self._auto_toggle_btn.pack(side=tk.RIGHT)

        self._auto_log_lbl = tk.Label(
            wrap,
            text=(
                "读取 rooms/rooms.json 后，"
                "可在上方多选需要监控的主播。"
                "关闭窗口后监控仍会继续运行。"
            ),
            fg=FG_DIM, bg=BG_CARD, font=FONT_SMALL,
            anchor=tk.W, wraplength=780, justify=tk.LEFT,
        )
        self._auto_log_lbl.pack(
            fill=tk.X, padx=16, pady=(0, 12),
        )

        self._refresh_auto_room_list()

    def _on_reload_rooms(self):
        if not self._ui_alive():
            return

        global _GLOBAL_ROOMS_LOADED, _GLOBAL_ROOMS_MTIME, _GLOBAL_ROOMS_PATH
        with _GLOBAL_LOCK:
            _GLOBAL_ROOMS_LOADED = False
            _GLOBAL_ROOMS_MTIME = 0.0
            _GLOBAL_ROOMS_PATH = ""

        # 强制重读 rooms.json 和 like_config.json
        _load_rooms_json_to_global(force=True)
        reload_like_config()
        self._like_config = _load_like_config(force=True)

        # 重置选中状态，让 _refresh_auto_room_list 从最新配置恢复
        self._auto_list_initialized = False
        self._refresh_auto_room_list()
        self._restore_global_state_to_ui()

        try:
            self._rooms_path_lbl.config(
                text=f"房间配置：{get_rooms_json_path()}"
            )
            self._config_path_lbl.config(
                text=f"配置文件：{get_like_config_path()}"
            )
        except Exception:
            pass

        rooms = _get_global_rooms_snapshot()
        if rooms:
            # 不再显示具体数量
            self._auto_log_lbl.config(
                text="已重新加载房间列表",
                fg=ACCENT,
            )
        else:
            self._auto_log_lbl.config(
                text=(
                    "未找到任何房间。\n"
                    f"请编辑：{get_rooms_json_path()}\n"
                    '内容形如 {"rooms": [1768500100]}'
                ),
                fg=BTN_DANGER,
            )

    def _build_bottom_bar(self):
        bottom = tk.Frame(self.win, bg=BG_MAIN)
        bottom.pack(
            side=tk.BOTTOM, fill=tk.X,
            padx=20, pady=(5, 16),
        )

        tk.Button(
            bottom, text="关闭窗口", command=self._close,
            bg=BTN_NEUTRAL, fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=20, pady=6, cursor="hand2",
        ).pack(side=tk.RIGHT)

    def _create_card(self, parent, pady=(0, 10)):
        frame = tk.Frame(
            parent, bg=BG_CARD,
            highlightthickness=1,
            highlightbackground=BG_BORDER,
        )
        frame.pack(fill=tk.X, padx=20, pady=pady)
        frame.bind("<MouseWheel>", self._on_scroll_wheel)
        return frame

    def _create_section_header(self, parent, title, subtitle=None):
        header = tk.Frame(parent, bg=BG_CARD)
        header.pack(fill=tk.X, padx=16, pady=(12, 8))
        tk.Label(
            header, text=title, fg=FG_MAIN, bg=BG_CARD,
            font=FONT_HEAD,
        ).pack(side=tk.LEFT)
        if subtitle:
            tk.Label(
                header, text=subtitle, fg=FG_DIM, bg=BG_CARD,
                font=FONT_TINY,
            ).pack(side=tk.LEFT, padx=(10, 0))
        return header

    def _create_label(self, parent, text, width=None):
        label = tk.Label(
            parent, text=text, fg=FG_SUB, bg=BG_CARD,
            font=FONT_SMALL, anchor=tk.W,
        )
        if width:
            label.configure(width=width)
        return label

    def _mk_btn(self, parent, text, command, bg, hover, padx=11):
        return tk.Button(
            parent, text=text, command=command,
            bg=bg, fg="#ffffff",
            activebackground=hover, activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=padx, pady=5, cursor="hand2", takefocus=True,
        )

    def _make_input(self, parent, width=None):
        return tk.Entry(
            parent, width=width, bg=BG_INPUT, fg=FG_MAIN,
            insertbackground=ACCENT,
            selectbackground=ACCENT, selectforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            highlightthickness=1,
            highlightbackground=BG_BORDER,
            highlightcolor=ACCENT,
        )

    def _make_spinbox(self, parent, from_=1, to=1000,
                      initial=DEFAULT_LIKE_COUNT, width=10):
        spin = tk.Spinbox(
            parent, from_=from_, to=to, width=width,
            bg=BG_INPUT, fg=FG_MAIN, insertbackground=ACCENT,
            buttonbackground=BG_CARD, relief=tk.FLAT, bd=0,
            font=FONT_SMALL,
            highlightthickness=1,
            highlightbackground=BG_BORDER,
            highlightcolor=ACCENT,
        )
        spin.delete(0, tk.END)
        spin.insert(0, str(initial))
        self._bind_spinbox_wheel(spin)
        return spin

    def _make_room_combo(self, parent):
        rooms = _get_global_rooms_snapshot()
        values = [self._format_room_label(room) for room in rooms]
        combo = ttk.Combobox(
            parent, values=values, width=22,
            font=FONT_SMALL, state="normal",
            style="LikePanel.TCombobox",
        )
        self._bind_combo_wheel(combo)
        return combo

    def _make_uid_combo(self, parent):
        combo = ttk.Combobox(
            parent, values=[], width=16,
            font=FONT_SMALL, state="normal",
            style="LikePanel.TCombobox",
        )
        self._bind_combo_wheel(combo)
        return combo

    # ============================================================
    # 关闭
    # ============================================================

    def _close(self):
        if self._closing:
            return

        # 关闭前保存当前参数与选中房间（显式标记 selected_rooms_set=True）
        try:
            params = self._read_auto_params()
            selected = self._get_selected_rids()
            _save_like_config(
                count=params["count"],
                interval=params["interval"],
                cooldown=params["cooldown"],
                selected_rooms=list(selected),
            )
            self._like_config = _load_like_config()
        except Exception as e:
            log_err(f"关闭前保存配置失败: {e}")

        self._closing = True
        self.destroyed = True

        if self._ui_pump_id is not None:
            try:
                self.win.after_cancel(self._ui_pump_id)
            except Exception:
                pass
            self._ui_pump_id = None

        if self._global_refresh_after_id is not None:
            try:
                self.win.after_cancel(self._global_refresh_after_id)
            except Exception:
                pass
            self._global_refresh_after_id = None

        self._discard_ui_queue()

        with self._uid_lock:
            self._pending_uid.clear()

        with _GLOBAL_UI_SUB_LOCK:
            _GLOBAL_UI_SUBSCRIBERS.discard(self._global_subscriber)

        try:
            from like_report import auto_like_manager
            auto_like_manager.set_status_callback(None)
        except Exception:
            pass

        try:
            self.win.destroy()
        except Exception:
            pass