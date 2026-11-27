# -*- coding: utf-8 -*-
"""B站自动抢红包 + 自动抢天选"""
import asyncio
import hashlib
import json
import os as _os
import threading
import time
import urllib.parse
import uuid
from collections import deque
from pathlib import Path

import aiohttp

import account
from logger import log, log_err

try:
    from pb import build_packet, parse_packets, split_json_objects
except Exception:
    build_packet = None
    parse_packets = None
    split_json_objects = None


# ============================================================
#  API 地址
# ============================================================
_API_HOST = "https://api.live.bilibili.com"

_URL_RP_ACTIVE_LIST = (f"{_API_HOST}/xlive/lottery-interface"
                       "/v1/popularityRedPocket/RedPocketActiveList")
_URL_RP_DRAW = (f"{_API_HOST}/xlive/lottery-interface"
                "/v1/popularityRedPocket/RedPocketDraw")
_URL_RP_FOLLOW = (f"{_API_HOST}/xlive/lottery-interface"
                  "/v1/popularityRedPocket/FollowRelation")
_URL_RP_WINNERS = (f"{_API_HOST}/xlive/lottery-interface"
                   "/v1/popularityRedPocket/RedPocketGetWinners")
_URL_DANMU_INFO = (f"{_API_HOST}/xlive/web-room/v1/index/getDanmuInfo")
_URL_DM_SEND = f"{_API_HOST}/msg/send"
_URL_ANCHOR_CHECK = (f"{_API_HOST}/xlive/lottery-interface"
                     "/v1/Anchor/Check")
_URL_ANCHOR_JOIN = (f"{_API_HOST}/xlive/lottery-interface"
                    "/v1/Anchor/Join")
_URL_INFO_BY_ROOM = (f"{_API_HOST}/xlive/web-room/v1/index/getInfoByRoom")
_URL_ANCHOR_IN_ROOM = (f"{_API_HOST}/live_user/v1/UserInfo/"
                       "get_anchor_in_room")
_URL_ROOM_ENTRY = (f"{_API_HOST}/xlive/web-room/v1/index/roomEntryAction")
_URL_LIKE_REPORT = (f"{_API_HOST}/xlive/app-ucenter/v1/like_info_v3"
                    "/like/likeReportV3")
_URL_WATCH_HEARTBEAT = ("https://api.bilibili.com/x/click-interface"
                        "/web/heartbeat")
_URL_ROOM_GIFT_LIST = (f"{_API_HOST}/xlive/app-room/v1/giftPanel"
                       "/roomGiftList")
_URL_BAG_LIST = f"{_API_HOST}/xlive/web-room/v1/gift/bag_list"
_URL_SEND_BAG_GIFT = (
    f"{_API_HOST}/xlive/revenue/v2/gift/sendBagMultiUser")

_APPKEY = "1d8b6e7d45233436"
_APPSECRET = "560c52ccd288fed045859ed18bffd973"

_WINNER_CMDS = (
    "POPULARITY_RED_POCKET_WINNER_LIST",
    "POPULARITY_RED_POCKET_V2_WINNER_LIST",
)
_ANCHOR_LOT_START_CMD = "ANCHOR_LOT_START"
_ANCHOR_LOT_AWARD_CMD = "ANCHOR_LOT_AWARD"
_POPULARITY_REFERER = ("https://live.bilibili.com/p/html/"
                       "live-app-red-envelope/popularity.html")

_WINNERS_FILE = Path("rooms") / "red_packet_winners.txt"
_PENDING_GIFTS_FILE = Path("rooms") / "red_packet_pending_gifts.json"
_RP_CONFIG_FILE = Path("rooms") / "red_packet_config.json"


# ============================================================
#  配置持久化
# ============================================================
_RP_CONFIG_LOCK = threading.RLock()
_RP_CONFIG_CACHE = None


def load_rp_config():
    """读取红包开关配置（带缓存）。
    兼容两套键名：enabled 和 pref_enabled。
    冲突时以 pref_enabled 为准，并强制同步 enabled。
    """
    global _RP_CONFIG_CACHE
    with _RP_CONFIG_LOCK:
        if _RP_CONFIG_CACHE is not None:
            return dict(_RP_CONFIG_CACHE)
        try:
            if _RP_CONFIG_FILE.exists():
                data = json.loads(
                    _RP_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    # 以 pref_enabled 为准（主键）
                    if "pref_enabled" in data:
                        pref = bool(data["pref_enabled"])
                    elif "enabled" in data:
                        pref = bool(data["enabled"])
                    else:
                        pref = False
                    # 强制同步两个键
                    data["pref_enabled"] = pref
                    data["enabled"] = pref
                    _RP_CONFIG_CACHE = data
                    return dict(data)
        except Exception as e:
            log_err(f"读取红包配置失败: {e}")
        _RP_CONFIG_CACHE = {}
        return {}


def save_rp_config(cfg):
    """原子保存红包配置（.tmp -> os.replace）。
    写入时同时输出 enabled 和 pref_enabled，两边永远一致。
    """
    global _RP_CONFIG_CACHE
    with _RP_CONFIG_LOCK:
        try:
            _RP_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            out = dict(cfg)
            if "pref_enabled" in out:
                out["enabled"] = bool(out["pref_enabled"])
            elif "enabled" in out:
                out["pref_enabled"] = bool(out["enabled"])
            out.setdefault("anchor_enabled", False)
            tmp = _RP_CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(out, ensure_ascii=False, indent=2),
                encoding="utf-8")
            _os.replace(tmp, _RP_CONFIG_FILE)
            _RP_CONFIG_CACHE = dict(out)
            return True
        except Exception as e:
            log_err(f"保存红包配置失败: {e}")
            return False


def invalidate_rp_config_cache():
    global _RP_CONFIG_CACHE
    with _RP_CONFIG_LOCK:
        _RP_CONFIG_CACHE = None


# ============================================================
#  工具函数
# ============================================================
def _appkey_sign(params, secret=_APPSECRET):
    sorted_items = sorted(params.items())
    query = urllib.parse.urlencode(sorted_items)
    return hashlib.md5((query + secret).encode()).hexdigest()


def _now_shanghai_str():
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.gmtime(time.time() + 8 * 3600))


def _ts_to_shanghai(ts):
    try:
        ts = int(ts)
        if ts <= 0:
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S",
                             time.gmtime(ts + 8 * 3600))
    except Exception:
        return ""


def _robust_json_loads(text, tag="", room_id=0):
    if text is None:
        return None
    if isinstance(text, (bytes, bytearray)):
        try:
            text = text.decode("utf-8", errors="ignore")
        except Exception:
            return None
    if not isinstance(text, str):
        return None
    s = text.lstrip("\ufeff").strip()
    if not s:
        log_err(f"[{tag}] 空响应 room={room_id}")
        return None
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    for i, ch in enumerate(s):
        if ch in "{[":
            try:
                decoder = json.JSONDecoder()
                obj, _end = decoder.raw_decode(s[i:])
                return obj
            except Exception:
                continue
    try:
        preview = s[:300].replace("\n", "\\n")
        log_err(f"[{tag}] 响应非 JSON room={room_id} "
                f"前300字符: {preview}")
    except Exception:
        pass
    return None


async def _wbi_sign_async(session, params):
    try:
        from wbi import wbi_signer
        await wbi_signer.ensure_keys(session)
        signed = wbi_signer.sign(dict(params))
        if signed and "w_rid" in signed:
            return signed
    except Exception:
        pass
    return dict(params)


def _get_buvid():
    b = (getattr(account, "BUVID3", "")
         or getattr(account, "BUVID", "") or "")
    if b:
        return b
    try:
        ck = account.get_cookie_dict()
        return (ck.get("buvid3") or ck.get("Buvid")
                or ck.get("buvid4") or "")
    except Exception:
        return ""


def _get_my_uid():
    try:
        return int(getattr(account, "UID", 0) or 0)
    except Exception:
        return 0


def _get_my_uname():
    try:
        uname = getattr(account, "UNAME", "") or ""
        if uname:
            return uname
        info = getattr(account, "account_info", None) or {}
        uname = info.get("uname", "") or ""
        if uname:
            return uname
        try:
            data = account.load_accounts()
            cur = data.get("current")
            if cur:
                acc = (data.get("accounts") or {}).get(cur) or {}
                return acc.get("uname", "") or ""
        except Exception:
            pass
    except Exception:
        pass
    return ""


def _get_bili_ticket():
    try:
        ck = account.get_cookie_dict()
        return ck.get("bili_ticket") or ""
    except Exception:
        return ""


def _build_app_headers(session_id, referer=None, extra=None):
    buvid = _get_buvid()
    my_uid = _get_my_uid()
    ua = (
        "Mozilla/5.0 (Linux; Android 14; LE2100 "
        "Build/UKQ1.230924.001; wv) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Version/4.0 Chrome/153.0.8010.36 "
        "Mobile Safari/537.36 "
        "os/android model/LE2100 build/9130500 osVer/14 "
        "sdkInt/34 network/2 BiliApp/9130500 "
        "mobi_app/android channel/oppo "
        f"Buvid/{buvid} sessionID/{session_id} "
        "innerVer/9130510 c_locale/zh-Hans_CN "
        "s_locale/zh_CN disable_rcmd/0 "
        "9.13.0 os/android model/LE2100 "
        "mobi_app/android build/9130500 channel/oppo "
        "innerVer/9130510 osVer/14 network/2")
    headers = {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "app-key": "android64",
        "bili-http-engine": "ignet",
        "env": "prod",
        "native_api_from": "h5",
        "session_id": session_id,
        "x-bili-aurora-eid": "UFEHTlMHAVkPVQ==",
        "x-bili-redirect": "1",
        "x-bili-metadata-ip-region": "CN",
        "x-bili-metadata-legal-region": "CN",
        "Origin": "https://live.bilibili.com",
        "X-Requested-With": "mark.via",
    }
    if buvid:
        headers["buvid"] = buvid
    if my_uid:
        headers["x-bili-mid"] = str(my_uid)
    ticket = _get_bili_ticket()
    if ticket:
        headers["x-bili-ticket"] = ticket
    if referer:
        headers["Referer"] = referer
    if extra:
        headers.update(extra)
    return headers


def _build_web_headers(room_id=None, extra=None):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/148.0.0.0 Safari/537.36"),
        "sec-ch-ua-platform": "\"Windows\"",
        "sec-ch-ua": "\"Not_A Brand\";v=\"8\", \"Chromium\";v=\"153\"",
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "accept-language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "origin": "https://live.bilibili.com",
        "x-requested-with": "mark.via",
        "sec-fetch-site": "same-site",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }
    if room_id:
        headers["referer"] = (
            f"https://live.bilibili.com/{room_id}"
            f"?broadcast_type=0&is_room_feed=1")
    ck = ""
    try:
        ck = getattr(account, "cookie_str", "") or ""
    except Exception:
        pass
    if ck:
        headers["cookie"] = ck
    if extra:
        headers.update(extra)
    return headers


