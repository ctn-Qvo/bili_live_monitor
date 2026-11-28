"""BiliLive：B 站直播间监听、自动弹幕、PK 对手播报、AI 上下文（最终版）。

修复要点（本次）：
- 关键 Bug：_AUTO_EXCLUDE_UNAMES / _AUTO_BOT_PATTERNS 若未定义会抛 NameError，
  导致 _is_excluded_user 每次调用静默崩溃，所有礼物感谢/进场欢迎/上舰欢迎
  全部失效。本版本用 try/except 保护，未定义时视为空集，绝不抛异常。
- _auto_ready 失败原因每分钟打一次日志，不再只在状态变化时打。
- _auto_scan_body 入口打 [AUTO_SCAN_RECV]，每条可识别事件打 [AUTO_DISPATCH]。
- 各 _maybe_* 关键节点全部 show=True，控制台能直接看到。
- update_room_info_loop 启动立即查询一次直播状态。
- 新增 _auto_allow_offline（未开播也能发，测试用）。
"""
import asyncio
import base64 as _b64
import hashlib
import json
import random
import struct as _struct
import threading
import time
from collections import deque

import aiohttp
from aiohttp import ClientWSTimeout

import account
from wbi import wbi_signer
from pb import (build_packet, parse_packets, extract_rank_items_from_json,
                _safe_int, split_json_objects, tree_to_json, decode_pb_safe)
from message import (
    handle_message, parse_one, _medal_prefix,
    fetch_online_rank, fetch_pk_info, fetch_universal_info,
    fetch_watched_count,
    _extract_medal_from_json, _find_medal_in_tree,
    _pb_str, _pb_int, _is_valid_name, _parse_gift_v2_pb,
)
from logger import log, log_err, pb_write, ws_write
from live_recorder import recorder_manager

from . import rate_limit
from .pk_status import PKStatus
from .utils import (
    ROOM_INFO_API, ANCHOR_INFO_API, DANMU_INFO_API, HISTORY_DANMU_API,
    SEND_MSG_API, EMOTICON_API, ROOM_ENTRY_API, GUARD_RANK_API,
    ROOM_EXT_INFO_API,
    RANK_CACHE_TTL, RANK_PAGE_SIZE,
    _ACTIVE_REFRESH_PK_INTERVAL, _ACTIVE_REFRESH_RANK_INTERVAL,
    _ACTIVE_REFRESH_WATCHED_INTERVAL,
    _PRESENCE_FAIL_THRESHOLD, _PRESENCE_INTERVAL,
    _EMOTICON_CACHE_TTL, _AI_CONTEXT_DANMU_N,
    _build_auth_packet, _cookie_to_dict, _fmt_count,
    _is_bot, _item_has_medal, _has_medal_in_data,
)
from .templates import (
    _GIFT_POOL, _GUARD_POOL, _GUARD_WELCOME_POOL,
    _MEDAL_POOL, _ENTER_WELCOME_POOL,
)


# ============================================================
# ★ 关键修复：确保这两个常量存在，避免 NameError 静默崩溃
# ============================================================
try:
    _AUTO_EXCLUDE_UNAMES = set(_AUTO_EXCLUDE_UNAMES)
except NameError:
    _AUTO_EXCLUDE_UNAMES = set()

try:
    _AUTO_BOT_PATTERNS = tuple(_AUTO_BOT_PATTERNS)
except NameError:
    _AUTO_BOT_PATTERNS = ()


def _has_auto_exclude_self():
    """兼容旧代码可能存在但未定义的辅助。"""
    try:
        return bool(_AUTO_EXCLUDE_SELF)  # type: ignore[name-defined]
    except Exception:
        return False


