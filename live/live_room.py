"""新 async 版 LiveRoom（精简版，可单独使用）。

改动：
- 进场延迟 40s 欢迎（enter_welcome_delay）
- 灯牌语义修正（只对没戴灯牌的人请求领灯牌）
- send_msg 支持 deadline（配合 rate_limit.schedule_send_slot）
- ★ 所有文案硬上限 40 字（fit_text / pick_gift_thanks 双重保证）
"""
import asyncio
import random
import time

import aiohttp
from aiohttp import ClientWSTimeout

import account
from message import fetch_online_rank, fetch_pk_info, fetch_watched_count
from logger import log, log_err

from .pk_status import PKStatus
from .rate_limit import schedule_send_slot
from .utils import (
    ROOM_INFO_API, ANCHOR_INFO_API, DANMU_INFO_API,
    SEND_MSG_API, EMOTICON_API, ROOM_ENTRY_API,
    RANK_PAGE_SIZE,
    _ACTIVE_REFRESH_PK_INTERVAL, _ACTIVE_REFRESH_RANK_INTERVAL,
    _ACTIVE_REFRESH_WATCHED_INTERVAL,
    _PRESENCE_FAIL_THRESHOLD, _PRESENCE_INTERVAL,
    _EMOTICON_CACHE_TTL,
    _build_auth_packet, _build_heartbeat_packet, _cookie_to_dict,
    _iter_packets, _is_bot, _now, _safe_int,
)
from .templates import (
    MAX_LEN, _GIFT_POOL, _GUARD_WELCOME_POOL, _MEDAL_POOL,
    _ENTER_WELCOME_POOL, _pick_template, pick_gift_thanks, fit_text,
)


