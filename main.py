#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# main.py
"""程序入口

本次修复重点：
1. 红包模块导入失败、回调注册失败、状态恢复失败 —— 全部加日志，不再静默
2. 红包 on_ui_event 回调完整性增强
3. 登录成功 / 切换账号后红包恢复加日志
4. 退出时红包清理加日志
5. like_panel 多路径兼容导入
6. 启动时 prefetch_like_panel_data()
7. 退出时 global_stop_live_monitor()
"""

import argparse
import asyncio
import faulthandler
import gc
import json
import re
import signal
import sys as _sys
import threading
import time
import tkinter as tk
from pathlib import Path

import account
import auth
import avatar_cache
import logger
import live_player
from logger import log, log_err
from live import BiliLive
from ui import TkUI


# ============================================================
# 红包模块导入（带明确日志）
# ============================================================

_red_packet_available = False
try:
    from red_packet import red_packet_manager
    _red_packet_available = True
    log("红包模块导入成功", "RP", show=False)
except Exception as _e_rp:
    log_err(f"红包模块导入失败: {_e_rp}")
    red_packet_manager = None


# ============================================================
# like_panel 多路径导入
# ============================================================

prefetch_like_panel_data = None
global_stop_live_monitor = None

_lp_errors = []
for _mod in (
    "ui.like_panel",
    "ui.dialogs.like_panel",
    "ui.panels.like_panel",
    "like_panel",
):
    try:
        _m = __import__(
            _mod,
            fromlist=[
                "prefetch_like_panel_data",
                "global_stop_live_monitor",
            ],
        )
        prefetch_like_panel_data = getattr(
            _m, "prefetch_like_panel_data", None)
        global_stop_live_monitor = getattr(
            _m, "global_stop_live_monitor", None)
        if prefetch_like_panel_data is not None:
            log(f"like_panel 模块加载: {_mod}", "LIKE", show=False)
            break
    except Exception as _e:
        _lp_errors.append(f"{_mod}: {_e}")

if prefetch_like_panel_data is None:
    log_err("加载 like_panel 失败: " + " | ".join(_lp_errors))


# ============================================================
# Windows asyncio 修复
# ============================================================

def _patch_proactor_transport():
    if not _sys.platform.startswith("win"):
        return
    try:
        from asyncio import proactor_events as _pe
    except Exception:
        return

    cls = getattr(_pe, "_ProactorBasePipeTransport", None)
    if cls is None:
        return

    if getattr(cls, "_bili_safe_patched", False):
        return

    _orig_call = cls._call_connection_lost
    _SILENT = (
        ConnectionResetError,
        ConnectionAbortedError,
        BrokenPipeError,
        OSError,
    )

    def _safe_call_connection_lost(self, exc):
        try:
            return _orig_call(self, exc)
        except _SILENT:
            try:
                if self._sock is not None:
                    try:
                        self._sock.close()
                    except Exception:
                        pass
                    self._sock = None
            except Exception:
                pass
            try:
                self._protocol = None
            except Exception:
                pass
            try:
                self._loop = None
            except Exception:
                pass
            try:
                server = getattr(self, "_server", None)
                if server is not None:
                    try:
                        server._detach()
                    except Exception:
                        pass
                    self._server = None
            except Exception:
                pass
        except Exception:
            pass

    cls._call_connection_lost = _safe_call_connection_lost
    cls._bili_safe_patched = True


_patch_proactor_transport()


# ============================================================
# dialogs 导入
# ============================================================

try:
    from ui.dialogs import LoginDialog, AccountDialog
except Exception:
    try:
        from dialogs import LoginDialog, AccountDialog
    except Exception as _e:
        log_err(f"加载 dialogs 失败: {_e}")

        class LoginDialog:
            def __init__(self, *a, **kw):
                try:
                    from tkinter import messagebox
                    messagebox.showerror(
                        "错误", "无法加载登录对话框模块")
                except Exception:
                    pass

        class AccountDialog:
            def __init__(self, *a, **kw):
                try:
                    from tkinter import messagebox
                    messagebox.showerror(
                        "错误", "无法加载账号对话框模块")
                except Exception:
                    pass


try:
    from live_recorder import recorder_manager
except Exception as _e:
    log_err(f"加载 live_recorder 失败: {_e}")

    class _DummyRecorder:
        def unregister_room(self, rid):
            pass

        def stop_all(self):
            pass

    recorder_manager = _DummyRecorder()


try:
    _FAULT_FILE = open("fault.log", "w", buffering=1, encoding="utf-8")
    faulthandler.enable(file=_FAULT_FILE, all_threads=True)
except Exception:
    _FAULT_FILE = None


ROOMS_DIR = Path("rooms")
ROOMS_DIR.mkdir(exist_ok=True)
ROOMS_FILE = ROOMS_DIR / "rooms.json"