class BiliLive:
    def __init__(self, room_id):
        self.room_id = room_id
        self.ws = None
        self.session = None
        self.protover = 3
        self.running = True
        self.shutdown_event = asyncio.Event()
        self.heartbeat_task = None
        self.room_info_task = None
        self.active_pull_task = None
        self.account_task = None
        self.presence_task = None
        self.print_fn = None
        self.reconnect_count = 0
        self.danmu_count = 0
        self.gift_count = 0
        self.sc_count = 0
        self.ui = None
        self.anchor_uid = 0
        self.anchor_name = ""
        self.last_rank_sig = None
        self.loop = None
        self.relogin_event = asyncio.Event()
        self.packet_count = 0
        self.byte_count = 0
        self.ws_seq = 0
        self.session_id = 0
        self.rank_cache = {}
        self.pk = PKStatus()
        self.pk_last_action = None
        self.pk_last_data = None
        self.real_room_id = 0
        self._last_live_status = 0
        self._emoticon_cache = []
        self._emoticon_cache_time = 0.0

        self.recorder = recorder_manager.get_recorder(
            room_id,
            anchor_name_getter=lambda: getattr(self, "anchor_name", ""))

        self._auto_enabled = True
        self._auto_activity_threshold = 3000
        self._online_count = 0
        self._watched_count = 0
        self._auto_min_interval = 20.0
        self._last_auto_danmu_ts = 0.0

        # AI 回复门禁（默认关闭，避免 AI 回复未开时所有自动互动静默失效）
        self._auto_require_ai_enabled = False
        self._auto_require_ai_targets = False

        # ★ 新增：测试开关
        # _auto_allow_offline=True 时即使未开播也允许发弹幕（仅测试用）
        self._auto_allow_offline = False
        # _auto_debug_verbose=True 时所有检查都打日志
        self._auto_debug_verbose = True

        # 礼物
        self._gift_thank_cooldown = 120
        self._gift_thanked = {}
        self._gift_flush_delay = 25.0
        self._pending_gifts = {}

        self._guard_remind_interval = 3600
        self._last_guard_remind_ts = 0.0
        self._guard_welcome_enabled = True
        self._guard_welcome_cooldown = 120
        self._guard_welcomed = {}

        # 进场欢迎
        self._enter_welcome_enabled = True
        self._enter_welcome_cooldown = 7200
        self._enter_welcome_room_min_interval = 20.0
        self._enter_welcome_global_min_interval = 300.0
        self._enter_welcomed = {}
        self._last_enter_welcome_ts = 0.0
        self._enter_welcome_delay = 40.0
        self._enter_welcome_require_rank = True
        self._enter_pending = {}

        # 灯牌
        self._medal_request_cooldown = 3600
        self._medal_requested = {}
        self._medal_enter_delay = 60.0
        self._medal_max_wait = 180.0
        self._medal_send_min_interval = 120.0
        self._medal_global_min_interval = 90.0
        self._medal_pending_max = 15
        self._medal_pending = {}
        self._last_medal_send_ts = 0.0
        self._medal_check_online_on_fail = True

        self._auto_exclude_self = _has_auto_exclude_self()
        self._last_auto_ready_log_ts = 0.0
        self._last_auto_scan_log_ts = 0.0
        self._last_auto_ready_fail_reason = None

        # PK 对手信息
        self._oppo_info_enabled = True
        self._oppo_info_cooldown = 180.0
        self._oppo_info_room_dedup_ttl = 1800.0
        self._oppo_info_require_auto_ready = True
        self._last_oppo_info_pk_id = 0
        self._last_oppo_info_ts = 0.0
        self._oppo_info_sent_rooms = {}

        self._auto_task = None
        self._background_tasks = set()

        self._recent_danmu = deque(maxlen=_AI_CONTEXT_DANMU_N)
        self._recent_danmu_lock = threading.Lock()

    def set_ui(self, ui):
        self.ui = ui

    def set_print_fn(self, fn):
        self.print_fn = fn

    def get_real_room_id(self):
        return self.real_room_id or self.room_id

    def is_live(self):
        return self._last_live_status == 1

    def request_relogin(self):
        try:
            self.relogin_event.set()
            if self.ws and self.loop:
                asyncio.run_coroutine_threadsafe(self.ws.close(), self.loop)
        except Exception:
            pass

    # ============================================================
    # 诊断辅助
    # ============================================================
    def _dbg(self, msg, show=True):
        """诊断日志：_auto_debug_verbose=True 时打。"""
        if not self._auto_debug_verbose:
            return
        try:
            log(msg, "AUTO", show=show, room_id=self.room_id)
        except Exception:
            pass

    # ============================================================
    # 跨线程安全 spawn
    # ============================================================
    def _spawn(self, coro):
        if coro is None:
            return None
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            try:
                task = running.create_task(coro)
            except Exception as e:
                try:
                    coro.close()
                except Exception:
                    pass
                log_err(f"_spawn create_task 失败: {e}", room_id=self.room_id)
                return None
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return task
        main_loop = getattr(self, "loop", None)
        if main_loop is None or main_loop.is_closed() or not main_loop.is_running():
            try:
                coro.close()
            except Exception:
                pass
            log_err(f"_spawn 无可用事件循环，丢弃 "
                    f"{getattr(coro, '__qualname__', coro)}",
                    room_id=self.room_id)
            return None
        try:
            future = asyncio.run_coroutine_threadsafe(coro, main_loop)
        except Exception as e:
            try:
                coro.close()
            except Exception:
                pass
            log_err(f"_spawn run_coroutine_threadsafe 失败: {e}",
                    room_id=self.room_id)
            return None

        def _done(f):
            try:
                f.result()
            except Exception as e:
                log_err(f"_spawn 后台协程异常: {e}", room_id=self.room_id)
        future.add_done_callback(_done)
        return future

    # ============================================================
    # AI 门禁
    # ============================================================
    def _auto_ready(self):
        now = time.time()

        if not self._auto_enabled:
            self._record_ready_fail(now, "自动弹幕总开关已关闭")
            return False

        if not self._auto_allow_offline and self._last_live_status != 1:
            _st = {0: "未开播", 1: "直播中", 2: "轮播"}.get(
                self._last_live_status,
                f"未知({self._last_live_status})")
            self._record_ready_fail(
                now, f"主播当前不在直播中（{_st}）")
            return False

        if not account.has_login():
            self._record_ready_fail(
                now,
                f"未登录 (SESSDATA={bool(account.SESSDATA)} "
                f"UID={account.UID} CSRF={bool(account.CSRF)})")
            return False

        if getattr(self, "_auto_require_ai_enabled", False):
            try:
                from ai_reply import load_config as _load_ai_cfg
                ai_cfg = _load_ai_cfg()
            except Exception as e:
                self._record_ready_fail(
                    now, f"ai_reply 配置读取失败: {e}")
                return False
            if not ai_cfg.get("enabled"):
                self._record_ready_fail(
                    now, "AI 回复未开启（ai_reply.enabled=False）")
                return False
            if getattr(self, "_auto_require_ai_targets", False):
                targets = ai_cfg.get("target_rooms") or []
                if targets:
                    try:
                        if int(self.room_id) not in [int(r) for r in targets]:
                            self._record_ready_fail(
                                now,
                                f"房间 {self.room_id} 不在 "
                                f"AI 回复 target_rooms 中")
                            return False
                    except Exception:
                        return False

        self._last_auto_ready_fail_reason = None
        return True

    def _record_ready_fail(self, now, reason):
        """每分钟或状态变化时打一次失败原因。"""
        if (self._last_auto_ready_fail_reason != reason
                or now - self._last_auto_ready_log_ts >= 60.0):
            self._last_auto_ready_fail_reason = reason
            self._last_auto_ready_log_ts = now
            log(f"[AUTO_READY_FAIL] {reason}，自动弹幕跳过",
                "AUTO", show=True, room_id=self.room_id)

    def _is_excluded_user(self, uname):
        """★ 关键修复：所有检查都有 try/except 保护，
        未定义常量、未定义属性都不会再抛异常。"""
        if not uname:
            self._dbg(f"[EXCLUDE] uname 为空", show=False)
            return True

        try:
            if uname in _AUTO_EXCLUDE_UNAMES:
                self._dbg(f"[EXCLUDE] uname={uname} 在 _AUTO_EXCLUDE_UNAMES",
                          show=False)
                return True
        except NameError:
            pass
        except Exception as e:
            log_err(f"_is_excluded_user 检查 EXCLUDE 异常: {e}",
                    room_id=self.room_id)

        try:
            low = uname.lower()
            for p in _AUTO_BOT_PATTERNS:
                if p and p in low:
                    self._dbg(f"[EXCLUDE] uname={uname} 命中模式 {p!r}",
                              show=False)
                    return True
        except NameError:
            pass
        except Exception as e:
            log_err(f"_is_excluded_user 检查 BOT_PATTERNS 异常: {e}",
                    room_id=self.room_id)

        if self._auto_exclude_self:
            try:
                info = getattr(account, "account_info", None) or {}
                my_uname = (info.get("uname") or "").strip()
                if my_uname and uname == my_uname:
                    self._dbg(
                        f"[EXCLUDE] uname={uname} == 自己的账号",
                        show=False)
                    return True
            except Exception:
                pass

        return False

    async def _send_auto_danmu(self, text, tag="", reply_mid=0,
                               priority=False, force=False, max_len=20,
                               deadline=None):
        if not self._auto_ready():
            return False
        if not text:
            return False
        if len(text) > max_len:
            text = text[:max_len]
        now = time.time()
        if not force and now - self._last_auto_danmu_ts < self._auto_min_interval:
            self._dbg(
                f"[SEND_SKIP] tag={tag} 全局间隔未到 "
                f"({now - self._last_auto_danmu_ts:.1f}s)",
                show=False)
            return False
        try:
            ok = await self.send_danmu(text, reply_mid=reply_mid,
                                       priority=priority, deadline=deadline)
            if not ok:
                return False
            self._last_auto_danmu_ts = time.time()
            log(f"[自动{tag}] {text}" if tag else f"[自动] {text}",
                "AUTO", show=True, room_id=self.room_id)
            return True
        except Exception as e:
            log_err(f"自动弹幕发送失败: {e}", room_id=self.room_id)
            return False

    async def _send_welcome_danmu(self, text, reply_mid=0):
        if not text:
            return False
        if not account.has_login():
            log("[WELCOME_SEND] 未登录，跳过", "AUTO",
                show=True, room_id=self.room_id)
            return False
        if not self._auto_allow_offline and self._last_live_status != 1:
            log("[WELCOME_SEND] 主播不在直播中，跳过", "AUTO",
                show=True, room_id=self.room_id)
            return False
        now = time.time()
        gap = now - self._last_auto_danmu_ts
        if gap < self._auto_min_interval:
            log(f"[WELCOME_SEND] 全局自动间隔未到 "
                f"({gap:.1f}s < {self._auto_min_interval}s)，丢弃",
                "AUTO", show=True, room_id=self.room_id)
            return False
        try:
            ok = await self.send_danmu(text, reply_mid=reply_mid,
                                       priority=False)
            if ok:
                self._last_auto_danmu_ts = time.time()
                return True
        except Exception as e:
            log_err(f"进场欢迎发送失败: {e}", room_id=self.room_id)
        return False

    # ============================================================
    # INTERACT_WORD_V2 pb 解析
    # ============================================================
    @staticmethod
    def _extract_interact_v2(pb_b64):
        out = {"uid": 0, "uname": "", "msg_type": 1, "has_medal": False}
        if not pb_b64:
            return out
        try:
            tree = decode_pb_safe(_b64.b64decode(pb_b64))
        except Exception:
            return out
        if not isinstance(tree, dict):
            return out

        def _fields(t, n):
            for k in (n, str(n), f"field_{n}"):
                v = t.get(k)
                if v is not None:
                    return v if isinstance(v, list) else [v]
            return []

        def _to_int(it):
            if isinstance(it, bool):
                return 0
            if isinstance(it, int):
                return it
            if isinstance(it, str):
                try:
                    return int(it)
                except Exception:
                    return 0
            if isinstance(it, dict):
                for k in ("varint", "int", "uint"):
                    v = it.get(k)
                    if isinstance(v, int):
                        return v
                    if isinstance(v, str):
                        try:
                            return int(v)
                        except Exception:
                            pass
            return 0

        def _to_str(it):
            if isinstance(it, str):
                return it
            if isinstance(it, dict):
                for k in ("string", "bytes"):
                    v = it.get(k)
                    if isinstance(v, str):
                        return v
            return ""

        def _gi(t, n):
            for it in _fields(t, n):
                v = _to_int(it)
                if v:
                    return v
            return 0

        def _gs(t, n):
            for it in _fields(t, n):
                v = _to_str(it)
                if v:
                    return v
            return ""

        out["uid"] = _gi(tree, 1)
        out["uname"] = _gs(tree, 2)
        mt = _gi(tree, 5)
        if 0 <= mt <= 10:
            out["msg_type"] = mt
        try:
            medal = _find_medal_in_tree(tree) or {}
            if medal.get("medal_name"):
                out["has_medal"] = True
        except Exception:
            pass
        return out

    # ============================================================
    # 礼物感谢
    # ============================================================
    async def _thank_gift_core(self, uname, gift_name, num, price):
        if not uname:
            self._dbg("[GIFT_SKIP] uname 为空", show=False)
            return
        if not self._auto_ready():
            self._dbg(
                f"[GIFT_SKIP] uname={uname} _auto_ready=False "
                f"({self._last_auto_ready_fail_reason})",
                show=False)
            return
        if self._is_excluded_user(uname):
            self._dbg(
                f"[GIFT_SKIP] uname={uname} 命中排除规则",
                show=False)
            return

        gift_name = (gift_name or "礼物").strip() or "礼物"
        key = (uname, gift_name)
        entry = self._pending_gifts.get(key)
        if entry is None:
            entry = {"count": 0, "big": False, "task": None}
            self._pending_gifts[key] = entry
        entry["count"] += (num or 1)
        if (price or 0) * (num or 1) >= 10000:
            entry["big"] = True
        old = entry.get("task")
        if old and not old.done():
            old.cancel()
        try:
            entry["task"] = asyncio.create_task(
                self._flush_gift_thank_after(key, self._gift_flush_delay))
        except Exception as e:
            log_err(f"创建礼物感谢任务失败: {e}", room_id=self.room_id)
        log(f"[GIFT_BUFFER] uname={uname} gift={gift_name} +{num} "
            f"total={entry['count']}", "AUTO", show=True,
            room_id=self.room_id)

    async def _flush_gift_thank_after(self, key, delay):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self.shutdown_event.is_set():
            return
        entry = self._pending_gifts.pop(key, None)
        if not entry:
            return
        uname, gift_name = key
        count = entry.get("count", 0)
        if count <= 0:
            return
        now = time.time()
        is_big = entry.get("big", False)
        if not is_big:
            last = self._gift_thanked.get(uname, 0)
            left = self._gift_thank_cooldown - (now - last)
            if left > 0:
                entry["task"] = asyncio.create_task(
                    self._flush_gift_thank_after(key, left))
                self._pending_gifts[key] = entry
                self._dbg(
                    f"[GIFT_DEFER] uname={uname} 冷却剩余 {left:.0f}s",
                    show=False)
                return
        gift_desc = f"{gift_name} x{count}" if count > 1 else gift_name
        template = _GIFT_POOL.pick()
        try:
            text = template.format(uname=uname, gift=gift_desc, num=count)
        except Exception:
            text = f"感谢{uname}的{gift_desc}~"
        if len(text) > 20:
            text = f"{uname}老板大气！"[:20]
        ok = await self._send_auto_danmu(text, tag="礼物")
        if ok:
            self._gift_thanked[uname] = time.time()
            log(f"[GIFT_FLUSH] uname={uname} gift={gift_name} count={count}",
                "AUTO", show=True, room_id=self.room_id)

    async def _maybe_thank_gift(self, d):
        if not isinstance(d, dict):
            return
        await self._thank_gift_core(
            d.get("uname") or "",
            d.get("giftName") or d.get("gift_name") or "",
            _safe_int(d.get("num", 1)) or 1,
            _safe_int(d.get("price", 0)) or 0)

    async def _maybe_thank_gift_v2(self, d):
        if not isinstance(d, dict):
            return
        pb_b64 = d.get("pb", "") or ""
        if not pb_b64:
            self._dbg("[GIFT_V2_SKIP] pb 为空", show=False)
            return
        try:
            info = _parse_gift_v2_pb(pb_b64)
        except Exception as e:
            log_err(f"SEND_GIFT_V2 pb 解析失败: {e}", room_id=self.room_id)
            return
        await self._thank_gift_core(
            info.get("uname") or "",
            info.get("gift_name") or "",
            info.get("num", 1) or 1,
            info.get("price", 0) or 0)

    # ============================================================
    # 上舰欢迎
    # ============================================================
    @staticmethod
    def _extract_guard_info(d):
        if not isinstance(d, dict):
            return None
        uid = _safe_int(d.get("uid", 0))
        uname = (d.get("username") or d.get("uname") or "").strip()
        role = (d.get("role_name") or d.get("gift_name") or "").strip()
        gl = _safe_int(d.get("guard_level", 0))
        if not role and gl:
            role = {1: "总督", 2: "提督", 3: "舰长"}.get(gl, "舰长")
        num = _safe_int(d.get("num", 1)) or 1
        if not uname:
            ui = d.get("user_info") or {}
            if isinstance(ui, dict):
                uname = (ui.get("uname") or "").strip()
                if not uid:
                    uid = _safe_int(ui.get("uid", 0))
        if not uname:
            return None
        if not role:
            role = "舰长"
        return uid, uname, role, num

    async def _maybe_welcome_guard(self, d, cmd=""):
        if not self._guard_welcome_enabled or not isinstance(d, dict):
            return
        info = self._extract_guard_info(d)
        if not info:
            self._dbg(f"[GUARD_SKIP] cmd={cmd} 无法解析上舰信息",
                      show=False)
            return
        uid, uname, role, num = info
        if self._is_excluded_user(uname):
            self._dbg(f"[GUARD_SKIP] uname={uname} 命中排除规则",
                      show=False)
            return
        now = time.time()
        key = (uid or uname, role)
        if now - self._guard_welcomed.get(key, 0) < self._guard_welcome_cooldown:
            self._dbg(f"[GUARD_SKIP] uname={uname} 冷却中", show=False)
            return
        self._guard_welcomed[key] = now
        if len(self._guard_welcomed) > 200:
            cutoff = now - 600
            for k in [k for k, t in self._guard_welcomed.items() if t < cutoff]:
                self._guard_welcomed.pop(k, None)
        template = _GUARD_WELCOME_POOL.pick()
        try:
            text = template.format(role=role)
        except Exception:
            text = f"欢迎上{role}！"
        if len(text) > 40:
            text = f"欢迎上{role}！"[:40]
        ok = await self._send_auto_danmu(
            text, tag="舰长欢迎", reply_mid=uid,
            priority=True, force=True, max_len=40)
        if ok:
            log(f"[GUARD_WELCOME] cmd={cmd} uid={uid} uname={uname} "
                f"role={role} num={num} text={text!r}",
                "AUTO", show=True, room_id=self.room_id)

    # ============================================================
    # 进场欢迎
    # ============================================================
    async def _maybe_welcome_enter(self, d, cmd):
        if not self._enter_welcome_enabled:
            return
        if not account.has_login():
            self._dbg("[WELCOME_SKIP] 未登录", show=False)
            return
        if not self._auto_allow_offline and self._last_live_status != 1:
            self._dbg("[WELCOME_SKIP] 主播不在直播中", show=False)
            return
        if not isinstance(d, dict):
            return

        uname = ""
        uid = 0
        msg_type = 1

        if cmd == "INTERACT_WORD":
            msg_type = _safe_int(d.get("msg_type", 1))
            uname = (d.get("uname")
                     or (d.get("uinfo", {}) or {})
                     .get("base", {}).get("name", "") or "")
            uid = (_safe_int(d.get("uid", 0))
                   or _safe_int((d.get("uinfo") or {}).get("uid", 0))
                   or _safe_int(((d.get("uinfo") or {}).get("base") or {})
                                .get("uid", 0)))
        elif cmd == "INTERACT_WORD_V2":
            info = self._extract_interact_v2(d.get("pb", "") or "")
            uid = info["uid"]
            uname = info["uname"]
            msg_type = info["msg_type"]
            if not uname:
                uname = d.get("uname", "") or ""
            if not uid:
                uid = _safe_int(d.get("uid", 0))
        else:
            return

        if msg_type not in (0, 1):
            self._dbg(
                f"[WELCOME_SKIP] cmd={cmd} uname={uname} "
                f"msg_type={msg_type} 不是进入事件",
                show=False)
            return
        if not uname:
            self._dbg(f"[WELCOME_SKIP] cmd={cmd} uname 为空", show=False)
            return
        if self._is_excluded_user(uname):
            self._dbg(
                f"[WELCOME_SKIP] uname={uname} 命中排除规则",
                show=False)
            return
        if uname in self._enter_pending:
            return

        now = time.time()
        left = self._enter_welcome_cooldown - \
            (now - self._enter_welcomed.get(uname, 0))
        if left > 0:
            self._dbg(
                f"[WELCOME_SKIP] uname={uname} 同人冷却 {left:.0f}s",
                show=False)
            return

        task = self._spawn(self._do_enter_welcome(uname, uid))
        if task is not None:
            self._enter_pending[uname] = task
            log(f"[WELCOME_SCHED] cmd={cmd} uid={uid} uname={uname} "
                f"将在 {self._enter_welcome_delay:.0f}s 后检查高能榜 "
                f"(require_rank={self._enter_welcome_require_rank})",
                "AUTO", show=True, room_id=self.room_id)
        else:
            log(f"[WELCOME_SCHED] cmd={cmd} uname={uname} 调度失败",
                "AUTO", show=True, room_id=self.room_id)

    async def _check_user_in_rank(self, uid, uname=""):
        if not uid and not uname:
            return None
        if not self.anchor_uid:
            log("[WELCOME_CHECK] 主播 UID 未就绪，跳过检查",
                "AUTO", show=True, room_id=self.room_id)
            return None
        rid = self.real_room_id or self.room_id
        try:
            items, _total, _tips = await fetch_online_rank(
                room_id=rid, ruid=self.anchor_uid,
                page=1, page_size=RANK_PAGE_SIZE,
                cookie_str=self._get_cookie_str())
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"[WELCOME_CHECK] 高能榜查询异常 uid={uid} "
                f"uname={uname}: {e}", "AUTO", show=True,
                room_id=self.room_id)
            return None
        if items is None:
            return None
        for it in items:
            if not isinstance(it, dict):
                continue
            it_uid = _safe_int(it.get("uid", 0))
            it_uname = (it.get("uname") or "").strip()
            if uid and it_uid and it_uid == uid:
                return True
            if uname and it_uname and it_uname == uname:
                return True
        return False

    async def _do_enter_welcome(self, uname, uid):
        try:
            try:
                await asyncio.sleep(self._enter_welcome_delay)
            except asyncio.CancelledError:
                return
            if self.shutdown_event.is_set():
                return

            log(f"[WELCOME_WAKE] uname={uname} uid={uid} 延迟结束，"
                f"开始检查", "AUTO", show=True, room_id=self.room_id)

            if self._enter_welcome_require_rank:
                in_rank = await self._check_user_in_rank(uid, uname)
                if in_rank is False:
                    log(f"[WELCOME_SKIP] uname={uname} uid={uid} "
                        f"{self._enter_welcome_delay:.0f}s 后已不在高能榜，跳过",
                        "AUTO", show=True, room_id=self.room_id)
                    return
                if in_rank is None:
                    log(f"[WELCOME_CHECK] uname={uname} uid={uid} "
                        f"查询失败/不可用，保守放行",
                        "AUTO", show=True, room_id=self.room_id)
                else:
                    log(f"[WELCOME_CHECK] uname={uname} uid={uid} 在高能榜，放行",
                        "AUTO", show=True, room_id=self.room_id)
            else:
                log(f"[WELCOME_CHECK] uname={uname} uid={uid} "
                    f"高能榜检查已关闭，直接放行",
                    "AUTO", show=True, room_id=self.room_id)

            now = time.time()

            left = self._enter_welcome_cooldown - \
                (now - self._enter_welcomed.get(uname, 0))
            if left > 0:
                log(f"[WELCOME_SKIP] uname={uname} 同人冷却剩余 {left:.0f}s",
                    "AUTO", show=True, room_id=self.room_id)
                return

            gap = now - self._last_enter_welcome_ts
            if gap < self._enter_welcome_room_min_interval:
                log(f"[WELCOME_SKIP] uname={uname} 房间级间隔未到 "
                    f"({gap:.1f}s < {self._enter_welcome_room_min_interval}s)",
                    "AUTO", show=True, room_id=self.room_id)
                return

            acquired_ts = rate_limit.try_acquire_enter_slot(
                self._enter_welcome_global_min_interval)
            if acquired_ts is None:
                log(f"[WELCOME_SKIP] uname={uname} 全局限流",
                    "AUTO", show=True, room_id=self.room_id)
                return

            template = _ENTER_WELCOME_POOL.pick()
            try:
                text = template.format()
            except Exception:
                text = "欢迎来到直播间~"
            if len(text) > 40:
                text = text[:40]

            ok = await self._send_welcome_danmu(text, reply_mid=uid)
            if ok:
                self._last_enter_welcome_ts = time.time()
                self._enter_welcomed[uname] = time.time()
                if len(self._enter_welcomed) > 500:
                    cutoff = time.time() - 3600
                    for k in [k for k, t in self._enter_welcomed.items()
                              if t < cutoff]:
                        self._enter_welcomed.pop(k, None)
                log(f"[WELCOME_SENT] ✓ uid={uid} uname={uname} "
                    f"text={text!r}", "AUTO", show=True, room_id=self.room_id)
            else:
                rate_limit.release_enter_slot(acquired_ts)
                log(f"[WELCOME_FAIL] ✗ uid={uid} uname={uname} "
                    f"发送失败", "AUTO", show=True, room_id=self.room_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log_err(f"进场欢迎异常: {e}", room_id=self.room_id)
        finally:
            self._enter_pending.pop(uname, None)

    # ============================================================
    # 灯牌
    # ============================================================
    def _should_request_medal(self, uname):
        if not uname or self._is_excluded_user(uname):
            return False
        now = time.time()
        return now - self._medal_requested.get(uname, 0) >= \
            self._medal_request_cooldown

    def _build_medal_text(self, uname, uid=0):
        text = _MEDAL_POOL.pick()
        return text[:40] if len(text) > 40 else text

    async def _check_user_online_and_medal(self, uid, uname=""):
        if not uid and not uname:
            return None
        if not self.anchor_uid:
            return None
        rid = self.real_room_id or self.room_id
        try:
            items, _total, _tips = await fetch_online_rank(
                room_id=rid, ruid=self.anchor_uid,
                page=1, page_size=RANK_PAGE_SIZE,
                cookie_str=self._get_cookie_str())
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"[MEDAL_CHECK] 查询在线榜失败 uid={uid} uname={uname}: {e}",
                "AUTO", show=False, room_id=self.room_id)
            return None
        if not items:
            return None
        for item in items:
            if not isinstance(item, dict):
                continue
            it_uid = _safe_int(item.get("uid", 0))
            it_uname = (item.get("uname") or "").strip()
            if (uid and it_uid and it_uid == uid) or \
               (uname and it_uname and it_uname == uname):
                return (True, _item_has_medal(item))
        return (False, False)

    async def _maybe_request_medal_interact(self, d, cmd):
        if not isinstance(d, dict):
            return
        if not self._auto_ready():
            return
        uname = ""
        uid = 0
        has_medal = False
        msg_type = 1
        if cmd == "INTERACT_WORD":
            msg_type = _safe_int(d.get("msg_type", 1))
            uname = (d.get("uname")
                     or (d.get("uinfo", {}) or {})
                     .get("base", {}).get("name", "") or "")
            uid = (_safe_int(d.get("uid", 0))
                   or _safe_int((d.get("uinfo") or {}).get("uid", 0)))
            has_medal = _has_medal_in_data(d)
        elif cmd == "INTERACT_WORD_V2":
            info = self._extract_interact_v2(d.get("pb", "") or "")
            uid = info["uid"]
            uname = info["uname"]
            msg_type = info["msg_type"]
            has_medal = info["has_medal"]
            if not has_medal:
                has_medal = _has_medal_in_data(d)
            if not uname:
                uname = d.get("uname", "") or ""
            if not uid:
                uid = _safe_int(d.get("uid", 0))
        else:
            return
        if msg_type != 1:
            return
        if has_medal or not uname:
            return
        if not self._should_request_medal(uname):
            return
        if uid in self._medal_pending:
            return
        if len(self._medal_pending) >= self._medal_pending_max:
            return
        task = asyncio.create_task(self._delayed_medal_request(uid, uname))
        self._medal_pending[uid] = {
            "uname": uname, "uid": uid,
            "enter_ts": time.time(), "task": task,
        }
        log(f"[MEDAL_SCHED] uid={uid} uname={uname} "
            f"{self._medal_enter_delay:.0f}s 后检查",
            "AUTO", show=True, room_id=self.room_id)

    async def _delayed_medal_request(self, uid, uname):
        try:
            await asyncio.sleep(self._medal_enter_delay)
        except asyncio.CancelledError:
            self._medal_pending.pop(uid, None)
            return
        entry = self._medal_pending.get(uid)
        if not entry or self.shutdown_event.is_set():
            self._medal_pending.pop(uid, None)
            return
        if time.time() - entry["enter_ts"] >= self._medal_max_wait:
            self._medal_pending.pop(uid, None)
            return
        if not self._should_request_medal(uname):
            self._medal_pending.pop(uid, None)
            return
        check = await self._check_user_online_and_medal(uid, uname)
        if check is None:
            if not self._medal_check_online_on_fail:
                self._medal_pending.pop(uid, None)
                return
        else:
            in_rank, has_medal = check
            if not in_rank or has_medal:
                self._medal_pending.pop(uid, None)
                return
        now = time.time()
        wait_local = max(0.0, self._last_medal_send_ts
                         + self._medal_send_min_interval - now)
        wait_global = max(0.0, rate_limit.get_medal_global_ts()
                          + self._medal_global_min_interval - now)
        wait_auto = max(0.0, self._last_auto_danmu_ts
                        + self._auto_min_interval - now)
        wait = max(wait_local, wait_global, wait_auto)
        if wait > 0:
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                self._medal_pending.pop(uid, None)
                return
            if self.shutdown_event.is_set():
                self._medal_pending.pop(uid, None)
                return
            if time.time() - entry["enter_ts"] >= self._medal_max_wait:
                self._medal_pending.pop(uid, None)
                return
        text = self._build_medal_text(uname, uid)
        deadline = entry["enter_ts"] + self._medal_max_wait
        ok = await self._send_auto_danmu(
            text, tag="灯牌", reply_mid=uid,
            priority=True, force=True, max_len=40, deadline=deadline)
        self._medal_pending.pop(uid, None)
        if ok:
            self._last_medal_send_ts = time.time()
            rate_limit.set_medal_global_ts(time.time())
            self._medal_requested[uname] = time.time()

    # ============================================================
    # 上舰提醒 + 主循环
    # ============================================================
    async def _check_guard_reminder(self):
        if not self._auto_ready():
            return
        if not rate_limit.try_acquire_guard_slot(
                self._guard_remind_interval, self.room_id):
            return
        text = _GUARD_POOL.pick()
        ok = await self._send_auto_danmu(text, tag="上舰")
        if not ok:
            rate_limit.release_guard_slot(self.room_id)

    async def _auto_danmu_loop(self):
        try:
            await asyncio.wait_for(self.shutdown_event.wait(), timeout=45)
            return
        except asyncio.TimeoutError:
            pass

        last_state_log_ts = 0.0
        last_state_signature = None

        while not self.shutdown_event.is_set():
            try:
                now = time.time()
                ready = self._auto_ready()
                if ready:
                    sig = ("READY",)
                    state_text = "AUTO_STATE 就绪"
                else:
                    sig = ("NOT_READY",
                           self._last_auto_ready_fail_reason or "")
                    state_text = (
                        "AUTO_STATE 未就绪: "
                        f"{self._last_auto_ready_fail_reason or '未知原因'}")
                if sig != last_state_signature or \
                        now - last_state_log_ts >= 300.0:
                    last_state_signature = sig
                    last_state_log_ts = now
                    log(
                        f"[{state_text}] "
                        f"live_status={self._last_live_status} "
                        f"auto_enabled={self._auto_enabled} "
                        f"login={account.has_login()} "
                        f"allow_offline={self._auto_allow_offline} "
                        f"enter_welcome={self._enter_welcome_enabled} "
                        f"guard_welcome={self._guard_welcome_enabled} "
                        f"ai_required={self._auto_require_ai_enabled}",
                        "AUTO", show=True, room_id=self.room_id,
                    )
            except Exception as e:
                log_err(f"自动弹幕状态诊断异常: {e}", room_id=self.room_id)

            try:
                await self._check_guard_reminder()
            except Exception as e:
                log_err(f"上舰提醒异常: {e}", room_id=self.room_id)

            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=30)
                break
            except asyncio.TimeoutError:
                pass

    async def _auto_scan_body(self, body):
        if not self._auto_enabled:
            return
        try:
            text = body.decode("utf-8")
        except Exception:
            return
        idx = text.find('{')
        if 0 < idx < 16:
            text = text[idx:]

        # 先看看这一帧里到底有没有可识别的 cmd
        # 无论是否有可识别的，只要有 auto 相关 cmd 就 record
        seen = {"SEND_GIFT": 0, "SEND_GIFT_V2": 0,
                "INTERACT_WORD": 0, "INTERACT_WORD_V2": 0,
                "GUARD_BUY": 0, "USER_TOAST_MSG": 0}
        handled = 0

        for part in split_json_objects(text):
            if not part.strip():
                continue
            try:
                obj = json.loads(part)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            cmd = obj.get("cmd", "") or ""
            if not cmd:
                continue
            # 提取 uname 用于诊断（不影响后续逻辑）
            try:
                data = obj.get("data") or {}
                preview_uname = (data.get("uname")
                                 or (data.get("uinfo") or {})
                                 .get("base", {}).get("name", "")
                                 or "")
            except Exception:
                preview_uname = ""

            try:
                if cmd == "SEND_GIFT":
                    seen["SEND_GIFT"] += 1
                    self._dbg(
                        f"[AUTO_DISPATCH] cmd=SEND_GIFT uname={preview_uname}",
                        show=False)
                    await self._maybe_thank_gift(data)
                    handled += 1
                elif cmd == "SEND_GIFT_V2":
                    seen["SEND_GIFT_V2"] += 1
                    self._dbg(
                        f"[AUTO_DISPATCH] cmd=SEND_GIFT_V2",
                        show=False)
                    await self._maybe_thank_gift_v2(data)
                    handled += 1
                elif cmd == "INTERACT_WORD":
                    seen["INTERACT_WORD"] += 1
                    self._dbg(
                        f"[AUTO_DISPATCH] cmd=INTERACT_WORD "
                        f"uname={preview_uname}",
                        show=False)
                    await self._maybe_request_medal_interact(
                        data, "INTERACT_WORD")
                    await self._maybe_welcome_enter(
                        data, "INTERACT_WORD")
                    handled += 1
                elif cmd == "INTERACT_WORD_V2":
                    seen["INTERACT_WORD_V2"] += 1
                    self._dbg(
                        f"[AUTO_DISPATCH] cmd=INTERACT_WORD_V2",
                        show=False)
                    await self._maybe_request_medal_interact(
                        data, "INTERACT_WORD_V2")
                    await self._maybe_welcome_enter(
                        data, "INTERACT_WORD_V2")
                    handled += 1
                elif cmd in ("GUARD_BUY", "USER_TOAST_MSG"):
                    seen[cmd] += 1
                    self._dbg(
                        f"[AUTO_DISPATCH] cmd={cmd}",
                        show=False)
                    await self._maybe_welcome_guard(data, cmd)
                    handled += 1
            except Exception as e:
                log(f"自动弹幕处理异常 {cmd}: {e}", "AUTO",
                    show=True, room_id=self.room_id)

        if handled:
            log(
                f"[AUTO_SCAN] 收到事件 gift={seen['SEND_GIFT']}/"
                f"{seen['SEND_GIFT_V2']} "
                f"interact={seen['INTERACT_WORD']}/"
                f"{seen['INTERACT_WORD_V2']} "
                f"guard={seen['GUARD_BUY']}/{seen['USER_TOAST_MSG']} "
                f"ready={self._auto_ready()}",
                "AUTO", show=True, room_id=self.room_id,
            )

    # ============================================================
    # 强制测试（用户可以手动触发一次验证发弹幕流程）
    # ============================================================
    async def _auto_force_test(self):
        """测试模式：绕过所有门禁发一次弹幕，验证发送链路。"""
        try:
            text = "测试弹幕 强制发送"
            ok = await self.send_danmu(text, reply_mid=0, priority=True)
            log(f"[FORCE_TEST] {'成功' if ok else '失败'} text={text!r}",
                "AUTO", show=True, room_id=self.room_id)
            return ok
        except Exception as e:
            log_err(f"[FORCE_TEST] 异常: {e}", room_id=self.room_id)
            return False

    # ============================================================
    # PK 对手信息
    # ============================================================
    async def _fetch_oppo_stats(self, room_id, fallback_name=""):
        if self.session is None or self.session.closed:
            return None
        res = {"uname": fallback_name or "", "uid": 0,
               "attention": 0, "guard": 0, "fans_club": 0}
        try:
            async with self.session.get(
                    ROOM_EXT_INFO_API, params={"room_id": room_id},
                    headers=account.HEADERS, timeout=6) as resp:
                data = await resp.json()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"获取对手扩展信息失败 room={room_id}: {e}",
                "PK", show=False, room_id=self.room_id)
            return None
        if data.get("code") != 0:
            return None
        d = data.get("data") or {}
        room_info = d.get("room_info") or {}
        anchor_info = d.get("anchor_info") or {}
        base_info = anchor_info.get("base_info") or {}
        relation_info = anchor_info.get("relation_info") or {}
        medal_info = anchor_info.get("medal_info") or {}
        guard_info = d.get("guard_info") or {}
        res["uid"] = _safe_int(room_info.get("uid", 0))
        res["uname"] = base_info.get("uname") or fallback_name or ""
        res["attention"] = _safe_int(relation_info.get("attention", 0))
        res["fans_club"] = _safe_int(medal_info.get("fansclub", 0))
        res["guard"] = _safe_int(guard_info.get("count", 0))
        if res["guard"] == 0 and res["uid"]:
            try:
                async with self.session.get(
                        GUARD_RANK_API,
                        params={"ruid": res["uid"], "roomid": room_id, "page": 1},
                        headers=account.HEADERS, timeout=6) as resp:
                    gd = await resp.json()
                    if gd.get("code") == 0:
                        info = (gd.get("data") or {}).get("info") or {}
                        res["guard"] = _safe_int(info.get("num", 0))
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        return res

    async def _send_oppo_info(self, room_id, fallback_name=""):
        if not self._oppo_info_enabled:
            return
        if self._oppo_info_require_auto_ready and not self._auto_ready():
            return
        if not account.has_login():
            return
        stats = await self._fetch_oppo_stats(room_id, fallback_name)
        if not stats:
            return
        name = (stats.get("uname") or fallback_name
                or f"房间{room_id}").strip()
        compact = (f"对手:{name} 粉丝:{_fmt_count(stats['attention'])} "
                   f"舰长:{_fmt_count(stats['guard'])} "
                   f"粉丝团:{_fmt_count(stats['fans_club'])}")
        if len(compact) <= 40:
            ok = await self._send_auto_danmu(
                compact, tag="PK对手", priority=True, force=True, max_len=40)
            if ok:
                log(f"[PK_OPPO_INFO] name={name} compact",
                    "PK", show=False, room_id=self.room_id)
            return
        line1 = (f"对手:{name[:20]} 粉丝:"
                 f"{_fmt_count(stats['attention'])}")[:40]
        line2 = (f"舰长:{_fmt_count(stats['guard'])} "
                 f"粉丝团:{_fmt_count(stats['fans_club'])}")[:40]
        for t in (line1, line2):
            if not await self._send_auto_danmu(
                    t, tag="PK对手", priority=True, force=True, max_len=40):
                break

    def _maybe_send_oppo_info(self):
        if not self._oppo_info_enabled or not self.pk.active:
            return
        rid = _safe_int(self.pk.oppo_room_id)
        if rid <= 0:
            return
        now = time.time()
        pk_id = self.pk.pk_id or 0
        if self._oppo_info_room_dedup_ttl > 0:
            if now - self._oppo_info_sent_rooms.get(rid, 0) < \
                    self._oppo_info_room_dedup_ttl:
                return
        if now - self._last_oppo_info_ts < self._oppo_info_cooldown:
            return
        if pk_id and pk_id == self._last_oppo_info_pk_id:
            return
        if pk_id:
            self._last_oppo_info_pk_id = pk_id
        self._last_oppo_info_ts = now
        self._oppo_info_sent_rooms[rid] = now
        if self._oppo_info_room_dedup_ttl > 0:
            cutoff = now - self._oppo_info_room_dedup_ttl * 2
            for r in [k for k, t in self._oppo_info_sent_rooms.items()
                      if t < cutoff]:
                self._oppo_info_sent_rooms.pop(r, None)
        self._spawn(self._send_oppo_info(rid, self.pk.oppo_name))

    # ============================================================
    # PK 回调
    # ============================================================
    def pk_callback(self, action, data):
        self.pk_last_action = action
        self.pk_last_data = data
        data = data or {}
        new_pk_id = _safe_int(data.get("pk_id", 0))
        if (action == "update" and not new_pk_id
                and self.pk.active and self.pk.pk_id):
            has_hint = bool(data.get("oppo_room_id") or data.get("oppo_uid")
                            or data.get("oppo_name")
                            or data.get("session_id") or data.get("members"))
            if not has_hint:
                self.pk.end()
                self._push_pk_ui()
                return
            return
        members = data.get("members")
        if members:
            self.pk.update_members(members, data.get("session_id", ""),
                                   self.real_room_id or self.room_id)
        if action in ("start", "update", "pre") and self.pk.active:
            old = self.pk.pk_id
            if new_pk_id and old and new_pk_id != old:
                self.pk.end()
        if action == "pre":
            oppo_name = data.get("oppo_name", "")
            self.pk.start(
                pk_id=new_pk_id, oppo_name=oppo_name or "对手",
                oppo_uid=data.get("oppo_uid", 0),
                oppo_room_id=data.get("oppo_room_id", 0),
                oppo_face=data.get("oppo_face", ""))
            self._push_pk_ui()
            if self.print_fn and self.pk.should_output("pre", oppo_name):
                self._spawn(self.print_fn(
                    f"[PK准备] 对手: {oppo_name}", "red"))
            self._maybe_send_oppo_info()
        elif action == "start":
            if not self.pk.active:
                self.pk.start(
                    pk_id=new_pk_id,
                    my_name=data.get("my_name", ""),
                    oppo_name=data.get("oppo_name", ""),
                    my_uid=data.get("my_uid", 0),
                    my_room_id=data.get("my_room_id", 0),
                    my_face=data.get("my_face", ""),
                    my_votes=data.get("my_votes", 0),
                    oppo_uid=data.get("oppo_uid", 0),
                    oppo_room_id=data.get("oppo_room_id", 0),
                    oppo_face=data.get("oppo_face", ""),
                    oppo_votes=data.get("oppo_votes", 0))
            else:
                self.pk.update_from_dict(data)
            self._push_pk_ui()
            self._maybe_send_oppo_info()
        elif action == "update":
            if not self.pk.active:
                self.pk.start(
                    pk_id=new_pk_id,
                    my_name=data.get("my_name", ""),
                    oppo_name=data.get("oppo_name", ""),
                    my_uid=data.get("my_uid", 0),
                    my_room_id=data.get("my_room_id", 0),
                    my_face=data.get("my_face", ""),
                    oppo_uid=data.get("oppo_uid", 0),
                    oppo_room_id=data.get("oppo_room_id", 0),
                    oppo_face=data.get("oppo_face", ""))
            self.pk.update_from_dict(data)
            self._push_pk_ui()
            self._maybe_send_oppo_info()
        elif action == "settle":
            self._push_pk_ui()
        elif action == "end":
            self.pk.end()
            self._push_pk_ui()

    def _push_pk_ui(self):
        if not self.ui:
            return
        try:
            self.ui.update_pk(self.room_id, self.pk.to_dict())
        except Exception:
            pass

    def replay_pk(self):
        if not self.pk_last_action:
            return
        action, data = self.pk_last_action, self.pk_last_data

        def _run():
            try:
                self.pk_callback(action, data)
            except Exception as e:
                log_err(f"重放 PK 异常: {e}", room_id=self.room_id)
        main_loop = getattr(self, "loop", None)
        if main_loop is None or main_loop.is_closed() or not main_loop.is_running():
            _run()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is main_loop:
            _run()
        else:
            try:
                main_loop.call_soon_threadsafe(_run)
            except Exception as e:
                log_err(f"重放 PK 调度失败: {e}", room_id=self.room_id)

    # ============================================================
    # AI 上下文
    # ============================================================
    def record_danmu(self, uname, text, uid=0):
        uname = (uname or "").strip()
        text = (text or "").strip()
        if not text:
            return
        if uname and _is_bot(uname):
            return
        item = {"uid": _safe_int(uid), "uname": uname or "匿名",
                "text": text, "ts": time.time()}
        with self._recent_danmu_lock:
            self._recent_danmu.append(item)

    def get_recent_danmu(self, n=_AI_CONTEXT_DANMU_N):
        with self._recent_danmu_lock:
            items = list(self._recent_danmu)
        if n and n < len(items):
            items = items[-n:]
        return items

    def format_recent_danmu_for_ai(self, n=_AI_CONTEXT_DANMU_N):
        items = self.get_recent_danmu(n)
        return "\n".join(f"{it['uname']}: {it['text']}" for it in items)

    def _record_danmu_from_body(self, body):
        try:
            text = body.decode("utf-8", errors="ignore")
        except Exception:
            return
        idx = text.find('{')
        if 0 < idx < 16:
            text = text[idx:]
        for part in split_json_objects(text):
            if not part.strip():
                continue
            try:
                obj = json.loads(part)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            cmd = obj.get("cmd", "") or ""
            if not cmd.startswith("DANMU_MSG"):
                continue
            info = ((obj.get("info") or [])
                    if isinstance(obj.get("info"), list)
                    else (obj.get("data") or {}).get("info") or [])
            if not isinstance(info, list) or len(info) < 2:
                continue
            msg = info[1] if isinstance(info[1], str) else ""
            uname = ""
            uid = 0
            if len(info) > 2 and isinstance(info[2], list):
                if len(info[2]) > 0:
                    uid = _safe_int(info[2][0])
                if len(info[2]) > 1 and isinstance(info[2][1], str):
                    uname = info[2][1]
            self.record_danmu(uname, msg, uid)

    # ============================================================
    # WebSocket 日志（与原版一致，略）
    # ============================================================
    def _ws_next_seq(self):
        self.ws_seq += 1
        return self.ws_seq

    def _decode_body(self, body, op):
        result = {"body_raw": _b64.b64encode(body).decode("ascii")
                  if body else "", "body_len": len(body)}
        if not body:
            result["body_type"] = "empty"
            result["body"] = None
            return result
        if op == 3 and len(body) >= 4:
            result["body_type"] = "int"
            result["body"] = _struct.unpack_from(">I", body, 0)[0]
            return result
        try:
            text = body.decode("utf-8")
        except Exception:
            result["body_type"] = "binary"
            result["body"] = None
            return result
        stripped = text.strip()
        try:
            result["body_type"] = "json"
            result["body"] = json.loads(stripped)
            return result
        except Exception:
            pass
        try:
            objs = split_json_objects(text)
            if objs:
                parsed = []
                for o in objs:
                    try:
                        parsed.append(json.loads(o))
                    except Exception:
                        parsed.append(o)
                result["body_type"] = "json" if len(parsed) == 1 else "json-multi"
                result["body"] = parsed[0] if len(parsed) == 1 else parsed
                return result
        except Exception:
            pass
        result["body_type"] = "text"
        result["body"] = text
        return result

    def _parsed_lines(self, body_value):
        objs = body_value if isinstance(body_value, list) else [body_value]
        lines = []
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            try:
                r = parse_one(obj, silent=True, room_id=self.room_id,
                              pk_callback=None)
            except Exception:
                continue
            out = r.get("output") or ""
            if out:
                lines.append(out)
        return lines

    def _ws_make_records(self, direction, data, base_tag, note=""):
        records = []
        try:
            packets = parse_packets(data)
        except Exception:
            packets = []
        for pkt in packets:
            pb_write({
                "dir": direction, "tag": base_tag, "op": pkt["op"],
                "protover": pkt["proto_ver"],
                "header_len": pkt.get("header_len", 0),
                "total_len": pkt.get("total_len", 0),
                "body_len": len(pkt["body"]),
                "body_base64": (_b64.b64encode(pkt["body"]).decode("ascii")
                                if pkt["body"] else ""),
            }, room_id=self.room_id)
            rec = {"seq": self._ws_next_seq(), "dir": direction,
                   "tag": base_tag, "op": pkt["op"],
                   "protover": pkt["proto_ver"],
                   "header_len": pkt.get("header_len", 0),
                   "total_len": pkt.get("total_len", 0)}
            decoded = self._decode_body(pkt["body"], pkt["op"])
            rec.update(decoded)
            if decoded.get("body_type") in ("json", "json-multi") and \
                    decoded.get("body") is not None:
                parsed = self._parsed_lines(decoded["body"])
                if parsed:
                    rec["parsed"] = parsed
            if note:
                rec["note"] = note
            records.append(rec)
        if not records:
            records.append({
                "seq": self._ws_next_seq(), "dir": direction,
                "tag": base_tag, "op": -1, "protover": -1,
                "body_len": len(data),
                "body_raw": (_b64.b64encode(data).decode("ascii")
                             if data else ""),
                "body_type": "unparsed", "body": None,
                "note": (note + " " if note else "") + "parse_failed",
            })
        return records

    def _ws_log_records(self, direction, data, base_tag, note=""):
        for rec in self._ws_make_records(direction, data, base_tag, note):
            ws_write(rec, room_id=self.room_id)

    async def _ws_send(self, data, tag="WS_OUT", note=""):
        if not self.ws:
            raise Exception("ws 未连接")
        self._ws_log_records("out", data, tag, note)
        await self.ws.send_bytes(data)

    def _ws_record_in(self, data, tag="WS_IN", note=""):
        self._ws_log_records("in", data, tag, note)

    # ============================================================
    # 排名合并
    # ============================================================
    @staticmethod
    def _is_empty(v):
        return v in (None, "", "?", 0, "0")

    def _merge_rank_list(self, new_list):
        now = time.time()
        seen = set()
        for item in new_list:
            uid = item.get("uid", 0)
            if not uid:
                continue
            seen.add(uid)
            old = self.rank_cache.get(uid, {})
            merged = dict(old)
            for k, v in item.items():
                if k in ("score", "_last_seen"):
                    continue
                if self._is_empty(v) and not self._is_empty(old.get(k)):
                    continue
                merged[k] = v
            merged["score"] = max(item.get("score", 0) or 0,
                                   old.get("score", 0) or 0)
            merged["uid"] = uid
            merged["_last_seen"] = now
            self.rank_cache[uid] = merged
        expired = [uid for uid, it in self.rank_cache.items()
                   if uid not in seen
                   and now - it.get("_last_seen", now) > 30]
        for uid in expired:
            self.rank_cache.pop(uid, None)
        merged_list = sorted(self.rank_cache.values(),
                             key=lambda x: x.get("score", 0), reverse=True)
        return [{k: v for k, v in it.items() if k != "_last_seen"}
                for it in merged_list]

    def status_callback(self, key, value):
        try:
            if key == "rank_list":
                self._online_count = len(value) if value else 0
            elif key == "rank":
                v = _safe_int(value)
                if v > 0:
                    self._online_count = max(self._online_count, v)
            elif key == "watched":
                self._watched_count = _safe_int(value)
        except Exception:
            pass
        if not self.ui:
            return
        if key == "danmu_add":
            self.danmu_count += value
            self.ui.update_status(self.room_id, "弹幕", self.danmu_count)
        elif key == "gift_add":
            self.gift_count += value
            self.ui.update_status(self.room_id, "礼物", self.gift_count)
        elif key == "sc_add":
            self.sc_count += value
            self.ui.update_status(self.room_id, "SC", self.sc_count)
        elif key == "rank_list":
            merged = self._merge_rank_list(value)
            sig = tuple((r.get("uid"), r.get("score")) for r in merged)
            self.ui.update_status(self.room_id, "在线", len(merged))
            if sig != self.last_rank_sig:
                self.last_rank_sig = sig
                self.ui.update_rank_list(self.room_id, merged)
        else:
            self.ui.update_status(self.room_id, key, value)

    # ============================================================
    # 网络
    # ============================================================
    async def init_session(self):
        if self.session is None:
            self.session = aiohttp.ClientSession()

    @staticmethod
    def _get_cookie_str():
        try:
            return getattr(account, "cookie_str", "") or ""
        except Exception:
            return ""

    async def update_account_loop(self):
        last = None
        while not self.shutdown_event.is_set():
            try:
                from auth import fetch_account_info
                info = await fetch_account_info()
                if self.ui:
                    self.ui.update_account(info)
                st = (info.get("is_login"), info.get("uname", ""))
                if st != last:
                    last = st
                    if info.get("is_login"):
                        log(f"当前账号: {info.get('uname')} "
                            f"(UID={info.get('mid')})", "ACCT")
                        data = account.load_accounts()
                        mid = str(info.get("mid"))
                        if mid not in data["accounts"]:
                            account.add_or_update_account(
                                account.get_cookie_dict(), info)
                    else:
                        log("当前未登录", "ACCT")
            except Exception as e:
                log(f"账号刷新失败: {e}", "WARN", show=False)
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=300)
                break
            except asyncio.TimeoutError:
                pass

    async def fetch_room_info(self):
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(
                        f"{ROOM_INFO_API}?room_id={self.room_id}",
                        headers=account.HEADERS, timeout=10) as resp:
                    data = await resp.json()
                    if data.get("code") == 0:
                        return data.get("data", {})
        except Exception:
            pass
        return {}

    async def fetch_anchor_info(self):
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(
                        f"{ANCHOR_INFO_API}?roomid={self.room_id}",
                        headers=account.HEADERS, timeout=10) as resp:
                    data = await resp.json()
                    if data.get("code") == 0:
                        return data.get("data", {})
        except Exception:
            pass
        return {}

    async def update_room_info_loop(self):
        last_anchor = 0
        last_ls = -1
        last_pop = -1
        last_title = ""
        last_watched = 0.0
        # ★ 首次进入立即查询（不等 20 秒）
        first_iteration = True
        while not self.shutdown_event.is_set():
            try:
                info = await self.fetch_room_info()
                if info:
                    rid_real = _safe_int(info.get("room_id", 0))
                    if rid_real and rid_real != self.real_room_id:
                        self.real_room_id = rid_real
                    ls = info.get("live_status", 0)
                    self._last_live_status = ls
                    st = {0: "未开播", 1: "直播中", 2: "轮播"}.get(ls, "未知")
                    if ls != last_ls:
                        log(f"直播状态变更: {st}", "ROOM",
                            room_id=self.room_id)
                        last_ls = ls
                        try:
                            asyncio.create_task(
                                self.recorder.on_live_state_change(
                                    ls == 1, self._get_record_stream_url))
                        except Exception:
                            pass
                    self.status_callback("直播", st)
                    pop = info.get("online", 0)
                    title = info.get("title", "")
                    fans = info.get("attention", 0)
                    if pop > 0:
                        self.status_callback("人气", pop)
                        if abs(pop - last_pop) >= max(1, last_pop // 10):
                            last_pop = pop
                    if title and self.ui:
                        self.ui.update_title(self.room_id, title)
                        if title != last_title:
                            last_title = title
                    if fans:
                        self.status_callback("粉丝", fans)
                now = time.time()
                if now - last_watched >= _ACTIVE_REFRESH_WATCHED_INTERVAL:
                    last_watched = now
                    try:
                        rrid = self.real_room_id or self.room_id
                        num, text = await fetch_watched_count(
                            rrid, cookie_str=self._get_cookie_str())
                        if num or text:
                            self.status_callback("watched", num)
                    except Exception:
                        pass
                if time.time() - last_anchor > 120 or not self.anchor_uid:
                    ai = await self.fetch_anchor_info()
                    if ai:
                        u = ai.get("info", {}) or {}
                        uname = u.get("uname", "")
                        face = u.get("face", "")
                        auid = _safe_int(u.get("uid", 0))
                        if auid and auid != self.anchor_uid:
                            self.anchor_uid = auid
                            if uname:
                                self.anchor_name = uname
                            log(f"主播: {uname} (UID={auid})", "ROOM",
                                room_id=self.room_id)
                        if self.ui and uname:
                            self.ui.update_anchor(
                                self.room_id, uname, face, auid)
                    last_anchor = time.time()
            except Exception as e:
                log(f"房间信息刷新异常: {e}", "WARN",
                    show=False, room_id=self.room_id)
            first_iteration = False
            await asyncio.sleep(20)

    async def _get_record_stream_url(self):
        try:
            import live_player
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(
                None, live_player.url_provider.fetch_sync,
                self.room_id, 10000, "web")
        except Exception as e:
            log_err(f"获取录制流失败: {e}", room_id=self.room_id)
            return None

    async def _send_presence(self):
        if self.session is None or self.session.closed:
            return False
        rid = self.real_room_id or self.room_id
        data = {"room_id": str(rid),
                "ruid": str(self.anchor_uid or 0), "platform": "web"}
        if account.CSRF:
            data["csrf"] = account.CSRF
            data["csrf_token"] = account.CSRF
        try:
            async with self.session.post(
                    ROOM_ENTRY_API, data=data, headers=account.HEADERS,
                    timeout=8) as resp:
                try:
                    j = await resp.json()
                    return j.get("code") == 0
                except Exception:
                    return True
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def presence_loop(self):
        for _ in range(30):
            if self.anchor_uid or self.shutdown_event.is_set():
                break
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=1)
                break
            except asyncio.TimeoutError:
                pass
        if self.shutdown_event.is_set():
            return
        fail = 0
        while not self.shutdown_event.is_set():
            ok = await self._send_presence()
            if ok:
                fail = 0
            else:
                fail += 1
                if fail >= _PRESENCE_FAIL_THRESHOLD:
                    fail = 0
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=_PRESENCE_INTERVAL)
                break
            except asyncio.TimeoutError:
                pass

    async def _http_refresh_rank(self):
        if not self.anchor_uid:
            return False
        room_id = self.real_room_id or self.room_id
        try:
            items, total, _ = await fetch_online_rank(
                room_id=room_id, ruid=self.anchor_uid,
                page=1, page_size=RANK_PAGE_SIZE,
                cookie_str=self._get_cookie_str())
            if items:
                self.status_callback("rank_list", items)
                if total:
                    self.status_callback("rank", total)
                return True
        except Exception as e:
            log(f"高能榜主动刷新异常: {e}", "RANK",
                show=False, room_id=self.room_id)
        return False

    async def _refresh_pk(self):
        room_id = self.real_room_id or self.room_id
        try:
            pk = await fetch_pk_info(
                room_id=room_id, cookie_str=self._get_cookie_str())
            if pk and _safe_int(pk.get("pk_id", 0)) > 0:
                self.pk_callback("update", pk)
                return
            if self.anchor_uid:
                uni = await fetch_universal_info(
                    room_id=room_id, anchor_uid=self.anchor_uid,
                    cookie_str=self._get_cookie_str())
                if uni and _safe_int(uni.get("pk_id", 0)) > 0:
                    self.pk_callback("update", uni)
                    return
            if self.pk.active:
                self.pk_callback("end", {})
        except Exception as e:
            log(f"PK 主动刷新异常: {e}", "PK",
                show=False, room_id=self.room_id)

    async def update_active_pull_loop(self):
        for _ in range(60):
            if self.anchor_uid or self.shutdown_event.is_set():
                break
            await asyncio.sleep(0.5)
        if self.shutdown_event.is_set():
            return
        await self._http_refresh_rank()
        await self._refresh_pk()
        last_rank = time.time()
        last_pk = time.time()
        while not self.shutdown_event.is_set():
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=5)
                break
            except asyncio.TimeoutError:
                pass
            if self.shutdown_event.is_set():
                break
            now = time.time()
            if now - last_rank >= _ACTIVE_REFRESH_RANK_INTERVAL:
                await self._http_refresh_rank()
                last_rank = now
            if now - last_pk >= _ACTIVE_REFRESH_PK_INTERVAL:
                await self._refresh_pk()
                last_pk = now

    async def async_get(self, url, params=None, need_wbi=False):
        params = params or {}
        if need_wbi:
            try:
                await wbi_signer.ensure_keys(self.session)
                params = wbi_signer.sign(params)
            except Exception:
                pass
        while self.running and not self.shutdown_event.is_set():
            try:
                async with self.session.get(url, params=params,
                                            headers=account.HEADERS,
                                            timeout=10) as resp:
                    data = await resp.json()
                    if data.get("code") == 0:
                        return data
                    if data.get("code") == -352:
                        try:
                            await wbi_signer.ensure_keys(self.session)
                            params = wbi_signer.sign(params)
                        except Exception:
                            pass
                        continue
                    raise Exception(data.get("message", "接口错误"))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log(f"请求失败 {url}: {e}", "WARN",
                    show=False, room_id=self.room_id)
                await self._wait_or_stop(3)
        raise asyncio.CancelledError()

    async def async_post_multipart(self, url, fields, need_csrf=False):
        h = account.HEADERS.copy()
        form = aiohttp.FormData()
        for k, v in fields.items():
            form.add_field(k, str(v))
        if need_csrf:
            if not account.CSRF:
                raise Exception("CSRF未设置")
            form.add_field("csrf", account.CSRF)
            form.add_field("csrf_token", account.CSRF)
        async with self.session.post(url, data=form, headers=h,
                                     timeout=10) as resp:
            res = await resp.json()
            if res.get("code") != 0:
                raise Exception(
                    f"{res.get('message')} (code={res.get('code')})")
            return res

    async def get_danmu_info(self):
        data = await self.async_get(
            DANMU_INFO_API,
            {"id": self.room_id, "type": 0, "web_location": "444.8"},
            need_wbi=True)
        info = data["data"]
        log(f"弹幕服务器配置成功，共 {len(info.get('host_list', []))} 个节点",
            "WS", room_id=self.room_id)
        return info

    async def send_danmu(self, msg, reply_mid=0, replay_dmid="",
                         priority=False, deadline=None):
        wait, ok = rate_limit.schedule_send_slot(
            deadline=deadline, priority=priority)
        if not ok:
            return False
        if wait > 0:
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise
        try:
            reply_mid_int = int(reply_mid or 0)
        except Exception:
            reply_mid_int = 0
        fields = {
            "roomid": self.room_id, "msg": msg, "room_type": 0,
            "jumpfrom": 86001, "reply_mid": reply_mid_int,
            "reply_attr": 0, "replay_dmid": replay_dmid or "",
            "statistics": json.dumps({"appId": 100, "platform": 5},
                                     separators=(",", ":")),
            "reply_type": 0, "reply_uname": "",
            "data_extend": json.dumps({"trackid": "-99998"},
                                      ensure_ascii=False),
            "fontsize": 25, "color": 16777215, "mode": 1,
            "rnd": int(time.time()), "bubble": 0,
        }
        await self.async_post_multipart(
            SEND_MSG_API, fields, need_csrf=True)
        log(f"弹幕已发送: {msg}", "SEND", room_id=self.room_id)
        return True

    # ============================================================
    # 表情
    # ============================================================
    @staticmethod
    def _extract_prefix_from_unique(unique):
        if not unique or not isinstance(unique, str):
            return None
        if not unique.startswith("upower_["):
            return None
        inner = unique[len("upower_["):]
        if inner.endswith("]"):
            inner = inner[:-1]
        if not inner:
            return None
        pos = inner.rfind("_")
        if pos <= 0:
            return None
        prefix = inner[:pos].strip()
        return prefix or None

    @classmethod
    def _derive_pkg_display(cls, pkg_name, top_left, emoticons, pkg_id):
        _INVALID = {"装扮表情", "emoji", "通用表情", ""}
        if top_left:
            s = (top_left or "").strip()
            if s and s not in _INVALID:
                return s
        counts = {}
        for em in emoticons:
            if not isinstance(em, dict):
                continue
            prefix = cls._extract_prefix_from_unique(
                em.get("unique") or em.get("emoticon_unique") or "")
            if prefix and prefix not in _INVALID:
                counts[prefix] = counts.get(prefix, 0) + 1
        if counts:
            best = max(counts, key=counts.get)
            if counts[best] >= 3 and 2 <= len(best) <= 40:
                return best
        if pkg_name and pkg_name.strip() not in _INVALID:
            return pkg_name.strip()
        return f"装扮表情 {pkg_id}"

    async def fetch_emoticons(self, force=False):
        now = time.time()
        if not force and self._emoticon_cache and \
                now - self._emoticon_cache_time < _EMOTICON_CACHE_TTL:
            return self._emoticon_cache
        rid = self.real_room_id or self.room_id
        try:
            data = await self.async_get(
                EMOTICON_API, {"platform": "pc", "room_id": rid})
        except Exception:
            return self._emoticon_cache or []
        raw = data.get("data") or {}
        packages = raw.get("data") or []
        if not isinstance(packages, list):
            packages = []
        norm_pkgs = []
        used = set()
        for pkg in packages:
            if not isinstance(pkg, dict):
                continue
            pkg_id = _safe_int(pkg.get("pkg_id", 0))
            pkg_name = pkg.get("pkg_name", "") or ""
            raw_ems = pkg.get("emoticons") or []
            if not isinstance(raw_ems, list):
                raw_ems = []
            norm_ems = []
            for em in raw_ems:
                if not isinstance(em, dict):
                    continue
                norm_ems.append({
                    "emoji": (em.get("emoji") or em.get("descript") or ""),
                    "descript": em.get("descript", "") or "",
                    "unique": em.get("emoticon_unique") or "",
                    "url": em.get("url") or "",
                    "width": _safe_int(em.get("width", 40)) or 40,
                    "height": _safe_int(em.get("height", 40)) or 40,
                    "perm": em.get("perm"),
                    "emoticon_id": _safe_int(em.get("emoticon_id", 0)),
                    "bulge_display": _safe_int(em.get("bulge_display", 0)),
                    "in_player_area": _safe_int(em.get("in_player_area", 0)),
                    "pkg_id": pkg_id, "pkg_name": pkg_name,
                })
            if not norm_ems:
                continue
            top_show = pkg.get("top_show") or {}
            top_left = ((top_show.get("top_left") or {}).get("text") or "").strip()
            display_name = self._derive_pkg_display(
                pkg_name, top_left, norm_ems, pkg_id)
            if display_name in used:
                display_name = f"{display_name} #{pkg_id}"
            used.add(display_name)
            norm_pkgs.append({
                "pkg_id": pkg_id, "pkg_name": pkg_name,
                "display_name": display_name,
                "pkg_type": _safe_int(pkg.get("pkg_type", 0)),
                "pkg_descript": pkg.get("pkg_descript", "") or "",
                "cover": pkg.get("current_cover", "") or "",
                "emoticons": norm_ems,
            })
        self._emoticon_cache = norm_pkgs
        self._emoticon_cache_time = now
        return norm_pkgs

    def find_emoticon(self, key):
        for pkg in (self._emoticon_cache or []):
            for em in pkg.get("emoticons", []):
                if em.get("emoji") == key or em.get("unique") == key:
                    return em
        return None

    async def send_emoticon(self, key, options_override=None):
        await self.fetch_emoticons()
        target = self.find_emoticon(key)
        if not target:
            await self.fetch_emoticons(force=True)
            target = self.find_emoticon(key)
        if not target:
            raise Exception(f"未找到表情: {key}")
        wait, _ = rate_limit.schedule_send_slot(deadline=None, priority=False)
        if wait > 0:
            await asyncio.sleep(wait)
        unique = target.get("unique") or key
        url = target.get("url", "")
        if url.startswith("http://"):
            url = "https://" + url[7:]
        is_large = (unique.startswith("upower_")
                    or unique.startswith("room_"))
        if is_large:
            opts = {"bulge_display": target.get("bulge_display", 1) or 1,
                    "emoticon_unique": unique,
                    "height": _safe_int(target.get("height", 40)) or 40,
                    "width": _safe_int(target.get("width", 40)) or 40,
                    "in_player_area": target.get("in_player_area", 1) or 1,
                    "url": url}
            if options_override:
                opts.update(options_override)
            fields = {
                "roomid": self.room_id, "msg": unique, "dm_type": 1,
                "emoticonOptions": json.dumps(opts, ensure_ascii=False),
                "data_extend": json.dumps({"trackid": "-99998"},
                                          ensure_ascii=False),
                "rnd": int(time.time()), "fontsize": 25,
                "color": 16777215, "mode": 1, "bubble": 0,
            }
        else:
            fields = {
                "roomid": self.room_id,
                "msg": target.get("emoji") or unique,
                "room_type": 0, "jumpfrom": 86001, "reply_mid": 0,
                "reply_attr": 0, "replay_dmid": "",
                "statistics": json.dumps({"appId": 100, "platform": 5},
                                         separators=(",", ":")),
                "reply_type": 0, "reply_uname": "",
                "data_extend": json.dumps({"trackid": "-99998"},
                                          ensure_ascii=False),
                "rnd": int(time.time()), "fontsize": 25,
                "color": 16777215, "mode": 1, "bubble": 0,
            }
        await self.async_post_multipart(SEND_MSG_API, fields, need_csrf=True)
        return target

    def list_emoticons(self):
        return self._emoticon_cache or []

    async def get_history_danmu(self):
        try:
            res = await self.async_get(
                HISTORY_DANMU_API,
                {"roomid": self.room_id, "room_type": 0,
                 "web_location": "444.8"},
                need_wbi=True)
            for item in (res.get("data", {}).get("room", []) or []):
                nn = item.get("nickname", "未知")
                text = item.get("text", "")
                m = item.get("medal")
                mn, ml = "", 0
                if isinstance(m, list) and len(m) >= 2:
                    try:
                        ml = int(m[0]) if m[0] else 0
                    except Exception:
                        ml = 0
                    if isinstance(m[1], str):
                        mn = m[1]
                if self.print_fn:
                    await self.print_fn(
                        f"[历史弹幕] {_medal_prefix(mn, ml, 0)}{nn}: {text}",
                        "dim")
        except Exception as e:
            log(f"历史弹幕获取失败: {e}", "WARN",
                show=False, room_id=self.room_id)

    async def _wait_or_stop(self, seconds):
        try:
            await asyncio.wait_for(self.shutdown_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # ============================================================
    # WebSocket 连接
    # ============================================================
    async def connect(self, host, port, use_wss, protover, token):
        protocol = "wss" if use_wss else "ws"
        url = f"{protocol}://{host}:{port}/sub"
        try:
            headers = {
                "User-Agent": account.HEADERS["User-Agent"],
                "Origin": "https://live.bilibili.com",
                "Cookie": account.cookie_str,
            }
            self.ws = await self.session.ws_connect(
                url, headers=headers, heartbeat=None,
                timeout=ClientWSTimeout(ws_close=15.0),
                autoclose=True, autoping=False,
                max_msg_size=10 * 1024 * 1024)
            auth = {
                "uid": account.UID, "roomid": self.room_id,
                "protover": protover, "platform": "web",
                "type": 2, "key": token, "buvid": account.BUVID3,
                "support_ack": True,
                "queue_uuid": hashlib.md5(
                    str(time.time()).encode()).hexdigest()[:8],
                "scene": "",
            }
            await self._ws_send(build_packet(7, json.dumps(auth), protover),
                                "WS_OUT_AUTH")
            resp = await asyncio.wait_for(self.ws.receive(), timeout=8)
            if resp.type != aiohttp.WSMsgType.BINARY:
                return False
            self._ws_record_in(resp.data, "WS_IN_AUTH_RESP")
            for pkt in parse_packets(resp.data):
                if pkt["op"] == 8:
                    try:
                        reply = json.loads(pkt["body"].decode("utf-8"))
                        if reply.get("code") == 0:
                            self.protover = protover
                            log(f"认证成功 {host}:{port} "
                                f"protover={protover}", "WS",
                                room_id=self.room_id)
                            return True
                    except Exception:
                        pass
                    break
            await self.ws.close()
            return False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"连接 {url} 异常: {e}", "WS",
                show=False, room_id=self.room_id)
            return False

    async def main_loop(self):
        self.loop = asyncio.get_running_loop()
        log("直播监听启动", "MAIN", room_id=self.room_id)
        while not self.shutdown_event.is_set():
            try:
                info = await self.get_danmu_info()
                token = info["token"]
                host_list = info["host_list"]
            except asyncio.CancelledError:
                break
            except Exception as e:
                log_err(f"获取弹幕服务器失败: {e}", room_id=self.room_id)
                await self._wait_or_stop(random.randint(5, 15))
                continue
            connected = False
            for host in host_list:
                if self.shutdown_event.is_set():
                    break
                for use_wss in [True, False]:
                    if self.shutdown_event.is_set():
                        break
                    port = host["wss_port"] if use_wss else host["ws_port"]
                    if not port:
                        continue
                    for protover in [3, 2]:
                        if self.shutdown_event.is_set():
                            break
                        if await self.connect(host["host"], port, use_wss,
                                              protover, token):
                            connected = True
                            self.reconnect_count = 0
                            self.packet_count = 0
                            self.byte_count = 0
                            self.ws_seq = 0
                            self.session_id += 1
                            log("直播服务器已连接", "WS",
                                room_id=self.room_id)
                            await self.run_connection()
                            break
                    if connected:
                        break
                if connected:
                    break
            if not connected and not self.shutdown_event.is_set():
                self.reconnect_count += 1
                delay = min(60, 5 * (2 ** self.reconnect_count))
                await self._wait_or_stop(
                    random.randint(delay, delay + 5))

    async def run_connection(self):
        await self.get_history_danmu()
        self.room_info_task = asyncio.create_task(
            self.update_room_info_loop())
        self.active_pull_task = asyncio.create_task(
            self.update_active_pull_loop())
        self.heartbeat_task = asyncio.create_task(self.heartbeat_loop())
        self.presence_task = asyncio.create_task(self.presence_loop())
        self._auto_task = asyncio.create_task(self._auto_danmu_loop())
        log("进入连接处理循环", "WS", room_id=self.room_id)
        try:
            while not self.shutdown_event.is_set() and self.ws:
                if self.relogin_event.is_set():
                    self.relogin_event.clear()
                    log("收到重连请求", "WS", room_id=self.room_id)
                    break
                try:
                    msg = await asyncio.wait_for(self.ws.receive(),
                                                 timeout=60)
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    self.shutdown_event.set()
                    break
                except Exception:
                    break
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self.packet_count += 1
                    self.byte_count += len(msg.data)
                    self._ws_record_in(
                        msg.data, "WS_IN",
                        note=f"frames={self.packet_count} "
                             f"total={self.byte_count // 1024}KB")
                    for pkt in parse_packets(msg.data):
                        await self.handle_packet_async(pkt)
                elif msg.type in (aiohttp.WSMsgType.CLOSE,
                                  aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.ERROR):
                    break
        except Exception as e:
            log_err(f"连接处理异常: {e}", room_id=self.room_id)
        finally:
            for t in (self.room_info_task, self.heartbeat_task,
                      self.active_pull_task, self.presence_task,
                      self._auto_task):
                if t:
                    t.cancel()
                    try:
                        await t
                    except (Exception, asyncio.CancelledError):
                        pass
            self.room_info_task = None
            self.heartbeat_task = None
            self.active_pull_task = None
            self.presence_task = None
            self._auto_task = None
            if self.ws:
                try:
                    await asyncio.wait_for(self.ws.close(), timeout=3)
                except Exception:
                    pass

    async def heartbeat_loop(self):
        fail = 0
        while not self.shutdown_event.is_set() and self.ws:
            try:
                await self._ws_send(build_packet(2, "", self.protover),
                                    "WS_OUT_HB")
                fail = 0
            except asyncio.CancelledError:
                break
            except Exception:
                fail += 1
                if fail >= 3:
                    break
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=15)
                break
            except asyncio.TimeoutError:
                pass

    async def handle_packet_async(self, pkt):
        op = pkt["op"]
        body = pkt["body"]
        if op == 5 and body:
            try:
                self._record_danmu_from_body(body)
            except Exception:
                pass
            try:
                self._spawn(self._auto_scan_body(body))
            except Exception as e:
                log_err(f"_spawn _auto_scan_body 失败: {e}",
                        room_id=self.room_id)
            try:
                await handle_message(body, self.print_fn,
                                     self.status_callback, self.room_id,
                                     pk_callback=self.pk_callback)
            except Exception as e:
                log(f"消息处理异常: {e}", "WARN",
                    show=False, room_id=self.room_id)

    async def close(self):
        self.running = False
        self.shutdown_event.set()
        try:
            self.recorder.stop_recording()
        except Exception:
            pass
        for entry in list(self._pending_gifts.values()):
            t = entry.get("task")
            if t and not t.done():
                try:
                    t.cancel()
                except Exception:
                    pass
        self._pending_gifts.clear()
        for entry in list(self._medal_pending.values()):
            t = entry.get("task")
            if t and not t.done():
                try:
                    t.cancel()
                except Exception:
                    pass
        self._medal_pending.clear()
        for t in list(self._enter_pending.values()):
            try:
                t.cancel()
            except Exception:
                pass
        self._enter_pending.clear()
        for t in (self.room_info_task, self.heartbeat_task,
                  self.active_pull_task, self.account_task,
                  self.presence_task, self._auto_task):
            if t:
                t.cancel()
                try:
                    await t
                except (Exception, asyncio.CancelledError):
                    pass
        self._auto_task = None
        for t in list(self._background_tasks):
            try:
                t.cancel()
            except Exception:
                pass
        self._background_tasks.clear()
        if self.ws:
            try:
                await asyncio.wait_for(self.ws.close(), timeout=3)
            except Exception:
                pass
        if self.session and not self.session.closed:
            await self.session.close()

    def stop(self):
        self.running = False
        self.shutdown_event.set()