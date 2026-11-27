"""多房间管理器。"""
import asyncio

from pb import _safe_int
from logger import log, log_err

from .bili_live import BiliLive


class LiveManager:
    """管理多个 BiliLive 实例：增删、启动/停止、重连、发送、广播。"""

    def __init__(self, ui=None, print_fn=None):
        self._rooms = {}
        self._tasks = {}
        self._lock = asyncio.Lock()
        self.ui = ui
        self.print_fn = print_fn
        self._closing = False

    def set_ui(self, ui):
        self.ui = ui
        for room in self._rooms.values():
            try:
                room.set_ui(ui)
            except Exception:
                pass

    def set_print_fn(self, fn):
        self.print_fn = fn
        for room in self._rooms.values():
            try:
                room.set_print_fn(fn)
            except Exception:
                pass

    def get(self, room_id):
        return self._rooms.get(_safe_int(room_id))

    def list_rooms(self):
        return sorted(self._rooms.keys())

    def snapshot(self):
        out = []
        for rid, room in self._rooms.items():
            out.append({
                "room_id": rid,
                "live_status": room._last_live_status,
                "anchor_name": getattr(room, "anchor_name", ""),
                "danmu": room.danmu_count,
                "gift": room.gift_count,
                "sc": room.sc_count,
                "reconnect": room.reconnect_count,
                "pk_active": room.pk.active,
            })
        return out

    async def add_room(self, room_id, start=True):
        room_id = _safe_int(room_id)
        if room_id <= 0:
            return None
        async with self._lock:
            if room_id in self._rooms:
                room = self._rooms[room_id]
            else:
                room = BiliLive(room_id)
                if self.ui:
                    room.set_ui(self.ui)
                if self.print_fn:
                    room.set_print_fn(self.print_fn)
                self._rooms[room_id] = room
                log(f"[MANAGER] 添加房间 {room_id}", "MAIN")
        if start:
            await self.start_room(room_id)
        return room

    async def start_room(self, room_id):
        room_id = _safe_int(room_id)
        room = self._rooms.get(room_id)
        if not room:
            return False
        existing = self._tasks.get(room_id)
        if existing and not existing.done():
            return True
        task = asyncio.create_task(
            self._run_room(room), name=f"bili-room-{room_id}")
        self._tasks[room_id] = task
        return True

    async def _run_room(self, room):
        try:
            await room.init_session()
            await room.main_loop()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log_err(f"[MANAGER] 房间 {room.room_id} 异常退出: {e}")
        finally:
            try:
                await room.close()
            except Exception:
                pass
            self._tasks.pop(room.room_id, None)

    async def stop_room(self, room_id, remove=False):
        room_id = _safe_int(room_id)
        room = self._rooms.get(room_id)
        task = self._tasks.pop(room_id, None)
        if room:
            room.running = False
            room.shutdown_event.set()
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (Exception, asyncio.CancelledError):
                pass
        if room:
            try:
                await room.close()
            except Exception:
                pass
        if remove:
            self._rooms.pop(room_id, None)
        log(f"[MANAGER] 停止房间 {room_id}", "MAIN")
        return True

    async def stop_all(self):
        self._closing = True
        for rid in list(self._tasks.keys()):
            try:
                await self.stop_room(rid)
            except Exception:
                pass
        self._rooms.clear()
        self._tasks.clear()
        log("[MANAGER] 全部房间已停止", "MAIN")

    def relogin_room(self, room_id):
        room = self._rooms.get(_safe_int(room_id))
        if not room:
            return False
        try:
            room.request_relogin()
            return True
        except Exception as e:
            log_err(f"[MANAGER] 重连 {room_id} 失败: {e}")
            return False

    def relogin_all(self):
        for rid in list(self._rooms.keys()):
            self.relogin_room(rid)

    async def send_to_room(self, room_id, msg, priority=False,
                           reply_mid=0, deadline=None):
        room = self._rooms.get(_safe_int(room_id))
        if not room:
            return False
        try:
            return await room.send_danmu(
                msg, reply_mid=reply_mid,
                priority=priority, deadline=deadline)
        except Exception as e:
            log_err(f"[MANAGER] 发送到 {room_id} 失败: {e}")
            return False

    async def broadcast(self, msg, priority=False):
        results = {}
        for rid, room in list(self._rooms.items()):
            try:
                results[rid] = await room.send_danmu(
                    msg, priority=priority)
            except Exception:
                results[rid] = False
        return results


manager = LiveManager()