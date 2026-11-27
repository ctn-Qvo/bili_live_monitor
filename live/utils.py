"""通用工具函数与常量（原 live.py 头部）。"""
import json
import time

from pb import build_packet, parse_packets, _safe_int
from message import parse_one


# ---- API 常量 ----
REALTIME_API = "https://api.live.bilibili.com"
ROOM_INFO_API = f"{REALTIME_API}/room/v1/Room/get_info"
ANCHOR_INFO_API = f"{REALTIME_API}/live_user/v1/UserInfo/get_anchor_in_room"
DANMU_INFO_API = f"{REALTIME_API}/xlive/web-room/v1/index/getDanmuInfo"
HISTORY_DANMU_API = f"{REALTIME_API}/xlive/web-room/v1/dM/gethistory"
SEND_MSG_API = f"{REALTIME_API}/msg/send"
EMOTICON_API = f"{REALTIME_API}/xlive/web-ucenter/v2/emoticon/GetEmoticons"
ROOM_ENTRY_API = f"{REALTIME_API}/xlive/web-room/v1/index/roomEntryAction"
GUARD_RANK_API = f"{REALTIME_API}/xlive/app-room/v2/guardTab/topListNew"
ROOM_EXT_INFO_API = f"{REALTIME_API}/xlive/web-room/v1/index/getInfoByRoom"

# ---- 周期 / 常量 ----
RANK_CACHE_TTL = 180
RANK_PAGE_SIZE = 100

_ACTIVE_REFRESH_RANK_INTERVAL = 30
_ACTIVE_REFRESH_PK_INTERVAL = 10
_ACTIVE_REFRESH_WATCHED_INTERVAL = 60

_PRESENCE_INTERVAL = 30
_PRESENCE_FAIL_THRESHOLD = 5

_EMOTICON_CACHE_TTL = 300

# AI 上下文：最近弹幕条数
_AI_CONTEXT_DANMU_N = 10

_AUTO_EXCLUDE_UNAMES = {
    "哔哩哔哩直播", "直播小助手", "哔哩哔哩弹幕网",
    "bilibili直播", "小助手", "直播姬",
}
_AUTO_BOT_PATTERNS = ("bot", "机器人", "script", "自动发", "助手")


def _now():
    return time.time()


def _fmt_count(n):
    n = _safe_int(n)
    if n >= 100000000:
        s = f"{n / 100000000:.1f}亿"
        return s.replace(".0亿", "亿")
    if n >= 10000:
        s = f"{n / 10000:.1f}万"
        return s.replace(".0万", "万")
    return str(n)


def _is_bot(uname):
    if not uname or not isinstance(uname, str):
        return False
    if uname in _AUTO_EXCLUDE_UNAMES:
        return True
    low = uname.lower()
    for p in _AUTO_BOT_PATTERNS:
        if p in low:
            return True
    return False


def _cookie_to_dict(cookie):
    out = {}
    if not cookie:
        return out
    for seg in str(cookie).split(";"):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _build_auth_packet(room_id, uid, buvid, token):
    body = json.dumps({
        "uid": _safe_int(uid),
        "roomid": _safe_int(room_id),
        "protover": 3,
        "platform": "web",
        "type": 2,
        "key": token or "",
        "buvid": buvid or "",
    }, ensure_ascii=False).encode("utf-8")
    return build_packet(body, 7, 1)


def _build_heartbeat_packet():
    return build_packet(b"[object Object]", 2, 1)


def _iter_packets(raw):
    try:
        pkts = parse_packets(raw)
    except Exception:
        return
    for pkt in pkts or []:
        if isinstance(pkt, dict):
            cmd = pkt.get("cmd") or pkt.get("type")
            data = pkt.get("data") if isinstance(pkt.get("data"), dict) else pkt
            if cmd:
                yield cmd, data
            continue
        try:
            ver, op, body = pkt
        except Exception:
            continue
        if op == 3:
            continue
        if op != 5:
            continue
        try:
            cmd, data = parse_one(body)
        except Exception:
            continue
        if cmd:
            yield cmd, data


def _has_medal_in_data(d):
    if not isinstance(d, dict):
        return False
    for key in ("medal", "fans_medal", "medal_info"):
        m = d.get(key)
        if isinstance(m, dict):
            if m.get("name") or m.get("medal_name") or \
                    (isinstance(m.get("level"), int) and m["level"] > 0):
                return True
        elif isinstance(m, list) and len(m) >= 2 and \
                isinstance(m[1], str) and m[1]:
            return True
    ui = d.get("uinfo")
    if isinstance(ui, dict):
        m = ui.get("medal")
        if isinstance(m, dict):
            if m.get("name") or m.get("medal_name") or \
                    (isinstance(m.get("level"), int) and m["level"] > 0):
                return True
    return False


def _item_has_medal(item):
    if not isinstance(item, dict):
        return False
    for key in ("medal", "fans_medal", "medal_info"):
        m = item.get(key)
        if isinstance(m, dict):
            if m.get("name") or m.get("medal_name") or \
                    (isinstance(m.get("level"), int) and m["level"] > 0):
                return True
        elif isinstance(m, list) and len(m) >= 2 and \
                isinstance(m[1], str) and m[1]:
            return True
    ui = item.get("uinfo")
    if isinstance(ui, dict):
        m = ui.get("medal")
        if isinstance(m, dict):
            if m.get("name") or m.get("medal_name") or \
                    (isinstance(m.get("level"), int) and m["level"] > 0):
                return True
    if _safe_int(item.get("medal_level", 0)) > 0:
        return True
    return False