class LiveRoom:
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/124.0.0.0 Safari/537.36")

    def __init__(self, room_id, config=None):
        self.room_id = _safe_int(room_id)
        self.config = dict(config or {})

        self.uid = 0
        self.uname = ""
        self.cookie = ""
        self.csrf = ""
        self.buvid = ""

        self.session = None
        self.ws = None
        self.token = ""
        self.host_list = []

        self.room_info = {}
        self.anchor_info = {}
        self.live_status = 0
        self.title = ""
        self.anchor_name = ""
        self.anchor_uid = 0
        self.anchor_face = ""

        self.pk = PKStatus()
        self.online_rank = []
        self.watched = 0
        self.fans_count = 0

        self._emoticon_cache = {}
        self._emoticon_ts = 0.0
        self._recent_enter = {}

        self._running = False
        self._tasks = []
        self._hb_task = None
        self._ws_lock = asyncio.Lock()
        self._msg_count = 0
        self._presence_fail = 0
        self._last_presence_ts = 0.0
        self._last_rank_ts = 0.0
        self._last_pk_ts = 0.0
        self._last_watched_ts = 0.0

        self.auto_thanks = bool(self.config.get("auto_thanks", True))
        self.auto_guard = bool(self.config.get("auto_guard", True))
        self.auto_medal = bool(self.config.get("auto_medal", True))
        self.auto_enter = bool(self.config.get("auto_enter", True))
        self.enter_min_level = _safe_int(self.config.get("enter_min_level", 0))
        self.thanks_delay = float(self.config.get("thanks_delay", 1.2))

        # ★ 进场延迟欢迎
        self.enter_welcome_delay = float(
            self.config.get("enter_welcome_delay", 40.0))
        self.enter_welcome_cooldown = float(
            self.config.get("enter_welcome_cooldown", 300.0))
        self._enter_pending = {}

        # ★ 灯牌提醒全局限频
        self.medal_reminder_interval = float(
            self.config.get("medal_reminder_interval", 300.0))
        self._last_medal_reminder_ts = 0.0

    @property
    def _cookie_dict(self):
        return _cookie_to_dict(self.cookie)

    @property
    def _headers(self):
        return {
            "User-Agent": self.UA,
            "Referer": f"https://live.bilibili.com/{self.room_id}",
            "Origin": "https://live.bilibili.com",
        }

    @property
    def is_live(self):
        return self.live_status == 1

    async def _load_account(self):
        info = {}
        for getter in ("get_current", "get_account", "load", "get"):
            fn = getattr(account, getter, None)
            if not callable(fn):
                continue
            try:
                r = fn()
                if asyncio.iscoroutine(r):
                    r = await r
                if r:
                    info = r
                    break
            except Exception:
                continue
        if not isinstance(info, dict):
            info = {}

        self.uid = _safe_int(info.get("uid") or info.get("mid") or 0)
        self.uname = info.get("uname") or info.get("name") or ""
        self.cookie = info.get("cookie") or info.get("cookies") or ""
        self.csrf = (info.get("csrf") or info.get("bili_jct")
                     or self._cookie_dict.get("bili_jct", ""))
        self.buvid = (info.get("buvid") or info.get("buvid3")
                      or self._cookie_dict.get("buvid3", ""))
        log(f"[{self.room_id}] 账号: uid={self.uid} uname={self.uname}")

    async def _ensure_session(self):
        if self.session and not self.session.closed:
            return
        self.session = aiohttp.ClientSession(
            headers=self._headers,
            cookies=self._cookie_dict,
            timeout=aiohttp.ClientTimeout(total=20),
        )

    async def _get_json(self, url, params=None):
        await self._ensure_session()
        try:
            async with self.session.get(url, params=params) as resp:
                return await resp.json(content_type=None)
        except Exception as e:
            log_err(f"[{self.room_id}] GET {url} 失败: {e}")
            return None

    async def _post_json(self, url, data=None, params=None):
        await self._ensure_session()
        try:
            async with self.session.post(url, data=data, params=params) as resp:
                return await resp.json(content_type=None)
        except Exception as e:
            log_err(f"[{self.room_id}] POST {url} 失败: {e}")
            return None

    async def fetch_room_info(self):
        j = await self._get_json(ROOM_INFO_API, {"room_id": self.room_id})
        if not j or j.get("code") != 0:
            log_err(f"[{self.room_id}] 获取房间信息失败: {j}")
            return {}
        d = j.get("data") or {}
        self.room_info = d
        self.live_status = _safe_int(d.get("live_status", 0))
        self.title = d.get("title") or ""
        self.anchor_uid = _safe_int(d.get("uid", 0))
        log(f"[{self.room_id}] 房间: {self.title} live={self.live_status}")
        return d

    async def fetch_anchor_info(self):
        j = await self._get_json(ANCHOR_INFO_API, {"room_id": self.room_id})
        if not j or j.get("code") != 0:
            return {}
        d = j.get("data") or {}
        info = d.get("info") or d
        self.anchor_info = info
        self.anchor_name = info.get("uname") or self.anchor_name
        self.anchor_uid = _safe_int(info.get("uid", self.anchor_uid))
        self.anchor_face = info.get("face") or self.anchor_face
        return info

    async def fetch_danmu_info(self):
        j = await self._get_json(DANMU_INFO_API, {"id": self.room_id})
        if not j or j.get("code") != 0:
            log_err(f"[{self.room_id}] 获取弹幕服务器失败: {j}")
            return False
        d = j.get("data") or {}
        self.token = d.get("token") or ""
        hosts = d.get("host_list") or []
        self.host_list = [h.get("host") for h in hosts if h.get("host")]
        if not self.host_list:
            self.host_list = ["broadcastlv.chat.bilibili.com"]
        log(f"[{self.room_id}] 弹幕服务器: {self.host_list[:2]}")
        return True

    async def start(self):
        if self._running:
            return
        self._running = True
        await self._load_account()
        await self.fetch_room_info()
        await self.fetch_anchor_info()
        await self.fetch_danmu_info()
        self._tasks = [
            asyncio.create_task(self._main_loop(),
                                name=f"live-{self.room_id}-main"),
            asyncio.create_task(self._refresh_loop(),
                                name=f"live-{self.room_id}-refresh"),
        ]
        log(f"[{self.room_id}] 已启动")

    async def stop(self):
        self._running = False
        for t in list(self._enter_pending.values()):
            t.cancel()
        self._enter_pending.clear()
        for t in self._tasks:
            t.cancel()
        self._tasks = []
        await self._close_ws()
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None
        log(f"[{self.room_id}] 已停止")

    async def _close_ws(self):
        if self._hb_task:
            self._hb_task.cancel()
            self._hb_task = None
        async with self._ws_lock:
            if self.ws and not self.ws.closed:
                try:
                    await self.ws.close()
                except Exception:
                    pass
            self.ws = None

    async def _main_loop(self):
        backoff = 1.0
        while self._running:
            try:
                await self._connect()
                backoff = 1.0
                await self._recv_loop()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log_err(f"[{self.room_id}] 连接异常: {e}")
            finally:
                await self._close_ws()
            if not self._running:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _connect(self):
        await self._ensure_session()
        if not self.host_list:
            await self.fetch_danmu_info()
        host = random.choice(self.host_list)
        url = f"wss://{host}/sub"
        async with self._ws_lock:
            self.ws = await self.session.ws_connect(
                url,
                timeout=ClientWSTimeout(ws_close=5.0),
                heartbeat=None, autoping=False, max_msg_size=0,
            )
            await self.ws.send_bytes(
                _build_auth_packet(self.room_id, self.uid, self.buvid,
                                   self.token))
        log(f"[{self.room_id}] WS 已连接 {url}")
        if self._hb_task:
            self._hb_task.cancel()
        self._hb_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self):
        try:
            while self._running and self.ws and not self.ws.closed:
                await asyncio.sleep(30)
                if not self.ws or self.ws.closed:
                    break
                try:
                    await self.ws.send_bytes(_build_heartbeat_packet())
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    async def _recv_loop(self):
        ws = self.ws
        if not ws:
            return
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                self._on_binary(msg.data)
            elif msg.type in (aiohttp.WSMsgType.CLOSE,
                              aiohttp.WSMsgType.CLOSED,
                              aiohttp.WSMsgType.ERROR):
                break

    def _on_binary(self, raw):
        for cmd, data in _iter_packets(raw):
            self._msg_count += 1
            try:
                self._dispatch(cmd, data)
            except Exception as e:
                log_err(f"[{self.room_id}] 分发 {cmd} 异常: {e}")

    def _dispatch(self, cmd, data):
        c = cmd or ""
        if c.startswith("DANMU_MSG"):
            self._on_danmaku(data)
        elif c == "SEND_GIFT":
            self._on_gift(data)
        elif c == "SEND_GIFT_V2":
            self._on_gift(data)
        elif c == "GUARD_BUY":
            self._on_guard(data)
        elif c == "INTERACT_WORD":
            self._on_interact(data)
        elif c in ("PK_BATTLE_START_NEW", "PK_BATTLE_PROCESS_NEW",
                   "PK_BATTLE_PROCESS", "PK_BATTLE_END"):
            self._on_pk(c, data)
        elif c == "ONLINE_RANK_V2":
            self._on_online_rank(data)
        elif c == "WATCHED_CHANGE":
            self._on_watched(data)

    def _on_danmaku(self, data):
        try:
            if isinstance(data, dict):
                info = data.get("info") or []
                if len(info) > 1 and isinstance(info[1], str):
                    log(f"[{self.room_id}] 弹幕: {info[1]}")
        except Exception:
            pass

    def _on_gift(self, data):
        if not self.auto_thanks:
            return
        try:
            gift = (data.get("data") or data)
            uname = gift.get("uname") or ""
            gift_name = (gift.get("giftName") or gift.get("gift_name")
                         or "礼物")
            uid = _safe_int(gift.get("uid", 0))
            num = _safe_int(gift.get("num", 1)) or 1
            if not uname or _is_bot(uname):
                return
            if uid and self.uid and uid == self.uid:
                return
            text = pick_gift_thanks(uname, gift_name, num, max_len=MAX_LEN)
            asyncio.create_task(
                self.send_msg(text, reply_mid=uid, priority=True))
        except Exception as e:
            log_err(f"[{self.room_id}] 礼物处理异常: {e}")

    def _on_guard(self, data):
        if not self.auto_guard:
            return
        try:
            d = (data.get("data") or data)
            uname = d.get("username") or d.get("uname") or ""
            uid = _safe_int(d.get("uid", 0))
            level = _safe_int(d.get("guard_level", 3))
            role = {1: "总督", 2: "提督", 3: "舰长"}.get(level, "舰长")
            if not uname or _is_bot(uname):
                return
            text = fit_text(
                _pick_template(_GUARD_WELCOME_POOL, role=role), MAX_LEN)
            asyncio.create_task(
                self.send_msg(text, reply_mid=uid, priority=True))
        except Exception as e:
            log_err(f"[{self.room_id}] 上舰处理异常: {e}")

    def _on_interact(self, data):
        try:
            d = (data.get("data") or data)
            uname = (d.get("uname")
                     or (d.get("uinfo") or {}).get("uname") or "")
            uid = _safe_int(d.get("uid", 0))
            msg_type = _safe_int(d.get("msg_type", 0))
            if not uname or _is_bot(uname):
                return
            if uid and self.uid and uid == self.uid:
                return
            if msg_type != 1:
                return

            fans_medal = d.get("fans_medal") or {}
            medal_level = _safe_int(
                (fans_medal or {}).get("medal_level", 0)
                if isinstance(fans_medal, dict) else 0)
            if medal_level <= 0:
                medal_level = _safe_int(d.get("medal_level", 0))

            # 1) 进场欢迎：延迟 40s 后发
            if self.auto_enter:
                self._schedule_enter_welcome(uid, uname)

            # 2) 灯牌提醒：只对没戴灯牌的人，且全局限频
            if self.auto_medal and medal_level <= 0:
                now = _now()
                if now - self._last_medal_reminder_ts >= \
                        self.medal_reminder_interval:
                    self._last_medal_reminder_ts = now
                    text = fit_text(_pick_template(_MEDAL_POOL), MAX_LEN)
                    asyncio.create_task(
                        self.send_msg(text, reply_mid=0, priority=False))
        except Exception as e:
            log_err(f"[{self.room_id}] 互动处理异常: {e}")

    def _schedule_enter_welcome(self, uid, uname):
        """进场即调度；40s 后 _do_enter_welcome 里再判冷却。"""
        key = str(uid) if uid else f"n:{uname}"
        if key in self._enter_pending:
            return
        if _now() - self._recent_enter.get(key, 0) < \
                self.enter_welcome_cooldown:
            return
        task = asyncio.create_task(
            self._do_enter_welcome(key, uid, uname),
            name=f"live-{self.room_id}-welcome-{key}")
        self._enter_pending[key] = task
        task.add_done_callback(
            lambda _t, k=key: self._enter_pending.pop(k, None))

    async def _do_enter_welcome(self, key, uid, uname):
        try:
            await asyncio.sleep(self.enter_welcome_delay)
            if not self._running:
                return
            now = _now()
            if now - self._recent_enter.get(key, 0) < \
                    self.enter_welcome_cooldown:
                return
            self._recent_enter[key] = now
            if len(self._recent_enter) > 1000:
                self._recent_enter = {
                    k: v for k, v in self._recent_enter.items()
                    if now - v < self.enter_welcome_cooldown}
            text = fit_text(
                _pick_template(_ENTER_WELCOME_POOL, uname=uname), MAX_LEN)
            await self.send_msg(text, reply_mid=uid, priority=False)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log_err(f"[{self.room_id}] 进场欢迎异常: {e}")

    def _on_pk(self, cmd, data):
        try:
            d = (data.get("data") or data) if isinstance(data, dict) else {}
            if cmd == "PK_BATTLE_START_NEW":
                self.pk.start(
                    pk_id=_safe_int(d.get("pk_id", 0)),
                    my_name=self.anchor_name,
                    oppo_name=d.get("opponent_name", "对手"),
                    my_uid=self.anchor_uid,
                    my_room_id=self.room_id,
                )
            elif cmd in ("PK_BATTLE_PROCESS_NEW", "PK_BATTLE_PROCESS"):
                self.pk.update_from_dict(d)
            elif cmd == "PK_BATTLE_END":
                self.pk.end()
        except Exception as e:
            log_err(f"[{self.room_id}] PK 处理异常: {e}")

    def _on_online_rank(self, data):
        try:
            d = (data.get("data") or data) or {}
            items = d.get("online_list") or d.get("item") or d.get("rank_list")
            if items:
                self.online_rank = items
        except Exception:
            pass

    def _on_watched(self, data):
        try:
            d = (data.get("data") or data) or {}
            self.watched = _safe_int(d.get("num", self.watched))
        except Exception:
            pass

    async def send_msg(self, msg, reply_mid=0, priority=False,
                       color=16777215, mode=1, fontsize=25, deadline=None):
        """发送弹幕。deadline: time.time() 绝对时间戳。★ 硬上限 40 字。"""
        msg = fit_text(msg, MAX_LEN)
        if not msg:
            return False
        if not self.csrf:
            log_err(f"[{self.room_id}] 缺少 csrf，无法发送")
            return False
        wait, ok = schedule_send_slot(deadline=deadline, priority=priority)
        if not ok:
            log_err(f"[{self.room_id}] 超过 deadline，放弃发送: {msg}")
            return False
        if wait > 0:
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise
        data = {
            "color": str(color), "fontsize": str(fontsize),
            "mode": str(mode), "msg": msg,
            "rnd": str(int(time.time())),
            "roomid": str(self.room_id),
            "csrf": self.csrf, "csrf_token": self.csrf,
        }
        if reply_mid:
            data["reply_mid"] = str(reply_mid)
            data["reply_uname"] = ""
        j = await self._post_json(SEND_MSG_API, data=data)
        ok = bool(j and j.get("code") == 0)
        if ok:
            log(f"[{self.room_id}] 发送成功: {msg}")
        else:
            log_err(f"[{self.room_id}] 发送失败({msg}): {j}")
        return ok

    async def send_danmu(self, msg, reply_mid=0, priority=False,
                         deadline=None):
        return await self.send_msg(msg, reply_mid=reply_mid,
                                   priority=priority, deadline=deadline)

    async def _refresh_loop(self):
        try:
            while self._running:
                await asyncio.sleep(2)
                if not self._running:
                    break
                now = _now()
                if now - self._last_watched_ts >= \
                        _ACTIVE_REFRESH_WATCHED_INTERVAL:
                    self._last_watched_ts = now
                    await self._refresh_watched()
                if now - self._last_rank_ts >= _ACTIVE_REFRESH_RANK_INTERVAL:
                    self._last_rank_ts = now
                    await self._refresh_rank()
                if now - self._last_pk_ts >= _ACTIVE_REFRESH_PK_INTERVAL:
                    self._last_pk_ts = now
                    await self._refresh_pk()
                if now - self._last_presence_ts >= _PRESENCE_INTERVAL:
                    self._last_presence_ts = now
                    await self._refresh_presence()
                if now - self._emoticon_ts >= _EMOTICON_CACHE_TTL:
                    self._emoticon_ts = now
                    await self._refresh_emoticons()
        except asyncio.CancelledError:
            pass

    async def _refresh_rank(self):
        try:
            r = await fetch_online_rank(
                room_id=self.room_id, ruid=self.anchor_uid or 0,
                page=1, page_size=RANK_PAGE_SIZE)
            items = r[0] if isinstance(r, tuple) else r
            if items:
                self.online_rank = list(items)
        except Exception as e:
            log_err(f"[{self.room_id}] 刷新在线榜失败: {e}")

    async def _refresh_pk(self):
        try:
            info = await fetch_pk_info(room_id=self.room_id)
            if info:
                self.pk.update_from_dict(info)
        except Exception as e:
            log_err(f"[{self.room_id}] 刷新 PK 失败: {e}")

    async def _refresh_watched(self):
        try:
            r = await fetch_watched_count(self.room_id)
            n = r[0] if isinstance(r, tuple) else r
            if n is not None:
                self.watched = _safe_int(n)
        except Exception as e:
            log_err(f"[{self.room_id}] 刷新观看数失败: {e}")

    async def _refresh_presence(self):
        try:
            j = await self._get_json(ROOM_ENTRY_API, {
                "room_id": self.room_id, "platform": "web"})
            if j and j.get("code") == 0:
                self._presence_fail = 0
            else:
                self._presence_fail += 1
        except Exception:
            self._presence_fail += 1
        if self._presence_fail >= _PRESENCE_FAIL_THRESHOLD:
            log_err(f"[{self.room_id}] 在线心跳连续失败 "
                    f"{self._presence_fail} 次")
            self._presence_fail = 0

    async def _refresh_emoticons(self):
        j = await self._get_json(EMOTICON_API, {
            "business": "reply", "room_id": self.room_id})
        if not j or j.get("code") != 0:
            return
        self._emoticon_cache = j.get("data") or {}

    def snapshot(self):
        return {
            "room_id": self.room_id, "title": self.title,
            "anchor_name": self.anchor_name,
            "live_status": self.live_status, "watched": self.watched,
            "pk": self.pk.to_dict(),
            "online_rank": list(self.online_rank),
            "msg_count": self._msg_count,
        }