_old_rooms = Path("rooms.json")
if _old_rooms.exists() and not ROOMS_FILE.exists():
    try:
        ROOMS_FILE.write_text(_old_rooms.read_text(encoding="utf-8"),
                              encoding="utf-8")
        _old_rooms.unlink()
    except Exception:
        pass

DEFAULT_ROOM_IDS = [1768500100]
_UPOWER_RE = re.compile(r"^upower_\[.+\]$")

_AVATAR_DISK_MAX_AGE = 5 * 86400


def load_rooms():
    if not ROOMS_FILE.exists():
        return []
    try:
        data = json.loads(ROOMS_FILE.read_text(encoding="utf-8"))
        rooms = data.get("rooms", [])
        out = []
        for r in rooms:
            try:
                rid = int(r)
                if rid > 0:
                    out.append(rid)
            except Exception:
                pass
        return out
    except Exception:
        return []


def save_rooms(rooms):
    try:
        ROOMS_FILE.write_text(
            json.dumps({"rooms": list(rooms)}, ensure_ascii=False, indent=2),
            encoding="utf-8")
    except Exception as e:
        log_err(f"保存房间列表失败: {e}")


parser = argparse.ArgumentParser()
parser.add_argument("rooms", nargs="*", type=int, default=None)
args, _ = parser.parse_known_args()
if args.rooms:
    ROOM_IDS = list(dict.fromkeys(args.rooms))
else:
    ROOM_IDS = load_rooms() or DEFAULT_ROOM_IDS
ROOM_IDS = list(dict.fromkeys(ROOM_IDS))


def _install_tk_exception_handler(root):
    def _handler(exc_type, exc_val, exc_tb):
        try:
            log_err(f"Tk 回调异常: {exc_type.__name__}: {exc_val}")
        except Exception:
            pass
        try:
            import traceback
            traceback.print_exception(exc_type, exc_val, exc_tb)
        except Exception:
            pass
    root.report_callback_exception = _handler


def _install_asyncio_exception_handler(loop):
    def _handler(loop_, context):
        try:
            exc = context.get("exception")
            silent_types = (
                ConnectionResetError, ConnectionAbortedError,
                ConnectionRefusedError, BrokenPipeError, TimeoutError,
            )
            if isinstance(exc, silent_types):
                return
            msg = context.get("message", "asyncio 未处理异常")
            try:
                log_err(f"asyncio: {msg} ({exc!r})")
            except Exception:
                pass
        except Exception:
            pass
    try:
        loop.set_exception_handler(_handler)
    except Exception:
        pass