# ============================================================
#  RedPacketManager
# ============================================================
class RedPacketManager:
    def __init__(self):
        _cfg = load_rp_config()
        self.anchor_enabled = bool(_cfg.get("anchor_enabled", False))
        self.enabled = False
        self._auto_announce = bool(_cfg.get("auto_announce", True))
        self._auto_send_gift = bool(_cfg.get("auto_send_gift", True))
        self._pref_enabled = bool(
            _cfg.get("pref_enabled",
                     _cfg.get("enabled", False)))

        self._stop_event = threading.Event()
        self._rooms = {}
        self._lock = threading.Lock()
        self.running_rooms = {}

        self._seen_rp_lots = set()
        self._seen_anchor_lots = set()
        self._winner_rp_lots = set()
        self._winner_anchor_lots = set()
        self._rp_order = deque()
        self._anchor_order = deque()
        self._rp_winner_order = deque()
        self._anchor_winner_order = deque()
        self._seen_lock = threading.Lock()

        self._followed_anchors = {}
        self._follow_lock = threading.Lock()
        self._sent_danmu = {}

        self._medal_state_cache = {}
        self._medal_state_lock = threading.Lock()

        self._winner_watch_tasks = set()
        self._pending_winner_lots = {}
        self._presence_tasks = {}
        self._anchor_watch_tasks = {}

        self._last_entry_at = {}
        self._last_watch_heartbeat = {}

        self._app_session_id = uuid.uuid4().hex[:8]
        self._anchor_uid_cache = {}

        self._pending_gifts = []
        self._pending_gifts_lock = threading.Lock()
        self._pending_gifts_loaded = False

        self.stats = {
            "joined": 0, "won": 0, "gifts": [],
            "anchor_joined": 0, "anchor_won": 0,
            "rp_events": [],
        }

        self._log_buffer = deque(maxlen=500)
        self._log_buffer_lock = threading.Lock()

        self.on_status_update = None
        self.on_log = None
        self.on_stats_update = None
        self.on_anchor_status_update = None
        self.on_ui_event = None

        self._worker_thread = None
        self._loop = None
        self._scan_now_event = None

    def get_log_buffer(self):
        with self._log_buffer_lock:
            return list(self._log_buffer)

    def clear_log_buffer(self):
        with self._log_buffer_lock:
            self._log_buffer.clear()

    def _mark_set(self, target, key, order_deque=None):
        try:
            with self._seen_lock:
                if key in target:
                    return False
                target.add(key)
                if order_deque is not None:
                    order_deque.append(key)
                    while len(target) > 5000 and order_deque:
                        old = order_deque.popleft()
                        target.discard(old)
                return True
        except Exception:
            return False

    def try_mark_rp_lot(self, lot_id):
        try:
            key = int(lot_id)
            if key <= 0:
                return False
            return self._mark_set(
                self._winner_rp_lots, key, self._rp_winner_order)
        except Exception:
            return False

    def try_mark_anchor_lot(self, lot_id):
        try:
            key = int(lot_id)
            if key <= 0:
                return False
            return self._mark_set(
                self._winner_anchor_lots, key,
                self._anchor_winner_order)
        except Exception:
            return False

    def get_dedup_stats(self):
        return {
            "seen_rp": len(self._seen_rp_lots),
            "seen_anchor": len(self._seen_anchor_lots),
            "winner_rp": len(self._winner_rp_lots),
            "winner_anchor": len(self._winner_anchor_lots),
            "winner_watch_tasks": len(self._winner_watch_tasks),
            "pending_gifts": len(self._pending_gifts),
        }

    def register_room(self, room_id, uid=0):
        try:
            room_id = int(room_id)
            uid = int(uid)
            if room_id <= 0:
                return
            changed = False
            with self._lock:
                old = self._rooms.get(room_id)
                if old is None or old != uid:
                    self._rooms[room_id] = uid
                    changed = True
            if changed and self.enabled:
                self._request_scan_now()
        except Exception:
            pass

    def unregister_room(self, room_id):
        try:
            with self._lock:
                self._rooms.pop(int(room_id), None)
        except Exception:
            pass

    def get_registered_rooms(self):
        with self._lock:
            return dict(self._rooms)

    # ============================================================
    #  启停
    # ============================================================
    def start(self, silent=False):
        if self.enabled:
            return True
        if not account.has_login():
            if not silent:
                log_err("未登录，无法开启自动抢红包/天选")
            return False
        old = self._worker_thread
        if old and old.is_alive():
            try:
                self._stop_event.set()
                old.join(timeout=3.0)
            except Exception:
                pass
        self.enabled = True
        self._pref_enabled = True
        self._persist()
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._run_loop, daemon=True, name="red-packet")
        self._worker_thread.start()
        self._fire_log("OK", "自动抢红包 + 自动抢天选已启动")
        self._fire_status()
        return True

    def stop(self, silent=False):
        self._pref_enabled = False
        if not self.enabled:
            self._persist()
            return
        self.enabled = False
        self._persist()
        self._stop_event.set()
        for t in list(self._winner_watch_tasks):
            if not t.done():
                t.cancel()
        for t in list(self._anchor_watch_tasks.values()):
            if not t.done():
                t.cancel()
        self._anchor_watch_tasks.clear()
        for t in list(self._presence_tasks.values()):
            if not t.done():
                t.cancel()
        self._presence_tasks.clear()
        self._request_scan_now()
        t = self._worker_thread
        if t and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=3.0)
            except Exception:
                pass
        self._fire_log("INFO", "自动抢红包 + 自动抢天选已停止")
        self._fire_status()

    def is_enabled(self):
        return self.enabled

    def is_pref_enabled(self):
        """配置意图：是否应该运行（区别于实际是否在运行）"""
        return bool(self._pref_enabled)

    def auto_start_if_preferred(self):
        """根据配置偏好自动启动。
        配置为开启时：已登录则启动；未登录保持 _pref_enabled=True，
        但返回 False（等待登录后由 main.py 再次调用）。
        """
        cfg = load_rp_config()
        pref = bool(cfg.get("pref_enabled", False))
        if not pref:
            self._pref_enabled = False
            return False
        self._pref_enabled = True
        if not account.has_login():
            return False
        if self.enabled:
            return True
        return self.start(silent=True)

    # ============================================================
    #  开关
    # ============================================================
    def is_anchor_enabled(self):
        return bool(self.anchor_enabled)

    def set_anchor_enabled(self, v):
        self.anchor_enabled = bool(v)
        self._persist()
        self._fire_log(
            "INFO",
            f"自动抢天选 {'已开启' if self.anchor_enabled else '已关闭'}")
        if self.on_anchor_status_update:
            try:
                self.on_anchor_status_update()
            except Exception:
                pass

    def is_auto_announce(self):
        return bool(self._auto_announce)

    def set_auto_announce(self, v):
        self._auto_announce = bool(v)
        self._persist()
        self._fire_log(
            "INFO",
            f"中奖自动播报 {'已开启' if self._auto_announce else '已关闭'}")

    def is_auto_send_gift(self):
        return bool(self._auto_send_gift)

    def set_auto_send_gift(self, v):
        self._auto_send_gift = bool(v)
        self._persist()
        self._fire_log(
            "INFO",
            f"中奖自动送礼 {'已开启' if self._auto_send_gift else '已关闭'}")

    def get_stats(self):
        return dict(self.stats)

    def get_running_count(self):
        return len(self.running_rooms)

    def get_pending_count(self):
        return len(self.get_registered_rooms())

    def _persist(self):
        save_rp_config({
            "pref_enabled": bool(self._pref_enabled),
            "anchor_enabled": bool(self.anchor_enabled),
            "auto_announce": bool(self._auto_announce),
            "auto_send_gift": bool(self._auto_send_gift),
        })

    # ============================================================
    #  事件推送
    # ============================================================
    def push_rp_event(self, event_type, payload):
        try:
            payload = dict(payload)
            payload["event_type"] = event_type
            payload["push_ts"] = time.time()
            events = self.stats.setdefault("rp_events", [])
            events.append(payload)
            if len(events) > 200:
                del events[:-200]
            self._fire_stats()
            room_id = int(payload.get("room_id", 0) or 0)
            msg = self._format_event_msg(event_type, payload)
            if msg and self.on_ui_event:
                try:
                    self.on_ui_event(room_id, msg, "yellow")
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _format_event_msg(event_type, payload):
        try:
            if event_type == "win_me":
                an = payload.get("award_name", "礼物")
                p = int(payload.get("award_price", 0) or 0)
                ps = f"（{p / 100:.2f}元）" if p > 0 else ""
                tn = int(payload.get("total_num", 0) or 0)
                return f"🎉 红包中奖！{an}{ps} · 共 {tn} 人获奖"
            if event_type == "anchor_win":
                an = payload.get("award_name", "礼物")
                n = int(payload.get("num", 1) or 1)
                return f"🎉 天选中奖！{an} x{n}"
        except Exception:
            pass
        return ""

    def _fire_status(self):
        if self.on_status_update:
            try:
                self.on_status_update()
            except Exception:
                pass

    def _fire_stats(self):
        if self.on_stats_update:
            try:
                self.on_stats_update(self.get_stats())
            except Exception:
                pass

    def _fire_log(self, level, msg):
        ts = time.strftime("%H:%M:%S")
        with self._log_buffer_lock:
            self._log_buffer.append((ts, level, msg))
        if self.on_log:
            try:
                self.on_log(level, msg)
            except Exception:
                pass
        try:
            log(msg, "RP", show=False)
        except Exception:
            pass

    def _rp_log(self, msg, level="INFO"):
        self._fire_log(level, msg)

    def _append_winner_record(self, room_id, lot_id, won, detail):
        try:
            _WINNERS_FILE.parent.mkdir(parents=True, exist_ok=True)
            ts = _now_shanghai_str()
            won_str = "中奖" if won else "未中奖"
            line = f"{ts} | {room_id}:{won_str}:{detail}\n"
            with open(_WINNERS_FILE, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception as e:
            log_err(f"写入中奖记录失败: {e}")

    def _request_scan_now(self):
        try:
            loop = self._loop
            evt = self._scan_now_event
            if loop is None or evt is None:
                return
            if loop.is_closed():
                return
            loop.call_soon_threadsafe(evt.set)
        except Exception:
            pass

    # ============================================================
    #  灯牌状态查询
    # ============================================================
    async def _check_fans_medal_state(self, session, room_id,
                                      use_cache=True):
        if not room_id:
            return {}
        # 缓存 300 秒
        if use_cache:
            with self._medal_state_lock:
                cached = self._medal_state_cache.get(room_id)
                if cached and time.time() - cached["ts"] < 300.0:
                    return dict(cached["state"])
        try:
            anchor_uid = self._anchor_uid_cache.get(room_id, 0)
            if not anchor_uid:
                return {}
            params = {
                "actionKey": "appkey",
                "appkey": _APPKEY,
                "build": "9130500",
                "c_locale": "zh-Hans_CN",
                "channel": "oppo",
                "device": "android",
                "disable_rcmd": "0",
                "mobi_app": "android",
                "platform": "android",
                "room_id": str(room_id),
                "ruid": str(anchor_uid),
                "s_locale": "zh-Hans_CN",
                "scene": "2",
                "source": "live",
                "statistics": ('{"appId":1,"platform":3,'
                               '"version":"9.13.0","abtest":""}'),
                "ts": str(int(time.time())),
                "version": "9.13.0",
            }
            params["sign"] = _appkey_sign(params)
            headers = _build_app_headers(
                self._app_session_id,
                referer=f"https://live.bilibili.com/{room_id}")
            async with session.get(
                _URL_ROOM_GIFT_LIST,
                params=params,
                headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            data = _robust_json_loads(
                text, "灯牌查询", room_id=room_id)
            if not data or data.get("code") != 0:
                return {}
            d = data.get("data") or {}
            preview = d.get("preview_medal_intimacy_gift") or {}
            current = preview.get("current") or {}
            medal = current.get("medal") or {}
            if not medal:
                state = {"has_medal": False, "is_light": False}
            else:
                state = {
                    "has_medal": True,
                    "is_light": int(medal.get("is_light", 0)) == 1,
                    "level": int(medal.get("level", 0)),
                    "medal_name": medal.get("medal_name", ""),
                    "target_id": int(medal.get("target_id", 0)),
                }
            with self._medal_state_lock:
                self._medal_state_cache[room_id] = {
                    "state": state, "ts": time.time()}
            return state
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(f"房间 {room_id} 检查灯牌失败: {e}", "WARN")
            return {}

    # ============================================================
    #  抢前检查：未点亮 → 点赞 100 → 复查
    # ============================================================
    async def _check_and_like_if_needed(self, session, room_id,
                                          anchor_uid):
        if not anchor_uid:
            return True, False, "无主播 UID"

        state = await self._check_fans_medal_state(session, room_id)

        if state.get("is_light"):
            medal_name = state.get("medal_name", "")
            level = state.get("level", 0)
            self._rp_log(
                "INFO",
                f"房间 {room_id} 灯牌「{medal_name} Lv{level}」"
                f"已点亮，跳过点赞")
            return False, True, "灯牌已点亮"

        if not state.get("has_medal"):
            self._rp_log(
                "INFO",
                f"房间 {room_id} 无粉丝勋章，发送 100 个点赞")
        else:
            medal_name = state.get("medal_name", "")
            level = state.get("level", 0)
            self._rp_log(
                "INFO",
                f"房间 {room_id} 灯牌「{medal_name} Lv{level}」"
                f"未点亮，发送 100 个点赞")

        ok, msg = await self._send_likes(
            session, room_id, anchor_uid, total=100)

        try:
            await asyncio.sleep(1.5)
            state2 = await self._check_fans_medal_state(
                session, room_id, use_cache=False)
            if state2.get("is_light"):
                medal_name = state2.get("medal_name", "")
                level = state2.get("level", 0)
                self._rp_log(
                    "OK",
                    f"房间 {room_id} 点赞完成 · 灯牌"
                    f"「{medal_name} Lv{level}」已点亮 ✓")
                return True, True, f"{msg} | 灯牌已点亮"
            else:
                self._rp_log(
                    "WARN",
                    f"房间 {room_id} 点赞完成 · 灯牌仍未点亮")
                return True, False, f"{msg} | 灯牌未点亮"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(
                f"房间 {room_id} 点赞后复查灯牌异常: {e}", "WARN")

        return True, False, msg

    # ============================================================
    #  中奖播报弹幕
    # ============================================================
    async def _send_announce_danmu(self, session, room_id, text):
        csrf = account.CSRF
        if not csrf:
            return False, "无 CSRF"
        if not text:
            return False, "无内容"
        text = text.strip()
        if len(text) > 30:
            text = text[:29] + "…"
        try:
            data = {
                "color": "16777215",
                "fontsize": "25",
                "mode": "1",
                "msg": text,
                "rnd": str(int(time.time())),
                "roomid": str(room_id),
                "bubble": "0",
                "csrf": csrf,
                "csrf_token": csrf,
            }
            headers = {
                "User-Agent": account.HEADERS.get(
                    "User-Agent", "Mozilla/5.0"),
                "Referer": f"https://live.bilibili.com/{room_id}",
                "Origin": "https://live.bilibili.com",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            async with session.post(
                _URL_DM_SEND,
                data=data, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text_resp = await resp.text()
            result = _robust_json_loads(
                text_resp, "中奖播报", room_id=room_id)
            if not result:
                return False, "无响应"
            code = result.get("code")
            if code == 0:
                return True, "已播报"
            if code == 1003212:
                return True, "已播报（重复）"
            if code in (10030, 10031):
                return False, f"弹幕受限 [{code}]"
            return False, f"[{code}] {result.get('message', '')}"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, str(e)

    async def _send_announce_danmu_standalone(self, room_id, text):
        if not self._auto_announce:
            return
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                ok, msg = await self._send_announce_danmu(
                    session, room_id, text)
            if ok:
                self._rp_log("OK", f"房间 {room_id} 中奖播报 · {msg}")
            else:
                self._rp_log(
                    "WARN", f"房间 {room_id} 中奖播报失败 · {msg}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(
                f"房间 {room_id} 中奖播报异常: {e}", "WARN")

    def _send_announce_danmu_bg(self, room_id, text):
        if not self._auto_announce:
            return
        try:
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            asyncio.run_coroutine_threadsafe(
                self._send_announce_danmu_standalone(room_id, text),
                loop)
        except Exception as e:
            log_err(f"提交中奖播报失败: {e}")

    # ============================================================
    #  待发送礼物队列（持久化）
    # ============================================================
    def _load_pending_gifts(self):
        if self._pending_gifts_loaded:
            return
        with self._pending_gifts_lock:
            if self._pending_gifts_loaded:
                return
            self._pending_gifts_loaded = True
            if not _PENDING_GIFTS_FILE.exists():
                return
            try:
                raw = _PENDING_GIFTS_FILE.read_text(encoding="utf-8")
                data = json.loads(raw)
                items = (data.get("items")
                         if isinstance(data, dict) else data) or []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    if it.get("sent"):
                        continue
                    # 跳过创建时间超过 120 秒的旧任务
                    created = float(it.get("created_at", 0) or 0)
                    if created > 0 and \
                            time.time() - created > 120.0:
                        continue
                    self._pending_gifts.append(it)
                if self._pending_gifts:
                    log_err(
                        f"已恢复 {len(self._pending_gifts)} 条"
                        f"待发送礼物记录")
            except Exception as e:
                log_err(f"加载待发送礼物失败: {e}")
                try:
                    bak = _PENDING_GIFTS_FILE.with_suffix(
                        f".broken_{int(time.time())}.json")
                    _PENDING_GIFTS_FILE.replace(bak)
                    log_err(f"损坏文件已备份到 {bak.name}")
                except Exception:
                    pass

    def _save_pending_gifts(self):
        try:
            _PENDING_GIFTS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with self._pending_gifts_lock:
                data = {"items": list(self._pending_gifts),
                        "saved_at": time.time()}
            tmp = _PENDING_GIFTS_FILE.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8")
            _os.replace(tmp, _PENDING_GIFTS_FILE)
        except Exception as e:
            log_err(f"保存待发送礼物失败: {e}")

    def _add_pending_gift(self, room_id, anchor_uid, award_name,
                          award_price, gift_num, lot_id, source):
        self._load_pending_gifts()
        now = time.time()
        task = {
            "task_id": f"{source}_{lot_id}_{int(now * 1000)}",
            "room_id": int(room_id),
            "anchor_uid": int(anchor_uid),
            "award_name": str(award_name or ""),
            "award_price": int(award_price or 0),
            "gift_num": int(gift_num or 1),
            "lot_id": int(lot_id) if lot_id else 0,
            "source": str(source),
            "created_at": now,
            # 首次尝试延迟 5 秒
            "next_try_at": now + 5.0,
            "retry_count": 0,
            "sent": False,
            "last_error": "",
        }
        with self._pending_gifts_lock:
            self._pending_gifts.append(task)
        self._save_pending_gifts()
        return task

    def _remove_pending_gift(self, task_id):
        with self._pending_gifts_lock:
            self._pending_gifts = [
                t for t in self._pending_gifts
                if t.get("task_id") != task_id]
        self._save_pending_gifts()

    def _schedule_send_win_gift(self, room_id, anchor_uid,
                                  award_name, award_price,
                                  gift_num, lot_id, source):
        if not self._auto_send_gift:
            return None
        try:
            task = self._add_pending_gift(
                room_id=room_id, anchor_uid=anchor_uid,
                award_name=award_name, award_price=award_price,
                gift_num=gift_num, lot_id=lot_id, source=source)
            self._rp_log(
                "INFO",
                f"房间 {room_id} {source}中奖礼物已入队 · "
                f"「{award_name}」x{gift_num} · "
                f"2 分钟内自动发送")
            return task
        except Exception as e:
            log_err(f"调度中奖礼物发送失败: {e}")
            return None

    # ============================================================
    #  包裹查询
    # ============================================================
    async def _query_bag_list(self, session, room_id):
        if not room_id:
            return {"ok": False, "msg": "无 room_id", "items": []}
        try:
            base_params = {
                "t": str(int(time.time() * 1000)),
                "room_id": str(room_id),
                "mobi_app": "web",
                "receive_users": "[]",
                "web_location": "444.8",
            }
            signed = await _wbi_sign_async(session, base_params)
            headers = _build_web_headers(room_id=room_id)
            async with session.get(
                _URL_BAG_LIST,
                params=signed,
                headers=headers,
            ) as resp:
                text = await resp.text()
            data = _robust_json_loads(
                text, "包裹查询", room_id=room_id)
            if data is None:
                return {"ok": False,
                        "msg": "响应非 JSON",
                        "items": []}
            if not data or data.get("code") != 0:
                return {"ok": False,
                        "msg": f"[{data.get('code')}] "
                               f"{data.get('message', '')}",
                        "items": []}
            d = data.get("data") or {}
            items = d.get("list")
            if items is None:
                items = []
            if not isinstance(items, list):
                items = []
            return {"ok": True, "items": items, "raw": d}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return {"ok": False, "msg": str(e), "items": []}

    def _match_bag_gift(self, bag_items, award_name, award_price):
        if not bag_items:
            return None
        award_name = (award_name or "").strip()

        if award_name:
            for it in bag_items:
                if not isinstance(it, dict):
                    continue
                name = (it.get("gift_name") or it.get("name")
                        or it.get("giftName") or "").strip()
                if name and name == award_name:
                    return it

        if award_name:
            for it in bag_items:
                if not isinstance(it, dict):
                    continue
                name = (it.get("gift_name") or it.get("name")
                        or it.get("giftName") or "").strip()
                if not name:
                    continue
                if award_name in name or name in award_name:
                    return it

        if award_price and award_price > 0:
            for it in bag_items:
                if not isinstance(it, dict):
                    continue
                p = int(it.get("price") or it.get("gift_price") or 0)
                if p == int(award_price):
                    return it

        return None

    # ============================================================
    #  发送包裹礼物（v2 sendBagMultiUser）
    # ============================================================
    async def _send_bag_gift_once(self, session, room_id, anchor_uid,
                                    bag_item, gift_num=1):
        my_uid = _get_my_uid()
        csrf = account.CSRF
        if not my_uid or not csrf or not anchor_uid:
            return False, "参数缺失", False
        if not isinstance(bag_item, dict):
            return False, "包裹项无效", False

        gift_id = int(bag_item.get("gift_id")
                      or bag_item.get("giftId")
                      or bag_item.get("id") or 0)
        bag_id = int(bag_item.get("bag_id")
                     or bag_item.get("bagId") or 0)
        if not gift_id:
            return False, "包裹项无 gift_id", False

        try:
            live_statistics = json.dumps({
                "pc_client": "pcWeb",
                "jumpfrom": "27040",
                "room_category": "0",
                "source_event": 0,
                "trackid": "-99998",
                "official_channel": {
                    "program_room_id": "-99998",
                    "program_up_id": "-99998",
                },
            }, separators=(",", ":"), ensure_ascii=False)

            statistics = json.dumps({
                "platform": 5,
                "pc_client": "pcWeb",
                "appId": 100,
            }, separators=(",", ":"), ensure_ascii=False)

            receive_users = json.dumps(
                [{"uid": int(anchor_uid)}],
                separators=(",", ":"), ensure_ascii=False)

            params = {
                "uid": str(my_uid),
                "gift_id": str(gift_id),
                "ruid": str(anchor_uid),
                "send_ruid": "0",
                "gift_num": str(int(gift_num) or 1),
                "bag_id": str(bag_id),
                "platform": "pc",
                "biz_code": "Live",
                "biz_id": str(room_id),
                "storm_beat_id": "0",
                "metadata": "",
                "price": "0",
                "receive_users": receive_users,
                "live_statistics": live_statistics,
                "statistics": statistics,
                "web_location": "444.8",
                "csrf": csrf,
                "csrf_token": csrf,
            }

            signed = await _wbi_sign_async(session, params)
            headers = _build_web_headers(room_id=room_id)

            async with session.post(
                _URL_SEND_BAG_GIFT,
                params=signed,
                headers=headers,
            ) as resp:
                text = await resp.text()

            result = _robust_json_loads(
                text, "包裹送礼", room_id=room_id)

            if result is None:
                return False, "响应非 JSON", True
            if not result:
                return False, "无响应", True

            code = result.get("code")
            message = (result.get("message")
                       or result.get("msg", ""))

            if code == 0:
                return True, "发送成功", False

            if code in (100011, 100010, 100012, -400, -403):
                return False, f"[{code}] {message}", False
            if code == 10030:
                return False, "需要短信验证", False
            if code in (1003005, 1003010):
                return False, f"[{code}] {message}", False
            if code in (1003007, 1003008, -1, -2, -352, -412):
                return False, f"[{code}] {message}", True
            return False, f"[{code}] {message}", False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, str(e), True

    async def _do_send_win_gift(self, session, task):
        room_id = int(task.get("room_id") or 0)
        anchor_uid = int(task.get("anchor_uid") or 0)
        award_name = task.get("award_name") or ""
        award_price = int(task.get("award_price") or 0)
        gift_num = int(task.get("gift_num") or 1)

        if not room_id or not anchor_uid:
            return "skip", "缺少 room_id/anchor_uid"

        q = await self._query_bag_list(session, room_id)
        if not q.get("ok"):
            return "retry", f"查询包裹失败: {q.get('msg', '')}"

        items = q.get("items") or []
        if not items:
            return "retry", "包裹为空"

        matched = self._match_bag_gift(items, award_name, award_price)
        if not matched:
            return "skip", (f"包裹中未找到「{award_name}」"
                            f"（可能是电池类奖励，无需发送）")

        ok, msg, retryable = await self._send_bag_gift_once(
            session, room_id, anchor_uid, matched, gift_num=gift_num)
        if ok:
            return "done", msg
        if retryable:
            return "retry", msg
        return "skip", msg

    async def _process_pending_gifts(self, session):
        """扫描并处理所有到期的待发送任务。

        规则：
          - 超过 120 秒（创建时间起）仍未发送成功 → 跳过并清理
          - 每次重试间隔 30 秒
          - 最多重试 10 次（兜底）
        """
        self._load_pending_gifts()
        with self._pending_gifts_lock:
            tasks = list(self._pending_gifts)

        now = time.time()
        for task in tasks:
            if self._stop_event.is_set():
                return
            if task.get("sent"):
                continue

            created_at = float(task.get("created_at", 0) or 0)
            # 2 分钟（120 秒）总超时 → 跳过
            if created_at > 0 and \
                    (now - created_at) > 120.0:
                self._rp_log(
                    "INFO",
                    f"房间 {task.get('room_id')} "
                    f"礼物「{task.get('award_name')}」"
                    f"超过 120 秒未发送成功，"
                    f"视为已发送/无需发送 · "
                    f"最后错误: {task.get('last_error', '无')}")
                self._remove_pending_gift(task.get("task_id"))
                continue

            if now < float(task.get("next_try_at", 0) or 0):
                continue

            # 兜底重试上限 10 次
            if int(task.get("retry_count", 0)) >= 10:
                self._rp_log(
                    "WARN",
                    f"房间 {task.get('room_id')} "
                    f"礼物「{task.get('award_name')}」"
                    f"重试超限，跳过")
                self._remove_pending_gift(task.get("task_id"))
                continue

            try:
                result, msg = await asyncio.wait_for(
                    self._do_send_win_gift(session, task),
                    timeout=15.0)
            except asyncio.TimeoutError:
                result, msg = "retry", "超时"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                result, msg = "retry", str(e)

            task_id = task.get("task_id")
            if result == "done":
                self._rp_log(
                    "OK",
                    f"房间 {task.get('room_id')} "
                    f"礼物「{task.get('award_name')}」已发送 · {msg}")
                self._remove_pending_gift(task_id)
            elif result == "skip":
                self._rp_log(
                    "INFO",
                    f"房间 {task.get('room_id')} "
                    f"礼物「{task.get('award_name')}」跳过 · {msg}")
                self._remove_pending_gift(task_id)
            else:   # retry
                task["retry_count"] = int(
                    task.get("retry_count", 0)) + 1
                task["last_error"] = msg
                # 30 秒后重试
                task["next_try_at"] = now + 30.0
                self._rp_log(
                    "WARN",
                    f"房间 {task.get('room_id')} "
                    f"礼物「{task.get('award_name')}」重试 "
                    f"({task['retry_count']}) · {msg}")
                self._save_pending_gifts()

    async def _pending_gift_retry_loop(self, session):
        self._load_pending_gifts()
        # 首次延迟 3 秒
        try:
            await asyncio.sleep(3.0)
        except asyncio.CancelledError:
            return
        while not self._stop_event.is_set():
            try:
                await self._process_pending_gifts(session)
            except asyncio.CancelledError:
                return
            except Exception as e:
                log_err(f"待发送礼物循环异常: {e}")
            # 每 10 秒扫一次
            waited = 0.0
            while waited < 10 and not self._stop_event.is_set():
                await asyncio.sleep(1.0)
                waited += 1.0

    # ============================================================
    #  主循环
    # ============================================================
    def _run_loop(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_main())
        except Exception as e:
            log_err(f"红包主循环异常: {e}")
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                pending = [t for t in asyncio.all_tasks(loop)
                           if not t.done()]
                if pending:
                    for t in pending:
                        t.cancel()
                    loop.run_until_complete(
                        asyncio.gather(*pending,
                                       return_exceptions=True))
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    async def _async_main(self):
        self._loop = asyncio.get_running_loop()
        self._scan_now_event = asyncio.Event()

        timeout = aiohttp.ClientTimeout(total=30)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                retry_task = asyncio.create_task(
                    self._pending_gift_retry_loop(session))
                try:
                    while not self._stop_event.is_set():
                        try:
                            await self._scan_and_spawn(session)
                        except Exception as e:
                            log_err(f"红包扫描异常: {e}")

                        try:
                            done = [t for t in self._winner_watch_tasks
                                    if t.done()]
                            for t in done:
                                self._winner_watch_tasks.discard(t)
                        except Exception:
                            pass

                        try:
                            done = [lid for lid, t in
                                    self._anchor_watch_tasks.items()
                                    if t.done()]
                            for lid in done:
                                self._anchor_watch_tasks.pop(lid, None)
                        except Exception:
                            pass

                        for rid in list(self.running_rooms.keys()):
                            t = self.running_rooms[rid]
                            if t.done():
                                self.running_rooms.pop(rid, None)

                        try:
                            await asyncio.wait_for(
                                self._scan_now_event.wait(),
                                timeout=30)
                            self._scan_now_event.clear()
                        except asyncio.TimeoutError:
                            pass
                        except asyncio.CancelledError:
                            raise
                finally:
                    if not retry_task.done():
                        retry_task.cancel()
                        try:
                            await retry_task
                        except (asyncio.CancelledError, Exception):
                            pass
        finally:
            await self._cancel_all_tasks()

    async def _cancel_all_tasks(self):
        tasks = []
        try:
            for rid, t in list(self.running_rooms.items()):
                if not t.done():
                    t.cancel()
                    tasks.append(t)
            self.running_rooms.clear()
        except Exception:
            pass
        try:
            for t in list(self._winner_watch_tasks):
                if not t.done():
                    t.cancel()
                    tasks.append(t)
            self._winner_watch_tasks.clear()
        except Exception:
            pass
        try:
            for t in list(self._anchor_watch_tasks.values()):
                if not t.done():
                    t.cancel()
                    tasks.append(t)
            self._anchor_watch_tasks.clear()
        except Exception:
            pass
        try:
            for t in list(self._presence_tasks.values()):
                if not t.done():
                    t.cancel()
                    tasks.append(t)
            self._presence_tasks.clear()
        except Exception:
            pass
        if tasks:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            except Exception:
                pass

    async def _scan_and_spawn(self, session):
        rooms = self.get_registered_rooms()
        if not rooms:
            return
        for rid, uid in rooms.items():
            if self._stop_event.is_set():
                return
            if rid in self.running_rooms:
                continue
            task = asyncio.create_task(
                self._grab_worker(session, rid, uid))
            self.running_rooms[rid] = task
            self._fire_log("INFO", f"房间 {rid} worker 已启动")

    def _filter_packets(self, packets):
        now = time.time()
        valid = []
        for p in packets:
            try:
                end_time = int(p.get("end_time", 0) or 0)
                if end_time and end_time <= now + 2:
                    continue
                total_price = int(p.get("total_price", 0) or 0)
                if total_price <= 0:
                    continue
                valid.append(p)
            except Exception:
                continue
        return valid

    async def _fetch_anchor_uid(self, session, room_id):
        cached = self._anchor_uid_cache.get(room_id)
        if cached:
            return cached
        try:
            headers = _build_app_headers(
                self._app_session_id,
                referer=f"https://live.bilibili.com/{room_id}")
            async with session.get(
                _URL_ANCHOR_IN_ROOM,
                params={"roomid": str(room_id)},
                headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            data = _robust_json_loads(
                text, "主播信息", room_id=room_id)
            if data and data.get("code") == 0:
                info = ((data.get("data") or {}).get("info") or {})
                uid = int(info.get("uid", 0) or 0)
                if uid:
                    self._anchor_uid_cache[room_id] = uid
                    return uid
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        try:
            headers = _build_app_headers(
                self._app_session_id,
                referer=f"https://live.bilibili.com/{room_id}")
            async with session.get(
                _URL_INFO_BY_ROOM,
                params={"room_id": str(room_id)},
                headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            data = _robust_json_loads(
                text, "房间信息", room_id=room_id)
            if data and data.get("code") == 0:
                room_info = ((data.get("data") or {})
                             .get("room_info") or {})
                uid = int(room_info.get("uid", 0) or 0)
                if uid:
                    self._anchor_uid_cache[room_id] = uid
                    return uid
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        return 0

    # ============================================================
    #  在场保障
    # ============================================================
    async def _room_entry(self, session, room_id, anchor_uid=0,
                          force=False):
        now = time.time()
        last = self._last_entry_at.get(room_id, 0)
        # 12 秒内不重复上报
        if not force and now - last < 12:
            return True
        try:
            data = {
                "room_id": str(room_id),
                "ruid": str(anchor_uid),
                "platform": "web",
            }
            if account.CSRF:
                data["csrf"] = account.CSRF
                data["csrf_token"] = account.CSRF
            headers = {
                "User-Agent": account.HEADERS.get(
                    "User-Agent", "Mozilla/5.0"),
                "Referer": f"https://live.bilibili.com/{room_id}",
                "Origin": "https://live.bilibili.com",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            async with session.post(
                _URL_ROOM_ENTRY,
                data=data, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                ok = await resp.read() is not None
            if ok:
                self._last_entry_at[room_id] = now
            return ok
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _send_watch_heartbeat(self, session, room_id):
        now = time.time()
        last = self._last_watch_heartbeat.get(room_id, 0)
        # 15 秒内不重复
        if now - last < 15:
            return True
        my_uid = _get_my_uid()
        csrf = account.CSRF
        if not my_uid or not csrf:
            return False
        try:
            data = {
                "aid": 0, "cid": 0, "bvid": "",
                "mid": str(my_uid),
                "csrf": csrf,
                "played_time": 0,
                "real_time": 0,
                "start_ts": str(int(now)),
                "type": 3, "dt": 2,
                "play_type": 0,
                "video_duration": 0,
                "sub_type": 0,
                "last_play_progress_time": 0,
                "max_play_progress_time": 0,
                "outer": 0,
                "spmid": "444.8",
                "from_spmid": "main.unknown",
                "session": str(uuid.uuid4()),
                "room_id": str(room_id),
            }
            headers = {
                "User-Agent": account.HEADERS.get(
                    "User-Agent", "Mozilla/5.0"),
                "Referer": f"https://live.bilibili.com/{room_id}",
                "Origin": "https://www.bilibili.com",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            async with session.post(
                _URL_WATCH_HEARTBEAT,
                data=data, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                try:
                    text = await resp.text()
                    result = _robust_json_loads(
                        text, "观看心跳", room_id=room_id)
                    ok = (result or {}).get("code") == 0
                except Exception:
                    ok = True
            if ok:
                self._last_watch_heartbeat[room_id] = now
            return ok
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _send_likes(self, session, room_id, anchor_uid, total=100):
        if not anchor_uid:
            return False, "无主播 UID"
        csrf = account.CSRF
        my_uid = _get_my_uid()
        if not csrf or not my_uid:
            return False, "未登录"
        sent = 0
        while sent < total:
            # 单次最多 100
            n = min(100, total - sent)
            base = {
                "click_time": int(n),
                "room_id": int(room_id),
                "anchor_id": int(anchor_uid),
                "uid": int(my_uid),
                "csrf": csrf,
                "csrf_token": csrf,
            }
            signed = await _wbi_sign_async(session, base)
            headers = _build_app_headers(
                self._app_session_id,
                referer=f"https://live.bilibili.com/{room_id}",
                extra={"Content-Type":
                       "application/x-www-form-urlencoded"})
            try:
                async with session.post(
                    _URL_LIKE_REPORT,
                    data=urllib.parse.urlencode(signed),
                    headers=headers,
                    cookies=account.get_cookie_dict(),
                ) as resp:
                    text = await resp.text()
                result = _robust_json_loads(
                    text, "点赞上报", room_id=room_id)
                if result and result.get("code") == 0:
                    sent += n
                else:
                    msg = (result or {}).get("message", "")
                    if "风控" in msg or \
                            (result or {}).get("code") == -352:
                        return sent >= total, f"已点赞 {sent}"
                    return sent >= total, \
                        f"[{(result or {}).get('code')}] {msg}"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                return False, str(e)
            # 每次间隔 0.1 秒
            await asyncio.sleep(0.1)
        return True, f"已点赞 {sent}"

    async def _ensure_in_room(self, session, room_id, anchor_uid,
                                with_likes=False):
        try:
            await self._room_entry(
                session, room_id, anchor_uid, force=True)
            await self._send_watch_heartbeat(session, room_id)
            if with_likes and anchor_uid:
                await self._send_likes(
                    session, room_id, anchor_uid, total=30)
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _presence_loop(self, session, room_id):
        # 最多等 30 秒拿主播 UID
        for _ in range(60):
            if self._stop_event.is_set():
                return
            if self._anchor_uid_cache.get(room_id):
                break
            await asyncio.sleep(0.5)
        anchor_uid = self._anchor_uid_cache.get(room_id, 0)
        try:
            await self._room_entry(
                session, room_id, anchor_uid, force=True)
            await self._send_watch_heartbeat(session, room_id)
        except Exception:
            pass
        # 每 12 秒循环
        while not self._stop_event.is_set():
            anchor_uid = self._anchor_uid_cache.get(room_id, 0)
            try:
                await self._room_entry(session, room_id, anchor_uid)
                await self._send_watch_heartbeat(session, room_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            waited = 0.0
            while waited < 12 and not self._stop_event.is_set():
                chunk = min(1.0, 12 - waited)
                await asyncio.sleep(chunk)
                waited += chunk

    # ============================================================
    #  拉红包/关注/弹幕
    # ============================================================
    async def _get_packets(self, session, room_id):
        anchor_uid = self._anchor_uid_cache.get(room_id, 0)
        try:
            await self._room_entry(session, room_id, anchor_uid)
            await self._send_watch_heartbeat(session, room_id)
        except Exception:
            pass
        try:
            csrf = account.CSRF
            if not csrf:
                return None
            base = {
                "csrf": csrf,
                "mobi_app": "android",
                "platform": "android",
                "room_id": str(room_id),
                "statistics": ('{"appId":1,"version":"9.13.0",'
                               '"abtest":"","platform":3}'),
                "web_location": "444.248",
            }
            signed = await _wbi_sign_async(session, base)
            headers = _build_app_headers(
                self._app_session_id, referer=_POPULARITY_REFERER)
            async with session.get(
                _URL_RP_ACTIVE_LIST,
                params=signed, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            data = _robust_json_loads(
                text, "拉红包", room_id=room_id)
            if not data or data.get("code") != 0:
                return None
            rp_list = (data.get("data") or {}).get("list")
            return rp_list or []
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(f"房间 {room_id} 拉红包失败: {e}", "ERR")
            return None

    async def _follow_anchor(self, session, anchor_uid, room_id):
        if not anchor_uid:
            return False, "无主播 UID"
        now = time.time()
        with self._follow_lock:
            last = self._followed_anchors.get(anchor_uid, 0)
            # 5 分钟内不重复关注
            if now - last < 300:
                return True, "已关注（缓存）"
        my_uid = _get_my_uid()
        if not my_uid:
            return False, "未获取自己的 UID"
        try:
            csrf = account.CSRF
            base = {
                "csrf": csrf,
                "uid": str(my_uid),
                "target_uid": str(anchor_uid),
                "mobi_app": "android",
                "platform": "android",
                "statistics": ('{"appId":1,"version":"9.13.0",'
                               '"abtest":"","platform":3}'),
                "web_location": "444.248",
            }
            signed = await _wbi_sign_async(session, base)
            headers = _build_app_headers(
                self._app_session_id,
                referer=f"https://live.bilibili.com/{room_id}")
            async with session.get(
                _URL_RP_FOLLOW,
                params=signed, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            result = _robust_json_loads(
                text, "关注主播", room_id=room_id)
            if not result:
                return False, "无响应"
            code = result.get("code")
            if code == 0:
                with self._follow_lock:
                    self._followed_anchors[anchor_uid] = now
                return True, "关注成功"
            if code == 22001:
                with self._follow_lock:
                    self._followed_anchors[anchor_uid] = now
                return True, "已关注"
            if code == 22014:
                return False, "关注数已满"
            return False, f"[{code}] {result.get('message', '')}"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, str(e)

    async def _send_danmu(self, session, room_id, msg, lot_id):
        if not msg:
            return True, "无需发送"
        if lot_id in self._sent_danmu:
            return True, "弹幕已发送"
        csrf = account.CSRF
        if not csrf:
            return False, "无 CSRF"
        anchor_uid = self._anchor_uid_cache.get(room_id, 0)
        try:
            await self._room_entry(
                session, room_id, anchor_uid, force=True)
        except Exception:
            pass
        try:
            data = {
                "color": "16777215", "fontsize": "25", "mode": "1",
                "msg": msg, "rnd": str(int(time.time())),
                "roomid": str(room_id), "bubble": "0",
                "csrf": csrf, "csrf_token": csrf,
            }
            headers = {
                "User-Agent": account.HEADERS.get(
                    "User-Agent", "Mozilla/5.0"),
                "Referer": f"https://live.bilibili.com/{room_id}",
                "Origin": "https://live.bilibili.com",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            async with session.post(
                _URL_DM_SEND,
                data=data, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text_resp = await resp.text()
            result = _robust_json_loads(
                text_resp, "发送弹幕", room_id=room_id)
            if not result:
                return False, "无响应"
            code = result.get("code")
            if code == 0:
                self._sent_danmu[lot_id] = time.time()
                return True, "弹幕已发送"
            if code in (10030, 10031):
                return False, f"弹幕受限 [{code}]"
            if code == 1003212:
                return True, "弹幕已发送（重复）"
            return False, f"[{code}] {result.get('message', '')}"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, str(e)

    # ============================================================
    #  RedPocketDraw
    # ============================================================
    async def _join_packet(self, session, room_id, anchor_uid, lot_id):
        my_uid = _get_my_uid()
        csrf = account.CSRF
        if not csrf:
            return False, "无 CSRF"
        if not my_uid:
            return False, "无 UID"
        if not anchor_uid:
            return False, "无主播 UID"
        buvid = _get_buvid()
        live_statistics = json.dumps({
            "pc_client": "pink", "jumpfrom": "-99998",
            "source_event": "0", "room_category": "-99998",
            "official_channel": "-99998", "screen_status": "-99998",
            "room_id": "-99998", "up_id": "-99998",
            "parent_area_id": "-99998", "area_id": "-99998",
            "live_status": "-99998", "spm_id": "-99998",
            "session_id": "-99998", "launch_id": "-99998",
            "simple_id": "-99998", "av_id": "-99998",
            "flow_extend": "-99998", "bussiness_extend": "-99998",
            "data_extend": "-99998", "trackid": "-99998",
            "action_id": "-99998", "user_status": "-99998",
            "buvid": buvid,
        }, separators=(",", ":"), ensure_ascii=False)

        # 最多重试 3 次
        for attempt in range(3):
            url = ""
            headers = {}
            body = {}
            try:
                query_base = {
                    "csrf": csrf,
                    "mobi_app": "android",
                    "platform": "android",
                    "statistics":
                        '{"appId":1,"version":"9.13.0",'
                        '"abtest":"","platform":3}',
                }
                signed_query = await _wbi_sign_async(session, query_base)
                body = {
                    "uid": my_uid, "room_id": int(room_id),
                    "ruid": int(anchor_uid), "lot_id": int(lot_id),
                    "spm_id":
                        "live.live-room-detail.red-envelope.extract",
                    "jump_from": "99998",
                    "session_id": "-99998",
                    "statistics":
                        '{"appId":0,"platform":3,'
                        '"version":"9.13.0","abtest":""}',
                    "live_statistics": live_statistics,
                }
                url = (_URL_RP_DRAW + "?" +
                       urllib.parse.urlencode(signed_query))
                headers = _build_app_headers(
                    self._app_session_id,
                    referer=f"https://live.bilibili.com/{room_id}",
                    extra={"Content-Type":
                           "application/json; charset=utf-8"})
                body_bytes = json.dumps(body).encode("utf-8")
                async with session.post(
                    url, data=body_bytes, headers=headers,
                    cookies=account.get_cookie_dict(),
                ) as resp:
                    text = await resp.text()
                result = _robust_json_loads(
                    text, "红包参与", room_id=room_id)
                if not result:
                    if attempt < 2:
                        await asyncio.sleep(0.5)
                        continue
                    return False, "无响应"
                code = result.get("code")
                message = (result.get("message")
                           or result.get("msg", ""))
                if code == 0:
                    return True, "成功参与"
                if code == 1009114:
                    return True, "已参与"
                if code in (1009106, -400, -403):
                    self._dump_draw_request(
                        lot_id, room_id, attempt,
                        url, headers, body, result)
                if code == 1009106:
                    if attempt < 2:
                        await asyncio.sleep(0.5)
                        continue
                    return False, f"重试耗尽 [{code}] {message}"
                if code == 1009109:
                    return False, "红包已抢完"
                if code == 1009107:
                    return False, "未关注主播"
                if code == 1009108:
                    return False, "未发送弹幕"
                return False, f"[{code}] {message}"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if attempt < 2:
                    await asyncio.sleep(0.5)
                    continue
                return False, str(e)
        return False, "重试耗尽"

    def _dump_draw_request(self, lot_id, room_id, attempt,
                            url, headers, body, result):
        try:
            safe_headers = dict(headers)
            for k in list(safe_headers.keys()):
                if k.lower() == "cookie":
                    safe_headers.pop(k)
            pretty_body = json.dumps(body, ensure_ascii=False, indent=2)
            pretty_resp = json.dumps(result, ensure_ascii=False, indent=2)
            self._rp_log("===== RedPocketDraw 参数错误 =====", "ERR")
            self._rp_log(
                f"lot_id={lot_id} room_id={room_id} "
                f"attempt={attempt}", "ERR")
            self._rp_log(f"POST {url}", "ERR")
            self._rp_log(
                "headers: " + json.dumps(
                    safe_headers, ensure_ascii=False), "ERR")
            self._rp_log("body:\n" + pretty_body, "ERR")
            self._rp_log("resp:\n" + pretty_resp, "ERR")
            self._rp_log("===== RedPocketDraw 参数错误 END =====", "ERR")
        except Exception as e:
            self._rp_log(f"_dump_draw_request 失败: {e}", "ERR")

    # ============================================================
    #  Worker
    # ============================================================
    async def _grab_worker(self, session, room_id, uid):
        try:
            if uid:
                self._anchor_uid_cache[room_id] = int(uid)
            else:
                await self._fetch_anchor_uid(session, room_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

        if room_id not in self._presence_tasks or \
                self._presence_tasks[room_id].done():
            pres = asyncio.create_task(
                self._presence_loop(session, room_id))
            self._presence_tasks[room_id] = pres

        ws_task = asyncio.create_task(
            self._ws_listen(session, room_id, uid))

        try:
            while not self._stop_event.is_set():
                try:
                    new_packets = await self._get_packets(session, room_id)
                    packets = self._filter_packets(new_packets) \
                        if new_packets else []
                except asyncio.CancelledError:
                    raise
                except Exception:
                    packets = []

                if packets:
                    for p in packets:
                        if self._stop_event.is_set():
                            return
                        try:
                            await self._try_grab_one(
                                session, room_id, uid, p)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            self._rp_log(
                                f"房间 {room_id} 抢红包异常: {e}",
                                "ERR")

                if self.anchor_enabled:
                    try:
                        for _ in range(2):
                            if self._stop_event.is_set():
                                return
                            lot_info = await self._check_anchor_lot(
                                session, room_id)
                            if lot_info:
                                await self._process_anchor_lot(
                                    session, room_id, lot_info)
                            await asyncio.sleep(1)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        self._rp_log(
                            f"房间 {room_id} 天选异常: {e}", "WARN")

                for _ in range(2):
                    if self._stop_event.is_set():
                        return
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_err(f"worker 异常 (房间 {room_id}): {e}")
        finally:
            if ws_task is not None:
                if not ws_task.done():
                    ws_task.cancel()
                try:
                    await ws_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            pres = self._presence_tasks.pop(room_id, None)
            if pres and not pres.done():
                pres.cancel()
                try:
                    await pres
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            self.running_rooms.pop(room_id, None)
            self._fire_status()
            self._fire_stats()

    async def _try_grab_one(self, session, room_id, uid, p):
        lot_id = p.get("lot_id")
        if not lot_id:
            return
        try:
            lot_id = int(lot_id)
        except Exception:
            return

        if not self._mark_set(self._seen_rp_lots, lot_id,
                               self._rp_order):
            return

        user_status = int(p.get("user_status", 2) or 2)
        if user_status == 1:
            return

        join_req = int(p.get("join_requirement", 0) or 0)
        danmu = p.get("danmu", "") or ""
        price = int(p.get("total_price", 0) or 0) / 100
        wait_num = int(p.get("wait_num", 0) or 0)
        end_time = int(p.get("end_time", 0) or 0)

        anchor_uid = (self._anchor_uid_cache.get(room_id)
                      or int(uid) or 0)
        if not anchor_uid:
            anchor_uid = await self._fetch_anchor_uid(session, room_id)
        if not anchor_uid:
            return

        self._rp_log(
            f"房间 {room_id} 红包 {lot_id} · {price}元 · 剩{wait_num} · "
            f"结束 {_ts_to_shanghai(end_time)}")

        try:
            await self._check_and_like_if_needed(
                session, room_id, anchor_uid)
            await asyncio.sleep(0.8)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(
                f"房间 {room_id} 红包 {lot_id} 灯牌检查异常: {e}",
                "WARN")

        if join_req == 1:
            ok, msg = await self._follow_anchor(
                session, anchor_uid, room_id)
            if not ok:
                self._fire_log(
                    "ERR",
                    f"房间 {room_id} 红包 {lot_id} 关注失败: {msg}")
                return

        if danmu:
            ok, msg = await self._send_danmu(
                session, room_id, danmu, lot_id)
            if not ok:
                self._fire_log(
                    "ERR",
                    f"房间 {room_id} 红包 {lot_id} 弹幕失败: {msg}")
                return
            await asyncio.sleep(1.5)

        try:
            await self._room_entry(
                session, room_id, anchor_uid, force=True)
            await self._send_watch_heartbeat(session, room_id)
        except Exception:
            pass
        await asyncio.sleep(0.3)

        ok, msg = await self._join_packet(
            session, room_id, anchor_uid, lot_id)

        if not ok and anchor_uid:
            retry_hint = any(kw in msg for kw in
                             ("未在", "不在", "参与失败", "参数",
                              "未参与", "-400", "-403"))
            if retry_hint:
                self._rp_log(
                    f"房间 {room_id} 红包 {lot_id} 疑似不在场 "
                    f"({msg})，强化后重试")
                try:
                    await self._ensure_in_room(
                        session, room_id, anchor_uid,
                        with_likes=False)
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                ok, msg = await self._join_packet(
                    session, room_id, anchor_uid, lot_id)

        if ok:
            self.stats["joined"] += 1
            self._fire_log(
                "OK",
                f"房间 {room_id} 红包 {lot_id} ({price}元) · {msg}")
            try:
                my_uid = _get_my_uid()
                if my_uid:
                    self._start_winner_watch(
                        session, room_id, lot_id, my_uid, end_time)
            except Exception:
                pass
        else:
            self._fire_log(
                "ERR",
                f"房间 {room_id} 红包 {lot_id} ({price}元) · {msg}")
        self._fire_stats()

    # ============================================================
    #  天选
    # ============================================================
    async def _check_anchor_lot(self, session, room_id):
        try:
            csrf = account.CSRF
            if not csrf:
                return None
            base = {
                "csrf": csrf,
                "roomid": str(room_id),
                "web_location": "444.256",
            }
            signed = await _wbi_sign_async(session, base)
            headers = {
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/148.0 Safari/537.36"),
                "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Origin": "https://live.bilibili.com",
                "Referer": "https://live.bilibili.com/",
                "X-Requested-With": "mark.via",
            }
            async with session.get(
                _URL_ANCHOR_CHECK, params=signed, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            result = _robust_json_loads(
                text, "天选检查", room_id=room_id)
            if not result or result.get("code") != 0:
                return None
            data = result.get("data") or {}
            lot_id = int(data.get("id", 0) or 0)
            if not lot_id:
                return None
            award_users = data.get("award_users") or []
            if award_users:
                award_name = data.get("award_name", "礼物")
                self._handle_anchor_award_result(
                    room_id, lot_id, award_name, award_users)
            if int(data.get("status", 0) or 0) != 1:
                return None
            anchor_uid = self._anchor_uid_cache.get(room_id, 0)
            try:
                await self._ensure_in_room(
                    session, room_id, anchor_uid)
            except Exception:
                pass
            return data
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    def _handle_anchor_award_result(self, room_id, lot_id,
                                     award_name, winners_list):
        if not self.try_mark_anchor_lot(lot_id):
            return
        my_uid = _get_my_uid()
        my_uname = _get_my_uname()
        all_winners = []
        my_num = 0
        for w in winners_list or []:
            if not isinstance(w, dict):
                continue
            try:
                w_uid = int(w.get("uid", 0))
                w_name = (w.get("uname")
                          or w.get("name")
                          or str(w_uid))
                num = int(w.get("num")
                          or w.get("award_num") or 1)
                all_winners.append(f"{w_name}x{num}")
                if my_uid > 0 and w_uid == my_uid:
                    my_num = num
                elif my_uname and w_name == my_uname:
                    my_num = num
            except Exception:
                continue

        winners_str = (" | ".join(all_winners)
                       if all_winners else "(无名单)")
        total = len(winners_list or [])

        if my_num <= 0:
            self._fire_log(
                "INFO",
                f"房间 {room_id} 天选 {lot_id} 开奖 · 未中 · "
                f"共 {total} 人")
            self._append_winner_record(
                room_id, lot_id, False,
                f"天选 {award_name} | 共{total}人 | {winners_str}")
            self._fire_stats()
            return

        self.stats["anchor_won"] += 1
        self.stats["gifts"].append({
            "room_id": room_id, "lot_id": lot_id,
            "gift_name": award_name, "num": my_num,
            "tag": "天选", "ts": time.time(),
        })
        if len(self.stats["gifts"]) > 100:
            self.stats["gifts"] = self.stats["gifts"][-100:]

        self._fire_log(
            "WIN",
            f"🎉 天选中奖！房间 {room_id} · {award_name} x{my_num}")

        self._append_winner_record(
            room_id, lot_id, True,
            f"天选 {award_name} x{my_num} | 共{total}人 | {winners_str}")

        announce_text = f"🎉恭喜我中天选！{award_name}"
        if my_num > 1:
            announce_text = f"🎉恭喜我中天选！{award_name}x{my_num}"
        self._send_announce_danmu_bg(room_id, announce_text)

        anchor_uid_for_gift = self._anchor_uid_cache.get(room_id, 0)
        self._schedule_send_win_gift(
            room_id=room_id,
            anchor_uid=anchor_uid_for_gift,
            award_name=award_name,
            award_price=0,
            gift_num=my_num,
            lot_id=lot_id,
            source="天选")

        self._fire_stats()
        self.push_rp_event("anchor_win", {
            "room_id": room_id, "lot_id": lot_id,
            "award_name": award_name, "num": my_num,
        })

    async def _join_anchor_lot(self, session, room_id, lot_id,
                                anchor_uid=0):
        csrf = account.CSRF
        if not csrf:
            return False, "无 CSRF"
        try:
            lot_id_int = int(lot_id)
        except Exception:
            return False, "lot_id 无效"
        live_statistics = json.dumps({
            "pc_client": "pink", "jumpfrom": "-99998",
            "room_category": "0", "lottery_id": lot_id_int,
            "lottery_type": 1, "trackid": "-99998",
        }, separators=(",", ":"), ensure_ascii=False)

        # 最多重试 2 次
        for attempt in range(2):
            try:
                body = {
                    "csrf": csrf, "id": str(lot_id_int),
                    "jump_from_str": "",
                    "live_statistics": live_statistics,
                    "platform": "pc", "room_id": str(room_id),
                    "session_id": "",
                    "spm_id": "444.8.interaction.anchor_draw_auto",
                }
                signed = await _wbi_sign_async(session, dict(body))
                w_rid = signed.pop("w_rid", "")
                wts = signed.pop("wts", "")
                url = _URL_ANCHOR_JOIN
                if w_rid or wts:
                    parts = []
                    if w_rid:
                        parts.append(f"w_rid={w_rid}")
                    if wts:
                        parts.append(f"wts={wts}")
                    url += "?" + "&".join(parts)
                headers = {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/148.0.0.0 Safari/537.36"),
                    "Accept": "*/*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Content-Type":
                        "application/x-www-form-urlencoded",
                    "Origin": "https://live.bilibili.com",
                    "Referer": "https://live.bilibili.com/",
                    "X-Requested-With": "mark.via",
                }
                async with session.post(
                    url, data=urllib.parse.urlencode(body),
                    headers=headers,
                    cookies=account.get_cookie_dict(),
                ) as resp:
                    text = await resp.text()
                result = _robust_json_loads(
                    text, "天选参与", room_id=room_id)
                if not result:
                    if attempt < 1:
                        await asyncio.sleep(0.3)
                        continue
                    return False, "无响应"
                code = result.get("code")
                message = (result.get("message")
                           or result.get("msg", ""))
                if code == 0:
                    try:
                        await asyncio.sleep(0.5)
                        has_r, award_users, _st = \
                            await self._check_anchor_lot_result(
                                session, room_id, lot_id_int)
                        if has_r and award_users:
                            my_uid = _get_my_uid()
                            my_uname = _get_my_uname()
                            found = False
                            for w in award_users:
                                if not isinstance(w, dict):
                                    continue
                                w_uid = int(w.get("uid", 0) or 0)
                                w_name = (w.get("uname")
                                          or w.get("name") or "")
                                if (my_uid > 0 and w_uid == my_uid) or \
                                   (my_uname and w_name == my_uname):
                                    found = True
                                    break
                            if found:
                                return True, "成功参与（已验证）"
                    except Exception:
                        pass
                    return True, "成功参与"
                if code in (1009101, 1009102):
                    return True, "已参与"
                if code == -403:
                    return False, "疑似需点亮粉丝牌/未关注"
                return False, f"[{code}] {message}"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if attempt < 1:
                    await asyncio.sleep(0.3)
                    continue
                return False, str(e)
        return False, "重试耗尽"

    async def _process_anchor_lot(self, session, room_id, lot_data):
        try:
            lot_id = int(lot_data.get("id", 0) or 0)
            if not lot_id:
                return
            if not self._mark_set(self._seen_anchor_lots, lot_id,
                                   self._anchor_order):
                return
            award_name = lot_data.get("award_name", "礼物")
            award_num = int(lot_data.get("award_num", 1) or 1)
            require_type = int(lot_data.get("require_type", 0) or 0)
            require_text = lot_data.get("require_text", "") or ""
            anchor_uid = int(lot_data.get("ruid", 0) or 0)
            goaway_time = int(lot_data.get("goaway_time", 0) or 0)
            if goaway_time < 0:
                return
            current_time = int(lot_data.get("current_time", 0) or 0)
            server_now = current_time or int(time.time())
            end_ts = server_now + goaway_time
            local_end = time.time() + max(goaway_time, 0)

            self._rp_log(
                f"房间 {room_id} 天选 {lot_id} 发现 "
                f"({award_name} x{award_num}) · "
                f"require_type={require_type} "
                f"text='{require_text}' · "
                f"结束时间 {_ts_to_shanghai(end_ts)} "
                f"(剩 {goaway_time}s)")

            # 抢前检查灯牌（不满足时也顺便点赞 100）
            if anchor_uid:
                try:
                    await self._check_and_like_if_needed(
                        session, room_id, anchor_uid)
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self._rp_log(
                        f"房间 {room_id} 天选 {lot_id} "
                        f"灯牌检查异常: {e}", "WARN")

            if require_type == 1 and anchor_uid:
                ok, msg = await self._follow_anchor(
                    session, anchor_uid, room_id)
                self._rp_log(
                    "OK" if ok else "ERR",
                    f"房间 {room_id} 天选 {lot_id} 关注 · {msg}")

            if anchor_uid:
                try:
                    await self._room_entry(
                        session, room_id, anchor_uid, force=True)
                    await self._send_watch_heartbeat(
                        session, room_id)
                except Exception:
                    pass
                await asyncio.sleep(0.5)

            ok, msg = await self._join_anchor_lot(
                session, room_id, lot_id, anchor_uid=anchor_uid)

            # 永久性失败关键字命中 → 直接跳过
            if not ok and any(
                kw in msg for kw in (
                    "粉丝勋章等级不满足",
                    "勋章等级不满足",
                    "粉丝团等级不满足",
                    "粉丝团成员",
                    "等级不足",
                    "等级不够",
                    "等级不满足",
                    "无参与资格",
                    "参与资格不足",
                    "关注数已满",
                    "关注上限",
                    "主播黑名单",
                    "被拉黑",
                    "已在黑名单",
                )
            ):
                self._fire_log(
                    "INFO",
                    f"房间 {room_id} 天选 {lot_id} "
                    f"({award_name} x{award_num}) 无法参与 · {msg} "
                    f"→ 已自动跳过")
                self._append_winner_record(
                    room_id, lot_id, False,
                    f"天选 {award_name} | 无法参与 | {msg}")
                self._fire_stats()
                return

            need_retry = False
            need_like_1000 = False
            if not ok:
                if any(kw in msg for kw in
                       ("未在", "不在", "直播间", "1002", "未参与",
                        "粉丝牌", "未关注", "点亮")):
                    need_retry = True
                if any(kw in msg for kw in
                       ("灯牌", "勋章", "粉丝团", "点亮", "亲密度",
                        "粉丝牌")):
                    need_like_1000 = True

            if need_retry and anchor_uid:
                self._rp_log(
                    "INFO",
                    f"房间 {room_id} 天选 {lot_id} 疑似不在场 "
                    f"({msg})，强化后重试")
                try:
                    await self._ensure_in_room(
                        session, room_id, anchor_uid,
                        with_likes=False)
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                ok, msg = await self._join_anchor_lot(
                    session, room_id, lot_id, anchor_uid=anchor_uid)

                if not ok and any(
                    kw in msg for kw in (
                        "粉丝勋章等级不满足",
                        "勋章等级不满足",
                        "粉丝团等级不满足",
                        "粉丝团成员",
                        "等级不足",
                        "等级不够",
                        "等级不满足",
                        "无参与资格",
                        "参与资格不足",
                        "关注数已满",
                        "关注上限",
                        "主播黑名单",
                        "被拉黑",
                        "已在黑名单",
                    )
                ):
                    self._fire_log(
                        "INFO",
                        f"房间 {room_id} 天选 {lot_id} "
                        f"({award_name} x{award_num}) 无法参与 · {msg} "
                        f"→ 已自动跳过")
                    self._append_winner_record(
                        room_id, lot_id, False,
                        f"天选 {award_name} | 无法参与 | {msg}")
                    self._fire_stats()
                    return

            # 需要激活粉丝团时点赞 1000
            if (not ok) and need_like_1000 and anchor_uid:
                self._rp_log(
                    "INFO",
                    f"房间 {room_id} 天选 {lot_id} 需要激活粉丝团，"
                    f"发送 1000 点赞")
                like_ok, like_msg = await self._activate_medal_by_like(
                    session, room_id, anchor_uid, total=1000)
                self._rp_log(
                    "OK" if like_ok else "ERR",
                    f"房间 {room_id} 天选 {lot_id} {like_msg}")
                if like_ok:
                    await asyncio.sleep(3.0)
                    ok, msg = await self._join_anchor_lot(
                        session, room_id, lot_id,
                        anchor_uid=anchor_uid)

                    if not ok and any(
                        kw in msg for kw in (
                            "粉丝勋章等级不满足",
                            "勋章等级不满足",
                            "粉丝团等级不满足",
                            "粉丝团成员",
                            "等级不足",
                            "等级不够",
                            "等级不满足",
                            "无参与资格",
                            "参与资格不足",
                            "关注数已满",
                            "关注上限",
                            "主播黑名单",
                            "被拉黑",
                            "已在黑名单",
                        )
                    ):
                        self._fire_log(
                            "INFO",
                            f"房间 {room_id} 天选 {lot_id} "
                            f"({award_name} x{award_num}) 无法参与 · "
                            f"{msg} → 已自动跳过")
                        self._append_winner_record(
                            room_id, lot_id, False,
                            f"天选 {award_name} | 无法参与 | {msg}")
                        self._fire_stats()
                        return

            if ok:
                self.stats["anchor_joined"] += 1
                self._fire_log(
                    "OK",
                    f"房间 {room_id} 天选 {lot_id} "
                    f"({award_name} x{award_num}) · {msg}")
                if goaway_time > 0 and anchor_uid:
                    self._start_anchor_watch(
                        session, room_id, lot_id, anchor_uid,
                        local_end, award_name, award_num)
            else:
                self._fire_log(
                    "ERR",
                    f"房间 {room_id} 天选 {lot_id} "
                    f"({award_name} x{award_num}) · {msg}")
            self._fire_stats()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_err(f"处理天选异常: {e}")

    async def _activate_medal_by_like(self, session, room_id, anchor_uid,
                                        total=1000):
        if not anchor_uid:
            return False, "无主播 UID"
        sent = 0
        fail = 0
        while sent < total and fail < 3 and not self._stop_event.is_set():
            ok, msg = await self._send_likes(
                session, room_id, anchor_uid,
                total=min(100, total - sent))
            if ok:
                sent += min(100, total - sent)
                fail = 0
            else:
                fail += 1
                if "风控" in msg:
                    await asyncio.sleep(2.0)
                else:
                    await asyncio.sleep(0.5)
        if sent >= total * 0.9:
            return True, f"已点赞 {sent}/{total}"
        return False, f"仅点赞 {sent}/{total}"

    # ============================================================
    #  天选开奖蹲守
    # ============================================================
    async def _check_anchor_lot_result(self, session, room_id, lot_id):
        try:
            csrf = account.CSRF
            if not csrf:
                return False, [], 0
            base = {
                "csrf": csrf,
                "roomid": str(room_id),
                "web_location": "444.256",
            }
            signed = await _wbi_sign_async(session, base)
            headers = {
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/148.0 Safari/537.36"),
                "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Origin": "https://live.bilibili.com",
                "Referer": "https://live.bilibili.com/",
                "X-Requested-With": "mark.via",
            }
            async with session.get(
                _URL_ANCHOR_CHECK, params=signed, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            result = _robust_json_loads(
                text, "天选结果", room_id=room_id)
            if not result or result.get("code") != 0:
                return False, [], 0
            data = result.get("data") or {}
            if int(data.get("id", 0) or 0) != int(lot_id):
                return False, [], 0
            award_users = data.get("award_users") or []
            lot_status = int(data.get("lot_status", 0) or 0)
            status = int(data.get("status", 0) or 0)
            if lot_status == 2 or award_users:
                return True, award_users, status
            return False, [], status
        except asyncio.CancelledError:
            raise
        except Exception:
            return False, [], 0

    async def _watch_anchor_lot(self, session, room_id, lot_id,
                                  anchor_uid, local_end,
                                  award_name, award_num):
        while not self._stop_event.is_set():
            now = time.time()
            if now >= local_end:
                break
            remain = local_end - now
            if remain > 5.0:
                await asyncio.sleep(min(5.0, remain - 3.0))
            else:
                await asyncio.sleep(min(0.3, remain))
        if self._stop_event.is_set():
            return

        self._rp_log(f"天选 {lot_id} 到达结束时间，开始蹲守开奖")
        start = time.time()
        attempts = 0
        try:
            while not self._stop_event.is_set():
                if lot_id in self._winner_anchor_lots:
                    return
                attempts += 1
                has_result, award_users, status = \
                    await self._check_anchor_lot_result(
                        session, room_id, lot_id)
                if has_result:
                    self._rp_log(
                        f"天选 {lot_id} 已开奖 · "
                        f"第 {attempts} 次请求拿到结果")
                    self._handle_anchor_award_result(
                        room_id, lot_id, award_name, award_users)
                    return
                elapsed = time.time() - start
                # 总超时 900 秒
                if elapsed > 900.0:
                    self._rp_log(
                        f"天选 {lot_id} 彻底超时（{int(elapsed)}s），"
                        f"放弃蹲守", "WARN")
                    self._fire_stats()
                    return
                if attempts % 5 == 0:
                    try:
                        await self._ensure_in_room(
                            session, room_id, anchor_uid)
                    except Exception:
                        pass
                # 前 300 秒用 0.3s，之后 5s
                if elapsed < 300.0:
                    await asyncio.sleep(0.3)
                else:
                    await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(
                f"天选 {lot_id} 蹲守异常: {e}", "ERR")

    def _start_anchor_watch(self, session, room_id, lot_id,
                             anchor_uid, local_end,
                             award_name, award_num):
        if lot_id in self._anchor_watch_tasks and \
                not self._anchor_watch_tasks[lot_id].done():
            return

        async def _runner():
            try:
                await self._watch_anchor_lot(
                    session, room_id, lot_id, anchor_uid,
                    local_end, award_name, award_num)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        try:
            task = asyncio.create_task(_runner())
            self._anchor_watch_tasks[lot_id] = task
            task.add_done_callback(
                lambda t, lid=lot_id:
                self._anchor_watch_tasks.pop(lid, None))
        except Exception as e:
            self._rp_log(f"启动天选开奖蹲守失败: {e}", "WARN")

    # ============================================================
    #  红包开奖
    # ============================================================
    async def _check_rp_winners(self, session, lot_id):
        try:
            csrf = account.CSRF
            if not csrf:
                return None
            base = {
                "csrf": csrf,
                "lotId": str(lot_id),
                "lot_id": str(lot_id),
                "mobi_app": "android",
                "platform": "android",
                "statistics": ('{"appId":1,"version":"9.13.0",'
                               '"abtest":"","platform":3}'),
                "web_location": "444.248",
            }
            signed = await _wbi_sign_async(session, base)
            headers = _build_app_headers(
                self._app_session_id, referer=_POPULARITY_REFERER)
            async with session.get(
                _URL_RP_WINNERS, params=signed, headers=headers,
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            result = _robust_json_loads(
                text, "红包开奖", room_id=0)
            if not result or result.get("code") != 0:
                return None
            return result.get("data") or {}
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    def _parse_my_winner(self, winner_info, awards, my_uid):
        my_uid = int(my_uid)
        my_uname = _get_my_uname()
        for w in winner_info or []:
            try:
                if isinstance(w, dict):
                    w_uid = int(w.get("uid", 0) or 0)
                    w_name = (w.get("name") or w.get("uname") or "")
                    if not ((my_uid > 0 and w_uid == my_uid) or
                            (my_uname and w_name == my_uname)):
                        continue
                    return {
                        "award_name": (w.get("award_name")
                                       or w.get("gift_name")
                                       or "礼物"),
                        "award_price": int(w.get("award_price")
                                           or w.get("price") or 0),
                        "gift_num": int(w.get("gift_num")
                                        or w.get("num") or 1),
                    }
                elif isinstance(w, (list, tuple)) and len(w) >= 4:
                    w_uid = int(w[0]) if str(w[0]).isdigit() else 0
                    w_name = w[1] if isinstance(w[1], str) else ""
                    if not ((my_uid > 0 and w_uid == my_uid) or
                            (my_uname and w_name == my_uname)):
                        continue
                    award_key = str(w[3])
                    award = (awards or {}).get(award_key) or {}
                    return {
                        "award_name": (award.get("award_name")
                                       or award.get("gift_name")
                                       or "礼物"),
                        "award_price": int(award.get("award_price")
                                           or award.get("price") or 0),
                        "gift_num": 1,
                    }
            except Exception:
                continue
        return None

    def _iter_winner_line(self, w, awards):
        try:
            if isinstance(w, dict):
                name = (w.get("name")
                        or w.get("uname")
                        or str(w.get("uid", "?")))
                an = (w.get("award_name")
                      or w.get("gift_name") or "礼物")
                gn = int(w.get("gift_num")
                         or w.get("num") or 1)
                return f"{name}:{an}x{gn}"
            if isinstance(w, (list, tuple)) and len(w) >= 4:
                name = w[1] if isinstance(w[1], str) else str(w[0])
                award_key = str(w[3])
                award = (awards or {}).get(award_key) or {}
                an = (award.get("award_name")
                      or award.get("gift_name") or "礼物")
                return f"{name}:{an}x1"
        except Exception:
            pass
        return ""

    def _process_rp_winner(self, room_id, lot_id,
                            winner_info, awards, total_num, my_uid):
        if not self.try_mark_rp_lot(lot_id):
            return
        winner_lines = []
        for w in (winner_info or []):
            line = self._iter_winner_line(w, awards)
            if line:
                winner_lines.append(line)
        winners_str = (" | ".join(winner_lines)
                       if winner_lines else "(无名单)")
        found = self._parse_my_winner(winner_info, awards, my_uid)
        if not found:
            self._fire_log(
                "INFO",
                f"房间 {room_id} 红包 {lot_id} 开奖 · 未中 · "
                f"共 {total_num} 人")
            self._append_winner_record(
                room_id, lot_id, False,
                f"共{total_num}人 | {winners_str}")
            self._fire_stats()
            return
        award_name = found["award_name"]
        award_price = found["award_price"]
        gift_num = found["gift_num"]
        self.stats["won"] += 1
        self.stats["gifts"].append({
            "room_id": room_id, "lot_id": lot_id,
            "gift_name": award_name, "num": gift_num,
            "tag": "红包", "ts": time.time(),
        })
        if len(self.stats["gifts"]) > 100:
            self.stats["gifts"] = self.stats["gifts"][-100:]
        ps = f"（{award_price / 100:.2f}元）" if award_price > 0 else ""
        self._fire_log(
            "WIN",
            f"🎉 中奖！房间 {room_id} · 红包 {lot_id} · "
            f"{award_name}{ps} x{gift_num} · 共 {total_num} 人")
        self._append_winner_record(
            room_id, lot_id, True,
            f"{award_name}{ps} x{gift_num} | 全部名单: {winners_str}")

        announce_text = f"🎉恭喜我抢到红包！{award_name}"
        self._send_announce_danmu_bg(room_id, announce_text)

        anchor_uid_for_gift = self._anchor_uid_cache.get(room_id, 0)
        self._schedule_send_win_gift(
            room_id=room_id,
            anchor_uid=anchor_uid_for_gift,
            award_name=award_name,
            award_price=award_price,
            gift_num=gift_num,
            lot_id=lot_id,
            source="红包")

        self._fire_stats()
        self.push_rp_event("win_me", {
            "room_id": room_id, "lot_id": lot_id,
            "award_name": award_name,
            "award_price": award_price,
            "total_num": total_num,
        })

    async def _watch_rp_winners(self, session, room_id, lot_id,
                                  my_uid, end_time=0):
        start = time.time()
        anchor_uid = self._anchor_uid_cache.get(room_id, 0)
        await self._ensure_in_room(session, room_id, anchor_uid)
        if end_time:
            end_str = _ts_to_shanghai(end_time)
            self._rp_log(
                f"红包 {lot_id} 开始监控开奖 · 结束时间 {end_str}")

        def _try_parse_win(data):
            if not data:
                return None
            winner_info = data.get("winner_info")
            total_num = int(data.get("total_num", 0) or 0)
            award_num = int(data.get("award_num", 0) or 0)
            if winner_info or award_num > 0:
                return (winner_info or [],
                        data.get("awards") or {},
                        total_num)
            return None

        try:
            if end_time:
                while not self._stop_event.is_set():
                    now = time.time()
                    if now >= end_time:
                        break
                    data = await self._check_rp_winners(session, lot_id)
                    parsed = _try_parse_win(data)
                    if parsed:
                        winner_info, awards, total_num = parsed
                        self._rp_log(f"红包 {lot_id} 提前开奖")
                        self._process_rp_winner(
                            room_id, lot_id,
                            winner_info, awards, total_num, my_uid)
                        return
                    # 900 秒总超时
                    if now - start > 900:
                        self._rp_log(
                            f"红包 {lot_id} 监控超时", "WARN")
                        self._append_winner_record(
                            room_id, lot_id, False, "(超时未开奖)")
                        return
                    await self._ensure_in_room(
                        session, room_id, anchor_uid)
                    remain = end_time - time.time()
                    if remain <= 0:
                        break
                    if remain <= 5.0:
                        sleep_t = min(0.5, remain)
                    else:
                        sleep_t = min(5, max(0.5, remain - 5.0))
                    waited = 0.0
                    while waited < sleep_t and \
                            not self._stop_event.is_set():
                        chunk = min(0.3, sleep_t - waited)
                        await asyncio.sleep(chunk)
                        waited += chunk
                while not self._stop_event.is_set():
                    now = time.time()
                    if now >= end_time:
                        break
                    await asyncio.sleep(min(0.05, end_time - now))

            waiter_ev = asyncio.Event()
            self._pending_winner_lots[lot_id] = {
                "event": waiter_ev, "data": None}
            self._rp_log(
                f"红包 {lot_id} 到达结束时间，WS+HTTP 双通道监听中")
            retry_start = time.time()
            attempts = 0
            try:
                while not self._stop_event.is_set():
                    entry = self._pending_winner_lots.get(lot_id)
                    if entry and entry.get("data"):
                        winner_info, awards, total_num = entry["data"]
                        self._rp_log(
                            f"红包 {lot_id} 已开奖 · WS 推送")
                        self._process_rp_winner(
                            room_id, lot_id,
                            winner_info, awards, total_num, my_uid)
                        return
                    attempts += 1
                    data = await self._check_rp_winners(session, lot_id)
                    parsed = _try_parse_win(data)
                    if parsed:
                        winner_info, awards, total_num = parsed
                        self._rp_log(
                            f"红包 {lot_id} 已开奖 · "
                            f"HTTP 第 {attempts} 次")
                        self._process_rp_winner(
                            room_id, lot_id,
                            winner_info, awards, total_num, my_uid)
                        return
                    elapsed = time.time() - retry_start
                    # 双通道 30 秒超时
                    if elapsed > 30.0:
                        self._rp_log(
                            f"红包 {lot_id} 双通道超时", "WARN")
                        self._append_winner_record(
                            room_id, lot_id, False, "(双通道超时)")
                        return
                    # 总超时 900 秒
                    if time.time() - start > 900:
                        self._rp_log(
                            f"红包 {lot_id} 总超时", "WARN")
                        self._append_winner_record(
                            room_id, lot_id, False, "(总超时)")
                        return
                    await self._ensure_in_room(
                        session, room_id, anchor_uid)
                    try:
                        await asyncio.wait_for(
                            waiter_ev.wait(), timeout=0.3)
                        waiter_ev.clear()
                    except asyncio.TimeoutError:
                        pass
            finally:
                self._pending_winner_lots.pop(lot_id, None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._rp_log(f"红包 {lot_id} 监控异常: {e}", "ERR")
            self._pending_winner_lots.pop(lot_id, None)

    def _start_winner_watch(self, session, room_id, lot_id,
                             my_uid, end_time=0):
        async def _runner():
            try:
                await self._watch_rp_winners(
                    session, room_id, lot_id, my_uid, end_time)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        try:
            task = asyncio.create_task(_runner())
            self._winner_watch_tasks.add(task)
            task.add_done_callback(
                lambda t: self._winner_watch_tasks.discard(t))
        except Exception as e:
            self._rp_log(f"启动开奖监控失败: {e}", "WARN")

    async def _keep_presence(self, session, room_id, anchor_uid=0):
        try:
            await self._room_entry(
                session, room_id, anchor_uid, force=True)
            await self._send_watch_heartbeat(session, room_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    # ============================================================
    #  WebSocket
    # ============================================================
    async def _ws_listen(self, session, room_id, my_uid):
        if not build_packet or not parse_packets:
            return
        try:
            info = await self._get_danmu_info(session, room_id)
            if not info:
                return
            token = info.get("token", "")
            host_list = info.get("host_list", [])
            if not token or not host_list:
                return
            for host in host_list:
                if self._stop_event.is_set():
                    return
                try:
                    ok = await self._ws_connect(
                        session, host, room_id, my_uid, token)
                    if ok:
                        return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _get_danmu_info(self, session, room_id):
        try:
            async with session.get(
                _URL_DANMU_INFO,
                params={"id": room_id, "type": 0,
                        "web_location": "444.8"},
                headers=dict(account.HEADERS),
                cookies=account.get_cookie_dict(),
            ) as resp:
                text = await resp.text()
            data = _robust_json_loads(
                text, "弹幕服务器", room_id=room_id)
            if not data or data.get("code") != 0:
                return None
            return data.get("data") or {}
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def _ws_connect(self, session, host, room_id, my_uid, token):
        host_name = host.get("host", "")
        wss_port = host.get("wss_port", 0)
        if not host_name or not wss_port:
            return False
        url = f"wss://{host_name}:{wss_port}/sub"
        headers = {
            "User-Agent": account.HEADERS.get(
                "User-Agent", "Mozilla/5.0"),
            "Origin": "https://live.bilibili.com",
            "Cookie": getattr(account, "cookie_str", "") or "",
        }
        try:
            ws = await session.ws_connect(
                url, headers=headers,
                heartbeat=None, autoping=False,
                max_msg_size=10 * 1024 * 1024,
                timeout=aiohttp.ClientWSTimeout(ws_close=10.0))
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

        hb_task = None
        try:
            auth = {
                "uid": int(getattr(account, "UID", 0) or 0),
                "roomid": int(room_id),
                "protover": 3,
                "platform": "web",
                "type": 2,
                "key": token,
                "buvid": getattr(account, "BUVID3", "") or "",
                "support_ack": True,
                "queue_uuid": hashlib.md5(
                    str(time.time()).encode()).hexdigest()[:8],
                "scene": "",
            }
            await ws.send_bytes(build_packet(7, json.dumps(auth), 3))
            try:
                resp = await asyncio.wait_for(ws.receive(), timeout=8)
            except asyncio.TimeoutError:
                return False
            if resp.type != aiohttp.WSMsgType.BINARY:
                return False
            authed = False
            for pkt in parse_packets(resp.data):
                if pkt["op"] == 8:
                    try:
                        reply = json.loads(pkt["body"].decode("utf-8"))
                        if reply.get("code") == 0:
                            authed = True
                    except Exception:
                        pass
                    break
            if not authed:
                return False
            hb_task = asyncio.create_task(self._ws_heartbeat(ws))
            start = time.time()
            try:
                while not self._stop_event.is_set():
                    # 单次连接最长 600 秒
                    if time.time() - start > 600:
                        return False
                    try:
                        msg = await asyncio.wait_for(
                            ws.receive(), timeout=30)
                    except asyncio.TimeoutError:
                        continue
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        return False
                    if msg.type != aiohttp.WSMsgType.BINARY:
                        if msg.type in (aiohttp.WSMsgType.CLOSE,
                                         aiohttp.WSMsgType.CLOSED,
                                         aiohttp.WSMsgType.ERROR):
                            return False
                        continue
                    try:
                        packets = parse_packets(msg.data)
                    except Exception:
                        continue
                    for pkt in packets:
                        if pkt["op"] != 5:
                            continue
                        try:
                            body_str = pkt["body"].decode(
                                "utf-8", errors="ignore")
                        except Exception:
                            continue
                        for part in split_json_objects(body_str):
                            if not part.strip():
                                continue
                            try:
                                obj = json.loads(part)
                            except Exception:
                                continue
                            cmd = obj.get("cmd", "")
                            if cmd in _WINNER_CMDS:
                                self._handle_ws_winner(
                                    room_id, my_uid, obj)
                            elif cmd == _ANCHOR_LOT_START_CMD:
                                await self._handle_ws_anchor_start(
                                    session, room_id, obj)
                            elif cmd == _ANCHOR_LOT_AWARD_CMD:
                                self._handle_ws_anchor_award(
                                    room_id, my_uid, obj)
            finally:
                if hb_task is not None:
                    if not hb_task.done():
                        hb_task.cancel()
                    try:
                        await hb_task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass
        finally:
            try:
                await ws.close()
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        return False

    async def _ws_heartbeat(self, ws):
        while True:
            try:
                # 每 10 秒心跳
                await asyncio.sleep(10)
                if ws.closed:
                    return
                await ws.send_bytes(build_packet(2, "", 3))
            except asyncio.CancelledError:
                return
            except Exception:
                return

    def _handle_ws_winner(self, room_id, my_uid, obj):
        try:
            data = obj.get("data") or {}
            lot_id = int(data.get("lot_id", 0) or 0)
            if not lot_id:
                return
            winner_info = data.get("winner_info") or []
            awards = data.get("awards") or {}
            total_num = int(data.get("total_num", 0) or 0)
            entry = self._pending_winner_lots.get(lot_id)
            if entry:
                entry["data"] = (winner_info, awards, total_num)
                try:
                    entry["event"].set()
                except Exception:
                    pass
            self._process_rp_winner(
                room_id, lot_id,
                winner_info, awards, total_num, my_uid)
        except Exception as e:
            log_err(f"WS 红包开奖异常: {e}")

    async def _handle_ws_anchor_start(self, session, room_id, obj):
        if not self.anchor_enabled:
            return
        try:
            data = obj.get("data") or {}
            lot_id = data.get("lot_id", 0)
            if not lot_id:
                return
            lot_data = {
                "id": int(lot_id),
                "award_name": data.get("award_name", "礼物"),
                "award_num": int(data.get("award_num", 1) or 1),
                "ruid": int(data.get("ruid", 0) or 0),
                "require_type": int(data.get("require_type", 0) or 0),
                "require_text": data.get("require_text", ""),
                "goaway_time": int(data.get("goaway_time", 0) or 0),
                "current_time": int(data.get("current_time", 0) or 0),
            }
            await self._process_anchor_lot(session, room_id, lot_data)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _handle_ws_anchor_award(self, room_id, my_uid, obj):
        try:
            data = obj.get("data") or {}
            lot_id = int(data.get("lot_id", 0) or 0)
            if not lot_id:
                return
            award_name = data.get("award_name", "礼物")
            winners_list = (data.get("winner_list")
                            or data.get("award_users")
                            or [])
            self._handle_anchor_award_result(
                room_id, lot_id, award_name, winners_list)
        except Exception as e:
            log_err(f"WS 天选开奖异常: {e}")


red_packet_manager = RedPacketManager()