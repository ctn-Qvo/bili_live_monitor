"""live 包：完整对外兼容原 live.py 的所有 import。"""

from .templates import (
    MAX_LEN,
    _ShufflePool,
    _GIFT_THANKS, _GIFT_THANKS_SHORT,
    _GUARD_REMINDERS, _MEDAL_REQUESTS,
    _GUARD_WELCOME_THANKS, _ENTER_WELCOME_THANKS,
    _GIFT_POOL, _GIFT_POOL_SHORT, _GUARD_POOL, _MEDAL_POOL,
    _GUARD_WELCOME_POOL, _ENTER_WELCOME_POOL,
    _pick_template, fit_text, pick_gift_thanks,
)

from .rate_limit import (
    _SEND_GLOBAL_LOCK, _SEND_GLOBAL_NEXT_TS,
    _SEND_DELAY_MS_RANGE, _SEND_DELAY_PRIORITY_MS_RANGE,
    _GUARD_GLOBAL_LOCK, _GUARD_GLOBAL_LAST_TS, _GUARD_GLOBAL_LAST_ROOM,
    _MEDAL_GLOBAL_LOCK, _MEDAL_GLOBAL_LAST_TS,
    _ENTER_GLOBAL_LOCK, _ENTER_GLOBAL_LAST_TS,
    _acquire_send_slot, schedule_send_slot,
    try_acquire_guard_slot, release_guard_slot,
    get_medal_global_ts, set_medal_global_ts,
    try_acquire_enter_slot, release_enter_slot,
)

from .utils import (
    REALTIME_API, ROOM_INFO_API, ANCHOR_INFO_API, DANMU_INFO_API,
    HISTORY_DANMU_API, SEND_MSG_API, EMOTICON_API, ROOM_ENTRY_API,
    GUARD_RANK_API, ROOM_EXT_INFO_API,
    RANK_CACHE_TTL, RANK_PAGE_SIZE,
    _ACTIVE_REFRESH_RANK_INTERVAL, _ACTIVE_REFRESH_PK_INTERVAL,
    _ACTIVE_REFRESH_WATCHED_INTERVAL,
    _PRESENCE_INTERVAL, _PRESENCE_FAIL_THRESHOLD,
    _EMOTICON_CACHE_TTL, _AI_CONTEXT_DANMU_N,
    _AUTO_EXCLUDE_UNAMES, _AUTO_BOT_PATTERNS,
    _now, _fmt_count, _is_bot, _cookie_to_dict, _safe_int,
    _build_auth_packet, _build_heartbeat_packet,
    _iter_packets, _has_medal_in_data, _item_has_medal,
)

from .pk_status import PKStatus
from .live_room import LiveRoom
from .bili_live import BiliLive
from .manager import LiveManager, manager


__all__ = [
    "PKStatus", "LiveRoom", "BiliLive", "LiveManager", "manager",
    "MAX_LEN", "_ShufflePool",
    "REALTIME_API", "ROOM_INFO_API", "ANCHOR_INFO_API", "DANMU_INFO_API",
    "HISTORY_DANMU_API", "SEND_MSG_API", "EMOTICON_API", "ROOM_ENTRY_API",
    "GUARD_RANK_API", "ROOM_EXT_INFO_API",
    "RANK_CACHE_TTL", "RANK_PAGE_SIZE",
    "_ACTIVE_REFRESH_RANK_INTERVAL", "_ACTIVE_REFRESH_PK_INTERVAL",
    "_ACTIVE_REFRESH_WATCHED_INTERVAL",
    "_PRESENCE_INTERVAL", "_PRESENCE_FAIL_THRESHOLD",
    "_EMOTICON_CACHE_TTL", "_AI_CONTEXT_DANMU_N",
    "_AUTO_EXCLUDE_UNAMES", "_AUTO_BOT_PATTERNS",
    "_now", "_fmt_count", "_is_bot", "_cookie_to_dict", "_safe_int",
    "_build_auth_packet", "_build_heartbeat_packet",
    "_iter_packets", "_has_medal_in_data", "_item_has_medal",
    "_SEND_GLOBAL_LOCK", "_SEND_GLOBAL_NEXT_TS",
    "_SEND_DELAY_MS_RANGE", "_SEND_DELAY_PRIORITY_MS_RANGE",
    "_GUARD_GLOBAL_LOCK", "_GUARD_GLOBAL_LAST_TS", "_GUARD_GLOBAL_LAST_ROOM",
    "_MEDAL_GLOBAL_LOCK", "_MEDAL_GLOBAL_LAST_TS",
    "_ENTER_GLOBAL_LOCK", "_ENTER_GLOBAL_LAST_TS",
    "_acquire_send_slot", "schedule_send_slot",
    "try_acquire_guard_slot", "release_guard_slot",
    "get_medal_global_ts", "set_medal_global_ts",
    "try_acquire_enter_slot", "release_enter_slot",
    "_GIFT_THANKS", "_GIFT_THANKS_SHORT",
    "_GUARD_REMINDERS", "_MEDAL_REQUESTS",
    "_GUARD_WELCOME_THANKS", "_ENTER_WELCOME_THANKS",
    "_GIFT_POOL", "_GIFT_POOL_SHORT", "_GUARD_POOL", "_MEDAL_POOL",
    "_GUARD_WELCOME_POOL", "_ENTER_WELCOME_POOL",
    "_pick_template", "fit_text", "pick_gift_thanks",
]


def __getattr__(name):
    import importlib
    for sub in ("utils", "rate_limit", "templates", "pk_status",
                "live_room", "bili_live", "manager"):
        try:
            mod = importlib.import_module(f".{sub}", __name__)
        except Exception:
            continue
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(
        f"module {__name__!r} has no attribute {name!r}")