def main():
    root = tk.Tk()
    _install_tk_exception_handler(root)

    holder = {
        "loop": None, "lives": {}, "ui": None, "stop_event": None,
        "_account_task_created": False, "rooms": list(ROOM_IDS),
    }

    import queue as _queue
    _ui_queue = _queue.Queue()
    _ui_queue_closed = threading.Event()

    def _post_ui(func, *args, **kwargs):
        if _ui_queue_closed.is_set():
            return False
        try:
            _ui_queue.put((func, args, kwargs))
            return True
        except Exception:
            return False

    def _drain_ui_queue():
        if _ui_queue_closed.is_set():
            return
        for _ in range(80):
            try:
                func, args, kwargs = _ui_queue.get_nowait()
            except _queue.Empty:
                break
            try:
                func(*args, **kwargs)
            except tk.TclError as e:
                log_err(f"UI 操作失败，控件可能已销毁: {e}")
            except Exception as e:
                log_err(f"UI 队列操作异常: {e}")
        try:
            if root.winfo_exists():
                root.after(50, _drain_ui_queue)
        except tk.TclError:
            _ui_queue_closed.set()
        except Exception:
            _ui_queue_closed.set()

    def _persist_rooms():
        save_rooms(holder["rooms"])

    # ---- 预热 ----
    def prewarm_all():
        def _audio_worker():
            try:
                result = live_player.prewarm_audio()
                if result:
                    sr, ch, _lat = result
                    log(f"音频设备预热完成：{sr}Hz / {ch}ch", "PLAYER")
                else:
                    log("音频设备预热失败：未检测到可用输出设备，"
                        "播放时将自动静音", "PLAYER")
            except Exception as e:
                log_err(f"音频设备预热异常: {e}")
        threading.Thread(target=_audio_worker, daemon=True,
                         name="audio-prewarm").start()
        log("音频设备预热已启动", "PLAYER")
        try:
            live_player.prewarm_all_rooms(
                holder["rooms"], qn=10000, platform_="web",
                on_done=_on_prewarm_done)
            log(f"URL 预取已启动：{len(holder['rooms'])} 个房间", "PLAYER")
        except Exception as e:
            log_err(f"URL 预取启动失败: {e}")

    def _on_prewarm_done(ok, total):
        try:
            if ok < total:
                log(f"URL 预取完成：成功 {ok}/{total} 个房间", "PLAYER")
            else:
                log(f"URL 预取完成：全部 {total} 个房间", "PLAYER")
        except Exception:
            pass

    # ---- 全局内存监控 ----
    def _count_expired_avatars():
        try:
            now = time.time()
            expired = 0
            d = Path("cache") / "avatars"
            if not d.exists():
                return 0
            for f in d.glob("*.png"):
                try:
                    if now - f.stat().st_mtime > _AVATAR_DISK_MAX_AGE:
                        expired += 1
                except Exception:
                    continue
            return expired
        except Exception:
            return 0

    def _start_mem_watcher():
        def _loop():
            while True:
                try:
                    time.sleep(300)
                    try:
                        gc.collect()
                    except Exception:
                        pass
                    try:
                        avatar_cache._trim_mem(force=True)
                        avatar_cache._clean_disk(force=True)
                    except Exception:
                        pass
                    try:
                        live_player.url_provider._clean_expired()
                    except Exception:
                        pass
                    try:
                        st = avatar_cache.get_stats()
                        url_st = live_player.url_provider.get_stats()
                        expired = _count_expired_avatars()
                        log(f"缓存状态 头像内存={st['mem']} "
                            f"头像磁盘={st['disk']}"
                            f"({st['disk_bytes'] // 1024}KB) "
                            f"过期={expired} "
                            f"URL={url_st.get('entries', 0)}",
                            "MEM", show=False)
                    except Exception:
                        pass
                except Exception:
                    pass
        threading.Thread(target=_loop, daemon=True,
                         name="mem-watch").start()

    # ============================================================
    # 未登录自动弹登录窗口
    # ============================================================
    def _start_login_watcher():
        attempts = [0]
        max_attempts = 3

        def _check():
            if not root.winfo_exists():
                return
            try:
                if account.has_login():
                    attempts[0] = 0
                    return
                if attempts[0] >= max_attempts:
                    log("已自动弹出登录窗口 3 次仍未登录，"
                        "请手动点击「未登录」按钮登录", "AUTH")
                    return
                attempts[0] += 1
                log(f"检测到未登录，自动弹出登录窗口"
                    f"（{attempts[0]}/{max_attempts}）", "AUTH")
                try:
                    open_login()
                except Exception as e:
                    log_err(f"自动弹登录失败: {e}")
                try:
                    root.after(60000, _check)
                except Exception:
                    pass
            except Exception as e:
                log_err(f"自动登录检查异常: {e}")

        try:
            root.after(3000, _check)
        except Exception:
            pass

    # ============================================================
    # 发送弹幕 / 表情
    # ============================================================
    _EMOTE_PREFIXES = ("/emote ", "/e ", "/表情 ", "/t ")

    def send_cb(room_id, msg):
        if not account.has_login():
            log("未登录，无法发送弹幕", "WARN")
            return
        live = holder["lives"].get(room_id)
        loop = holder.get("loop")
        if not live or not loop:
            log(f"房间 {room_id} 尚未连接", "WARN")
            return

        text = (msg or "").strip()
        if not text:
            return

        is_emote = False
        emote_key = None
        for p in _EMOTE_PREFIXES:
            if text.startswith(p):
                is_emote = True
                emote_key = text[len(p):].strip()
                break
        if not is_emote and _UPOWER_RE.match(text):
            is_emote = True
            emote_key = text

        if is_emote and not emote_key:
            log("表情 key 为空", "WARN", room_id=room_id)
            return

        async def _do():
            try:
                if is_emote:
                    target = await live.send_emoticon(emote_key)
                    label = (target or {}).get("emoji") or emote_key
                    _post_ui(holder["ui"].add_event, room_id,
                             f"[我] {label}", "green")
                else:
                    await live.send_danmu(text)
                    _post_ui(holder["ui"].add_event, room_id,
                             f"[我] {text}", "green")
            except Exception as e:
                log_err(f"发送失败: {e}", room_id=room_id)

        try:
            asyncio.run_coroutine_threadsafe(_do(), loop)
        except Exception as e:
            log_err(f"调度发送失败: {e}")

    def send_emoticon_cb(room_id, key):
        if not key:
            return False, "表情 key 为空"
        send_cb(room_id, f"/emote {key}")
        return True, ""

    def list_emoticons_cb(room_id):
        live = holder["lives"].get(room_id)
        if not live:
            return []
        try:
            return live.list_emoticons()
        except Exception as e:
            log_err(f"获取表情列表失败: {e}", room_id=room_id)
            return []

    holder["send_emoticon_cb"] = send_emoticon_cb
    holder["list_emoticons_cb"] = list_emoticons_cb

    # ---- PK ----
    def refresh_pk_cb(room_id):
        live = holder["lives"].get(room_id)
        if not live:
            log("刷新 PK 失败：房间未连接", "PK", room_id=room_id)
            return
        loop = holder.get("loop")
        if not loop:
            return
        try:
            live.replay_pk()
        except Exception as e:
            log_err(f"重放 PK 失败: {e}", room_id=room_id)

        def _do():
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    live._refresh_pk(), loop)
                fut.result(timeout=8)
                log("PK 主动刷新完成", "PK", room_id=room_id)
            except Exception as e:
                log_err(f"主动刷新 PK 失败: {e}", room_id=room_id)
        threading.Thread(target=_do, daemon=True,
                         name=f"pk-refresh-{room_id}").start()

    # ---- 点赞 ----
    def like_report_cb(room_id, count=1000):
        if not account.has_login():
            return False, "未登录"
        live = holder["lives"].get(room_id)
        if not live:
            return False, f"房间 {room_id} 未连接"
        anchor_id = getattr(live, "anchor_uid", 0) or 0
        if anchor_id <= 0:
            return False, "主播 UID 尚未获取，稍后再试"
        my_uid = account.UID
        if not my_uid:
            return False, "未获取到当前账号 UID"

        def _do():
            try:
                from like_report import report_like_sync
            except Exception as e:
                log_err(f"点赞模块加载失败: {e}")
                return
            ok, msg = report_like_sync(room_id, anchor_id, my_uid, count)
            if ok:
                log(f"点赞上报成功：{msg}", "LIKE", room_id=room_id)
                try:
                    _post_ui(holder["ui"].add_event, room_id,
                             f"[点赞] 一次性上报 {count} 个", "yellow")
                except Exception:
                    pass
            else:
                log(f"点赞上报放弃: {msg}", "LIKE", room_id=room_id)
        threading.Thread(target=_do, daemon=True,
                         name=f"like-report-{room_id}").start()
        return True, ""

    # ============================================================
    # 红包 UI 事件回调
    # ============================================================
    def _rp_ui_event(room_id, msg, style="yellow"):
        try:
            ui_ref = holder.get("ui")
            if ui_ref is None:
                log_err(f"红包事件回调失败: ui 未就绪 room={room_id}")
                return
            _post_ui(ui_ref.add_event, int(room_id or 0), msg, style)
        except Exception as e:
            log_err(f"红包事件回调异常: {e}")

    # ---- 添加 / 删除房间 ----
    def add_room_cb(room_id):
        if room_id <= 0:
            return False, "房间号必须为正整数"
        if room_id in holder["lives"]:
            return False, f"房间 {room_id} 已在监听中"
        loop = holder.get("loop")
        if not loop:
            return False, "后台线程未就绪"
        try:
            loop.call_soon_threadsafe(_spawn_room, room_id)
        except Exception as e:
            return False, f"调度失败: {e}"
        return True, ""

    def _spawn_room(room_id):
        if room_id in holder["lives"]:
            return

        async def _create():
            try:
                live = BiliLive(room_id)
                await live.init_session()
                holder["lives"][room_id] = live
                live.set_ui(holder["ui"])

                async def _register_rp(_rid=room_id, _live=live):
                    if not _red_packet_available:
                        return
                    try:
                        red_packet_manager.register_room(_rid, 0)
                    except Exception as e:
                        log_err(f"注册红包监听(0)失败 room={_rid}: {e}")

                    for _ in range(60):
                        if getattr(_live, "anchor_uid", 0):
                            try:
                                red_packet_manager.register_room(
                                    _rid, _live.anchor_uid)
                                log(f"红包监听已注册 房间 {_rid} "
                                    f"(UID={_live.anchor_uid})", "RP")
                            except Exception as e:
                                log_err(
                                    f"注册红包监听失败 room={_rid}: {e}")
                            return
                        await asyncio.sleep(1)

                    log_err(f"红包监听注册超时 room={_rid}")

                asyncio.create_task(_register_rp())

                async def print_msg(msg, style=None, color_info=None,
                                     _rid=room_id):
                    _post_ui(holder["ui"].add_event, _rid, msg,
                             style, color_info)
                    try:
                        from ai_reply import ai_reply_manager
                        ai_reply_manager.on_message(
                            _rid, msg, style, color_info)
                    except Exception as _e:
                        log_err(f"AI 消息转发异常: {_e}", room_id=_rid)
                live.set_print_fn(print_msg)

                _post_ui(holder["ui"].register_room, room_id)

                for k, v in [
                    ("连接", "在线"), ("直播", "未知"), ("人气", 0),
                    ("在线", 0), ("排名", 0), ("弹幕", 0),
                    ("礼物", 0), ("SC", 0), ("粉丝", 0),
                ]:
                    _post_ui(holder["ui"].update_status, room_id, k, v)
                _post_ui(holder["ui"].update_rank_list, room_id, [])

                try:
                    live_player.url_provider.prefetch_async(
                        room_id, qn=10000, platform_="web")
                except Exception:
                    pass

                async def _prefetch_emotes(_rid=room_id, _live=live):
                    try:
                        pkgs = await _live.fetch_emoticons()
                        n_pkg = len(pkgs or [])
                        n_em = sum(len(p.get("emoticons", []))
                                   for p in (pkgs or []))
                        log(f"表情列表就绪：{n_pkg} 个分区 / {n_em} 个表情",
                            "EMOTE", show=False, room_id=_rid)
                    except Exception:
                        pass
                asyncio.create_task(_prefetch_emotes())

                if not holder["_account_task_created"]:
                    live.account_task = asyncio.create_task(
                        live.update_account_loop())
                    holder["_account_task_created"] = True

                if room_id not in holder["rooms"]:
                    holder["rooms"].append(room_id)
                    _persist_rooms()

                log(f"已启动监听", "MAIN", room_id=room_id)
                await live.main_loop()
            except Exception as e:
                log_err(f"启动失败: {e}", room_id=room_id)
                holder["lives"].pop(room_id, None)
                _post_ui(holder["ui"].unregister_room, room_id)

        asyncio.create_task(_create())

    def remove_room_cb(room_id):
        if room_id not in holder["lives"]:
            return False, f"房间 {room_id} 不在监听列表"
        if len(holder["rooms"]) <= 1:
            return False, "至少需要保留一个直播间"
        loop = holder.get("loop")
        if not loop:
            return False, "后台线程未就绪"
        try:
            loop.call_soon_threadsafe(_remove_room, room_id)
        except Exception as e:
            return False, f"调度失败: {e}"
        return True, ""

    def _remove_room(room_id):
        if _red_packet_available:
            try:
                red_packet_manager.unregister_room(room_id)
            except Exception as e:
                log_err(f"注销红包监听失败 room={room_id}: {e}")
        try:
            recorder_manager.unregister_room(room_id)
        except Exception as e:
            log_err(f"注销录制器失败: {e}", room_id=room_id)
        live = holder["lives"].pop(room_id, None)
        if live:
            try:
                live.stop()
            except Exception:
                pass
            try:
                asyncio.create_task(live.close())
            except Exception as e:
                log_err(f"关闭连接异常: {e}", room_id=room_id)
        if room_id in holder["rooms"]:
            holder["rooms"].remove(room_id)
            _persist_rooms()
        _post_ui(holder["ui"].unregister_room, room_id)
        log("已停止监听", "MAIN", room_id=room_id)

    # ---- 账号 ----
    def refresh_account():
        def _do():
            loop = asyncio.new_event_loop()
            _install_asyncio_exception_handler(loop)
            try:
                info = loop.run_until_complete(auth.fetch_account_info())
                for k in info:
                    account.account_info[k] = info[k]
                if info.get("is_login"):
                    data = account.load_accounts()
                    mid = str(info.get("mid"))
                    if mid and mid != "0":
                        acc = data["accounts"].get(mid, {})
                        acc["cookie"] = account.get_cookie_dict()
                        acc["uname"] = info.get("uname", "")
                        acc["face"] = info.get("face", "")
                        acc["mid"] = info.get("mid", 0)
                        acc["level"] = info.get("level", 0)
                        acc["coin"] = info.get("coin", 0)
                        acc["bcoin"] = info.get("bcoin", 0)
                        acc["vip_status"] = info.get("vip_status", 0)
                        acc["vip_label"] = info.get("vip_label", "")
                        acc["saved_at"] = time.time()
                        data["accounts"][mid] = acc
                        data["current"] = mid
                        account.save_accounts(data)
                _post_ui(_safe_update_account, info)
            except Exception as e:
                log_err(f"刷新账号失败: {e}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
        threading.Thread(target=_do, daemon=True,
                         name="refresh-account").start()

    def _safe_update_account(info):
        try:
            ui_ref = holder.get("ui")
            if ui_ref is not None and root.winfo_exists():
                ui_ref.update_account(info)
        except tk.TclError as e:
            log_err(f"更新账号 UI 失败(窗口已销毁): {e}")
        except Exception as e:
            log_err(f"更新账号 UI 失败: {e}")

    def trigger_reconnect():
        for rid, live in list(holder["lives"].items()):
            try:
                live.request_relogin()
            except Exception as e:
                log_err(f"重连请求失败: {e}", room_id=rid)

    def _open_dialog_safely(opener, name="对话框"):
        if not root.winfo_exists():
            return None
        try:
            return opener()
        except tk.TclError as e:
            log_err(f"{name} 已关闭: {e}")
        except Exception as e:
            log_err(f"{name} 异常: {e}")
            try:
                import traceback
                traceback.print_exc()
            except Exception:
                pass
        return None

    def open_login():
        def _open():
            def on_saved():
                try:
                    trigger_reconnect()
                except Exception as e:
                    log_err(f"重连失败: {e}")
                try:
                    refresh_account()
                except Exception as e:
                    log_err(f"刷新账号失败: {e}")

                # 登录成功 → 尝试恢复红包
                if _red_packet_available:
                    try:
                        ok = red_packet_manager.auto_start_if_preferred()
                        if ok:
                            log("登录成功，红包已自动恢复运行", "RP")
                        else:
                            log("登录成功，红包未恢复（配置未开启或无房间）",
                                "RP", show=False)
                        try:
                            if getattr(
                                red_packet_manager, "on_status_update", None
                            ):
                                red_packet_manager.on_status_update()
                        except Exception as e:
                            log_err(f"红包状态回调异常: {e}")
                    except Exception as e:
                        log_err(f"恢复红包状态失败: {e}")

            return LoginDialog(root, on_saved)
        _open_dialog_safely(_open, "登录对话框")

    def do_logout():
        def _do():
            loop = asyncio.new_event_loop()
            _install_asyncio_exception_handler(loop)
            try:
                try:
                    ok = loop.run_until_complete(
                        asyncio.wait_for(auth.api_logout(), timeout=6))
                    if ok:
                        log("服务端 Token 已失效", "AUTH")
                except asyncio.TimeoutError:
                    log("注销接口超时，跳过（本地账号仍会移除）", "AUTH")
                except Exception as e:
                    log_err(f"注销接口异常: {e}")
                cur_mid = str(account.UID)
                new_current = account.remove_account(cur_mid)
                log(f"已退出账号 UID={cur_mid}", "AUTH")
                if new_current:
                    account.apply_account_to_cookie_file(new_current)
                    data = account.load_accounts()
                    acc = data["accounts"].get(new_current, {})
                    log(f"已切换到: {acc.get('uname')}", "AUTH")
                else:
                    try:
                        account.COOKIE_FILE.write_text("", encoding="utf-8")
                    except Exception:
                        pass
                    log("已切换到未登录状态", "AUTH")
                account.reload_headers()
                trigger_reconnect()
            except Exception as e:
                log_err(f"退出登录失败: {e}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
        t = threading.Thread(target=_do, daemon=True)
        t.start()
        try:
            root.after(800, refresh_account)
        except Exception:
            pass

    def do_logout_specific(mid):
        def _do():
            try:
                if not account.set_current_account(mid):
                    log_err(f"切换失败: {mid}")
                    return
                if not account.apply_account_to_cookie_file(mid):
                    log_err(f"应用 cookie 失败: {mid}")
                    return
                account.reload_headers()
                loop = asyncio.new_event_loop()
                _install_asyncio_exception_handler(loop)
                try:
                    try:
                        ok = loop.run_until_complete(
                            asyncio.wait_for(auth.api_logout(),
                                             timeout=6))
                        if ok:
                            log(f"服务端注销成功 UID={mid}", "AUTH")
                    except asyncio.TimeoutError:
                        log(f"注销超时 UID={mid}，本地仍会移除", "AUTH")
                    except Exception:
                        pass
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass
                new_current = account.remove_account(mid)
                if new_current:
                    account.apply_account_to_cookie_file(new_current)
                    data = account.load_accounts()
                    acc = data["accounts"].get(new_current, {})
                    log(f"已切换到: {acc.get('uname')}", "AUTH")
                else:
                    try:
                        account.COOKIE_FILE.write_text("",
                                                       encoding="utf-8")
                    except Exception:
                        pass
                    log("已切换到未登录状态", "AUTH")
                account.reload_headers()
                trigger_reconnect()
            except Exception as e:
                log_err(f"退出指定账号失败: {e}")
        t = threading.Thread(target=_do, daemon=True)
        t.start()
        try:
            root.after(800, refresh_account)
        except Exception:
            pass

    def do_switch(mid):
        def _do():
            try:
                if account.set_current_account(mid):
                    account.apply_account_to_cookie_file(mid)
                    account.reload_headers()
                    data = account.load_accounts()
                    acc = data["accounts"].get(mid, {})
                    log(f"已切换到: {acc.get('uname', mid)}", "AUTH")
                    trigger_reconnect()

                    # 切换账号后尝试恢复红包
                    if _red_packet_available:
                        try:
                            ok = red_packet_manager.auto_start_if_preferred()
                            if ok:
                                log("账号切换后红包已恢复运行", "RP")
                            try:
                                if getattr(
                                    red_packet_manager,
                                    "on_status_update", None
                                ):
                                    red_packet_manager.on_status_update()
                            except Exception as e:
                                log_err(f"红包状态回调异常: {e}")
                        except Exception as e:
                            log_err(f"切换账号后恢复红包失败: {e}")
                else:
                    log_err(f"切换失败: 未找到账号 {mid}")
            except Exception as e:
                log_err(f"切换账号异常: {e}")
        t = threading.Thread(target=_do, daemon=True)
        t.start()
        try:
            root.after(500, refresh_account)
        except Exception:
            pass

    def account_cb():
        def _open():
            return AccountDialog(root, {
                "login": open_login,
                "logout": do_logout,
                "logout_specific": do_logout_specific,
                "switch": do_switch,
                "reconnect": trigger_reconnect,
            }, refresh_account)
        _open_dialog_safely(_open, "账号对话框")

    # ---- UI ----
    try:
        ui = TkUI(root, ROOM_IDS, send_cb, account_cb,
                  add_room_cb=add_room_cb, remove_room_cb=remove_room_cb,
                  refresh_pk_cb=refresh_pk_cb,
                  like_report_cb=like_report_cb,
                  on_account_changed_cb=refresh_account,
                  switch_account_cb=do_switch,
                  logout_account_cb=do_logout,
                  send_emoticon_cb=send_emoticon_cb,
                  list_emoticons_cb=list_emoticons_cb)
    except TypeError as e:
        log(f"TkUI 暂不支持表情回调，将使用 /emote 前缀输入：{e}", "WARN")
        ui = TkUI(root, ROOM_IDS, send_cb, account_cb,
                  add_room_cb=add_room_cb, remove_room_cb=remove_room_cb,
                  refresh_pk_cb=refresh_pk_cb,
                  like_report_cb=like_report_cb,
                  on_account_changed_cb=refresh_account,
                  switch_account_cb=do_switch,
                  logout_account_cb=do_logout)
    holder["ui"] = ui

    # ============================================================
    # 注册红包 UI 事件回调（关键！之前静默吞掉）
    # ============================================================
    if _red_packet_available:
        try:
            red_packet_manager.on_ui_event = _rp_ui_event
            log("红包 UI 事件回调已注册", "RP", show=False)
        except Exception as e:
            log_err(f"注册红包 UI 事件回调失败: {e}")
    else:
        log_err("红包模块不可用，红包功能将无法工作")

    root.after(30, _drain_ui_queue)
    root.after(50, prewarm_all)

    _start_mem_watcher()
    _start_login_watcher()

    # ============================================================
    # 点赞面板后台预取
    # ============================================================
    try:
        if prefetch_like_panel_data is not None:
            prefetch_like_panel_data()
            log("点赞面板后台预取已启动", "LIKE", show=False)
        else:
            log_err("点赞面板预取不可用（模块未加载）")
    except Exception as _e:
        log_err(f"启动点赞面板预取失败: {_e}")

    # ============================================================
    # 启动 AI 自动回复
    # ============================================================
    try:
        from ai_reply import (
            ai_reply_manager,
            load_config as _ai_load_config,
            save_config as _ai_save_config,
        )
        _ai_cfg = _ai_load_config()
        _ai_endpoints = _ai_cfg.get("api_endpoints") or []
        _ai_valid_ep = 0
        for _ep in _ai_endpoints:
            if (isinstance(_ep, dict)
                    and _ep.get("enabled", True)
                    and _ep.get("api_base")
                    and _ep.get("api_key")):
                _ai_valid_ep += 1

        if _ai_endpoints and not _ai_valid_ep:
            log(f"AI 配置了 {len(_ai_endpoints)} 个端点，"
                "但全部无效或禁用（检查 api_base/api_key/enabled）", "AI")
        elif _ai_valid_ep and not _ai_cfg.get("enabled"):
            log(f"检测到 {_ai_valid_ep} 个有效 API 端点，"
                "但配置中 enabled=false，正在自动启用", "AI")
            _ai_cfg["enabled"] = True
            try:
                _ai_save_config(_ai_cfg)
            except Exception as _e:
                log_err(f"保存 AI 配置失败: {_e}")

        if ai_reply_manager.start(lives_getter=lambda: holder["lives"]):
            log(f"AI 自动回复已就绪（{_ai_valid_ep} 个有效端点）", "AI")
        else:
            log("AI 自动回复未启动：无有效端点或配置错误", "AI")
    except Exception as e:
        log_err(f"启动 AI 自动回复失败: {e}")

    # ============================================================
    # 从磁盘恢复红包开关
    # ============================================================
    def _restore_rp_state():
        if not _red_packet_available:
            log_err("红包模块不可用，跳过红包状态恢复")
            return
        try:
            ok = red_packet_manager.auto_start_if_preferred()
            if ok:
                log("红包已自动恢复运行（上次退出时为开启状态）", "RP")
            else:
                log("红包保持关闭（上次退出时为关闭状态或未登录）",
                    "RP", show=False)
        except Exception as e:
            log_err(f"恢复红包状态失败: {e}")

    # ---- asyncio ----
    def asyncio_thread():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"] = loop
        _install_asyncio_exception_handler(loop)

        async def _initial_pk_refresh():
            log("启动后准备刷新所有房间 PK 信息...", "PK")
            stop_event = holder.get("stop_event")

            for _ in range(60):
                if stop_event and stop_event.is_set():
                    return
                if len(holder["lives"]) >= len(ROOM_IDS):
                    break
                await asyncio.sleep(0.5)

            for _ in range(6):
                if stop_event and stop_event.is_set():
                    return
                await asyncio.sleep(0.5)

            rooms = list(holder["lives"].keys())
            if not rooms:
                log("启动 PK 刷新：无可用房间", "PK", show=False)
                return
            log(f"启动 PK 刷新：共 {len(rooms)} 个房间", "PK")

            ok_count = 0
            for rid in rooms:
                if stop_event and stop_event.is_set():
                    return
                live = holder["lives"].get(rid)
                if not live:
                    continue
                for _ in range(60):
                    if getattr(live, "anchor_uid", 0):
                        break
                    if stop_event and stop_event.is_set():
                        return
                    await asyncio.sleep(0.5)
                try:
                    await live._refresh_pk()
                    ok_count += 1
                    log(f"启动 PK 刷新完成", "PK",
                        show=False, room_id=rid)
                except Exception as e:
                    log_err(f"启动 PK 刷新失败: {e}", room_id=rid)
                await asyncio.sleep(0.5)

            log(f"启动 PK 刷新全部完成：{ok_count}/{len(rooms)}",
                "PK", show=False)

        async def run():
            stop_event = asyncio.Event()
            holder["stop_event"] = stop_event
            for rid in ROOM_IDS:
                _spawn_room(rid)
            asyncio.create_task(_initial_pk_refresh())
            try:
                await stop_event.wait()
            except asyncio.CancelledError:
                pass
            finally:
                for live in list(holder["lives"].values()):
                    try:
                        live.stop()
                    except Exception:
                        pass
                await asyncio.gather(
                    *[live.close() for live in holder["lives"].values()],
                    return_exceptions=True)
                try:
                    logger.close()
                except Exception:
                    pass

        try:
            loop.run_until_complete(run())
        except Exception as e:
            log_err(f"后台线程异常: {e}")

    if not ROOMS_FILE.exists():
        save_rooms(ROOM_IDS)

    data = account.load_accounts()
    accounts = data.get("accounts", {})
    if len(accounts) == 1:
        mid = list(accounts.keys())[0]
        if account.apply_account_to_cookie_file(mid):
            account.set_current_account(mid)
            account.reload_headers()
            log(f"自动登录: {accounts[mid].get('uname', mid)}", "AUTH")

    log(f"启动房间列表: {ROOM_IDS}", "MAIN")
    threading.Thread(target=asyncio_thread, daemon=True).start()
    root.after(1500, refresh_account)
    root.after(8000, _restore_rp_state)

    # 15 秒后自检 AI 状态
    def _check_ai_state():
        try:
            from ai_reply import ai_reply_manager
            enabled = ai_reply_manager.is_enabled()
            stats = ai_reply_manager.get_stats()
            if enabled:
                log(f"AI 自检：已启用 | 事件 {stats['total_events']} "
                    f"| 发送 {stats['replies_sent']} "
                    f"| 跳过 {stats['replies_skipped']} "
                    f"| 失败 {stats['replies_failed']}", "AI")
            else:
                log("AI 自检：⚠ 未启用。如果已配置端点，请检查 "
                    "rooms/ai_reply_config.json 中 enabled 字段", "AI")
        except Exception as e:
            log_err(f"AI 自检失败: {e}")

    root.after(15000, _check_ai_state)

    def on_close():
        # 停止点赞面板全局开播监控
        try:
            if global_stop_live_monitor is not None:
                global_stop_live_monitor()
        except Exception as _e:
            log_err(f"停止点赞面板开播监控失败: {_e}")

        _ui_queue_closed.set()
        while True:
            try:
                _ui_queue.get_nowait()
            except _queue.Empty:
                break
            except Exception:
                break

        # 停止红包
        if _red_packet_available:
            try:
                red_packet_manager.stop()
                log("红包已停止", "RP", show=False)
            except Exception as e:
                log_err(f"停止红包失败: {e}")
            try:
                red_packet_manager.on_ui_event = None
            except Exception:
                pass

        try:
            recorder_manager.stop_all()
        except Exception:
            pass

        try:
            from ai_reply import ai_reply_manager
            ai_reply_manager.stop()
        except Exception:
            pass

        try:
            avatar_cache._clean_disk(force=True)
            st = avatar_cache.get_stats()
            log(f"退出前清理头像缓存：剩余磁盘 {st['disk']} 个 "
                f"({st['disk_bytes'] // 1024}KB)", "MEM", show=False)
        except Exception:
            pass

        try:
            stop_event = holder.get("stop_event")
            loop = holder.get("loop")
            if stop_event and loop and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(stop_event.set)
                except Exception:
                    pass
        except Exception:
            pass

        try:
            root.destroy()
        except Exception:
            pass

        try:
            if _FAULT_FILE is not None:
                faulthandler.disable()
                _FAULT_FILE.close()
        except Exception:
            pass

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except Exception:
        pass
    try:
        main()
    except Exception as e:
        log_err(f"致命异常: {e}")
        import traceback
        traceback.print_exc()
        input("按回车退出...")