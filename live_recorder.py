# -*- coding: utf-8 -*-
"""B站直播自动录制（配置持久化 + 子进程隔离，纯 ffmpeg 实现）
  - stop_recording 使用 taskkill /T 杀进程树，避免 ffmpeg 孤儿占用 MP4
  - atexit 注册 recorder_manager.shutdown，进程退出时清理所有 ffmpeg
  - 三阶段停止 + 崩溃退避 + health loop 主动重试
"""
import atexit
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from logger import log, log_err


_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
       "AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/120.0.0.0 Safari/537.36")
_REFERER = "https://live.bilibili.com/"
_ORIGIN = "https://live.bilibili.com"


# ============================================================
#  程序根目录定位
# ============================================================
_EXE = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"


def _resolve_program_root(verbose=False):
    starts = []
    try:
        starts.append(("__file__", Path(__file__).resolve().parent))
    except Exception:
        pass
    try:
        if sys.argv and sys.argv[0]:
            starts.append(("argv[0]", Path(sys.argv[0]).resolve().parent))
    except Exception:
        pass
    try:
        starts.append(("executable", Path(sys.executable).resolve().parent))
    except Exception:
        pass
    try:
        starts.append(("cwd", Path.cwd()))
    except Exception:
        pass
    try:
        mei = getattr(sys, "_MEIPASS", None)
        if mei:
            starts.append(("MEIPASS", Path(mei)))
    except Exception:
        pass

    seen = set()
    all_candidates = []
    for _desc, start in starts:
        cur = start
        for _ in range(12):
            candidate = cur / "bin" / "ffmpeg" / _EXE
            key = (str(candidate).lower()
                   if os.name == "nt" else str(candidate))
            if key not in seen:
                seen.add(key)
                all_candidates.append(candidate)
                try:
                    if candidate.is_file():
                        if verbose:
                            log(f"[REC] ffmpeg 找到: {candidate}",
                                "REC", show=False)
                        return cur
                except Exception:
                    pass
            if cur.parent == cur:
                break
            cur = cur.parent

    if verbose:
        log(f"[REC] 未找到 bin/ffmpeg/{_EXE}，已扫描:", "REC", show=False)
        for c in all_candidates[:20]:
            log(f"  - {c}", "REC", show=False)
    return None


def _resolve_ffmpeg_path():
    root = _resolve_program_root()
    if root is None:
        return ""
    p = root / "bin" / "ffmpeg" / _EXE
    try:
        return str(p) if p.is_file() else ""
    except Exception:
        return ""


# ============================================================
#  Worker 源码
# ============================================================
_WORKER_SOURCE = r'''# -*- coding: utf-8 -*-
"""录制 worker —— 独立子进程，只跑 ffmpeg。"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

_STOP = False
_EXE = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
       "AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/120.0.0.0 Safari/537.36")
_REFERER = "https://live.bilibili.com/"
_ORIGIN = "https://live.bilibili.com"


def _install_signal():
    def h(s, f):
        global _STOP
        _STOP = True
    try:
        signal.signal(signal.SIGTERM, h)
        signal.signal(signal.SIGINT, h)
    except Exception:
        pass


def _out(msg, level="info"):
    tag = {"info": "LOG", "show": "SHOW", "err": "ERR"}.get(level, "LOG")
    try:
        print(f"{tag}\t{msg}", flush=True)
    except Exception:
        pass


def _should_stop(stop_path):
    if _STOP:
        return True
    try:
        return Path(stop_path).exists()
    except Exception:
        return False


def _find_ffmpeg(cfg):
    explicit = (cfg or {}).get("ffmpeg_path")
    if explicit:
        try:
            p = Path(explicit)
            if p.is_file():
                return str(p)
        except Exception:
            pass
    root = (cfg or {}).get("program_root")
    if root:
        try:
            p = Path(root) / "bin" / "ffmpeg" / _EXE
            if p.is_file():
                return str(p)
        except Exception:
            pass
    starts = []
    try:
        starts.append(Path(__file__).resolve().parent)
    except Exception:
        pass
    try:
        if sys.argv and sys.argv[0]:
            starts.append(Path(sys.argv[0]).resolve().parent)
    except Exception:
        pass
    try:
        starts.append(Path.cwd())
    except Exception:
        pass
    for start in starts:
        cur = start
        for _ in range(12):
            try:
                p = cur / "bin" / "ffmpeg" / _EXE
                if p.is_file():
                    return str(p)
            except Exception:
                pass
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def _refresh_url(real_room_id):
    if not real_room_id:
        return None
    for platform in ("web", "h5"):
        api = ("https://api.live.bilibili.com/room/v1/Room/playUrl"
               f"?cid={real_room_id}&platform={platform}&qn=10000")
        try:
            req = urllib.request.Request(api, headers={
                "User-Agent": _UA, "Referer": _REFERER})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("code") == 0:
                durl = (data.get("data") or {}).get("durl") or []
                if durl:
                    u = durl[0].get("url")
                    if u:
                        return u.replace("\\u0026", "&")
        except Exception as e:
            _out(f"API 刷新({platform}) 失败: {e}", "err")
    return None


def _ffmpeg_once(ffmpeg, url, output, room_id, stop_path):
    ffmpeg_dir = str(Path(ffmpeg).parent)
    env = os.environ.copy()
    env["PATH"] = ffmpeg_dir + os.pathsep + env.get("PATH", "")
    headers = f"Referer: {_REFERER}\r\nOrigin: {_ORIGIN}\r\n"
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "warning", "-y",
        "-user_agent", _UA, "-headers", headers,
        "-rw_timeout", "15000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", url,
        "-c", "copy",
        "-movflags", "frag_keyframe+empty_moov",
        output,
    ]
    _out(f"房间 {room_id} 启动 ffmpeg (url_len={len(url)})", "show")
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", env=env)
    except Exception as e:
        _out(f"房间 {room_id} 启动 ffmpeg 失败: {e}", "err")
        return False, False, 0

    tail = []

    def reader():
        try:
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                tail.append(line)
                if len(tail) > 200:
                    tail.pop(0)
                _out(f"房间 {room_id} [ffmpeg] {line[:200]}", "info")
        except Exception:
            pass

    threading.Thread(target=reader, daemon=True).start()

    t0 = time.time()
    started = False
    stop_requested = False
    while proc.poll() is None:
        if _should_stop(stop_path):
            stop_requested = True
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            break
        if not started and time.time() - t0 > 3:
            try:
                if Path(output).exists() and Path(output).stat().st_size > 1024:
                    started = True
            except Exception:
                pass
        time.sleep(0.3)

    code = proc.returncode
    elapsed = time.time() - t0
    size = 0
    try:
        size = Path(output).stat().st_size if Path(output).exists() else 0
    except Exception:
        pass

    if stop_requested:
        ok = size > 1024
        _out(f"房间 {room_id} ffmpeg 停止 code={code} "
             f"size={size} 成功={ok}", "show" if ok else "err")
        return ok, True, size

    ok = (code == 0 and size > 50 * 1024 and elapsed > 5)
    if not ok:
        _out(f"房间 {room_id} ffmpeg 失败 code={code} "
             f"size={size} elapsed={elapsed:.1f}s", "err")
        if tail:
            _out(f"房间 {room_id} ffmpeg 最近输出:\n"
                 + "\n".join(tail[-8:]), "err")
        try:
            if Path(output).exists() and size < 1024:
                Path(output).unlink()
        except Exception:
            pass
    else:
        _out(f"房间 {room_id} ffmpeg 退出(正常) code={code} "
             f"size={size} elapsed={elapsed:.1f}s", "show")
    return ok, False, size


def _run_ffmpeg(cfg):
    ffmpeg = _find_ffmpeg(cfg)
    if not ffmpeg:
        _out(f"房间 {cfg['room_id']} 未找到 bin/ffmpeg/{_EXE}", "err")
        return False
    _out(f"房间 {cfg['room_id']} 使用 ffmpeg: {ffmpeg}", "show")

    urls = list(cfg.get("all_urls") or [])
    if not urls and cfg.get("url"):
        urls = [cfg["url"]]
    urls = [u for u in urls if isinstance(u, str) and u.strip()]

    for i, u in enumerate(urls):
        if _should_stop(cfg["stop_flag_path"]):
            return False
        _out(f"房间 {cfg['room_id']} 尝试线路 {i+1}/{len(urls)}", "show")
        ok, stopped, _sz = _ffmpeg_once(
            ffmpeg, u, cfg["output_path"],
            cfg["room_id"], cfg["stop_flag_path"])
        if ok or stopped:
            return ok

    real_rid = cfg.get("real_room_id") or cfg.get("room_id")
    _out(f"房间 {cfg['room_id']} 全部线路失败，API 刷新", "show")
    u2 = _refresh_url(real_rid)
    if u2 and u2 not in urls:
        _out(f"房间 {cfg['room_id']} 使用 API 新 URL", "show")
        ok, stopped, _sz = _ffmpeg_once(
            ffmpeg, u2, cfg["output_path"],
            cfg["room_id"], cfg["stop_flag_path"])
        if ok or stopped:
            return ok
    return False


def main():
    _install_signal()
    if len(sys.argv) < 2:
        _out("缺少 cfg 参数", "err")
        return 2
    cfg_path = sys.argv[1]
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        _out(f"读取 cfg 失败: {e}", "err")
        return 2
    try:
        Path(cfg_path).unlink()
    except Exception:
        pass

    try:
        ok = _run_ffmpeg(cfg)
        if ok:
            _out(f"房间 {cfg['room_id']} 录制正常结束", "show")
            return 0
        if _should_stop(cfg["stop_flag_path"]):
            _out(f"房间 {cfg['room_id']} 录制因停止信号结束", "show")
            return 0
        _out(f"房间 {cfg['room_id']} 录制失败", "err")
        return 1
    except Exception as e:
        _out(f"房间 {cfg.get('room_id', '?')} Worker 主流程异常: "
             f"{type(e).__name__}: {e}", "err")
        _out(f"Traceback:\n{traceback.format_exc()}", "err")
        return 3


if __name__ == "__main__":
    sys.exit(main())
'''


# ============================================================
#  worker 脚本生成
# ============================================================
_WORKER_LOCK = threading.Lock()
_WORKER_PATH = None


def _get_worker_script_path():
    global _WORKER_PATH
    with _WORKER_LOCK:
        if _WORKER_PATH is not None:
            return _WORKER_PATH
        root = _resolve_program_root()
        if root is None:
            try:
                root = Path(__file__).resolve().parent
            except Exception:
                root = Path.cwd()
        path = root / "rooms" / "_recorder_worker.py"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        digest = hashlib.md5(_WORKER_SOURCE.encode("utf-8")).hexdigest()
        header = f"# HASH:{digest}"
        need = True
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    if f.readline().strip() == header:
                        need = False
            except Exception:
                pass
        if need:
            tmp = path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
            try:
                tmp.write_text(header + "\n" + _WORKER_SOURCE,
                               encoding="utf-8")
                try:
                    tmp.replace(path)
                except Exception:
                    try:
                        tmp.unlink()
                    except Exception:
                        pass
            except Exception as e:
                log_err(f"写 worker 脚本失败: {e}")
        _WORKER_PATH = path.resolve()
        return _WORKER_PATH


# ============================================================
#  配置
# ============================================================
_CONFIG_FILE = Path("rooms") / "live_recorder_config.json"
_CONFIG_LOCK = threading.RLock()
_DEFAULT_TASK = {
    "enabled": False,
    "dates": ["*"],
    "output_dir": "recordings",
    "filename_template": "{date}_{anchor}_{room_id}_{ts}.mp4",
}


def load_recorder_config():
    with _CONFIG_LOCK:
        try:
            if _CONFIG_FILE.exists():
                data = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("tasks", {})
                    if not isinstance(data["tasks"], dict):
                        data["tasks"] = {}
                    return data
        except Exception as e:
            log_err(f"读取录制配置失败: {e}")
    return {"version": 1, "tasks": {}}


def save_recorder_config(cfg):
    with _CONFIG_LOCK:
        try:
            _CONFIG_FILE.parent.mkdir(exist_ok=True)
            _CONFIG_FILE.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2),
                encoding="utf-8")
            return True
        except Exception as e:
            log_err(f"保存录制配置失败: {e}")
            return False


def ensure_room_config(room_id):
    cfg = load_recorder_config()
    tasks = cfg.setdefault("tasks", {})
    k = str(room_id)
    if k not in tasks:
        tasks[k] = dict(_DEFAULT_TASK)
        save_recorder_config(cfg)
    t = tasks[k]
    for old in ("start_time", "end_time"):
        t.pop(old, None)
    return t


def get_room_config(room_id):
    return ensure_room_config(room_id)


# ============================================================
#  LiveRecorder
# ============================================================
class LiveRecorder:
    STOP_WAIT_GRACE = 10.0
    STOP_WAIT_TERM = 3.0
    STOP_WAIT_KILL = 2.0
    CRASH_RETRY_COOLDOWN = 15.0

    def __init__(self, room_id, cfg, anchor_name_getter=None):
        self.room_id = int(room_id)
        self.anchor_name_getter = anchor_name_getter

        self._state_lock = threading.RLock()
        self._cfg_lock = threading.RLock()

        self.cfg = {}
        self.enabled = False
        self.dates = ["*"]
        self.output_dir = Path("recordings")
        self.filename_template = _DEFAULT_TASK["filename_template"]

        self.recording = False
        self._process = None
        self._stop_flag_path = None
        self._cfg_file = None
        self.current_output = None
        self.segment_index = 0

        self._last_window_decision = None
        self._last_log_ts = 0.0
        self._last_crash_ts = 0.0

        self._last_is_live = False
        self._last_getter = None
        self._loop = None

        self.update_config(cfg)

    def update_config(self, cfg):
        with self._cfg_lock:
            self.cfg = dict(cfg) if cfg else {}
            self.enabled = bool(self.cfg.get("enabled", False))
            self.dates = self.cfg.get("dates", ["*"])
            self.output_dir = Path(self.cfg.get("output_dir", "recordings"))
            self.filename_template = self.cfg.get(
                "filename_template", _DEFAULT_TASK["filename_template"])
            try:
                self.output_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                log_err(f"房间 {self.room_id} 创建录制目录失败: {e}")

        if not self.enabled:
            with self._state_lock:
                was_recording = self.recording
            if was_recording:
                self.stop_recording()
                log(f"房间 {self.room_id} 录制已禁用，停止录制",
                    "REC", room_id=self.room_id)

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._recheck_after_config_change(), loop)
            except Exception:
                pass

    async def _recheck_after_config_change(self):
        if not self.enabled:
            return
        with self._state_lock:
            if self.recording:
                return
        if not self._last_is_live or self._last_getter is None:
            return
        if not self._in_record_window():
            return
        log(f"房间 {self.room_id} 配置已更新，立即重新评估 → 开始录制",
            "REC", room_id=self.room_id)
        await self._try_start_recording(self._last_getter)

    def check_process_alive(self):
        with self._state_lock:
            if self.recording:
                p = self._process
                if p is None:
                    log_err(f"房间 {self.room_id} 录制状态异常（无进程），重置")
                    self._cleanup_after_exit_locked()
                    return
                if p.poll() is None:
                    return
                code = p.returncode
                self._cleanup_after_exit_locked()
                self._last_crash_ts = time.time()
                log_err(f"房间 {self.room_id} 录制进程退出 "
                        f"(code={code})，将在 "
                        f"{self.CRASH_RETRY_COOLDOWN:.0f}s 后重试")
        self._maybe_retry_after_crash()

    def _maybe_retry_after_crash(self):
        with self._state_lock:
            if self.recording:
                return
            if self._process is not None:
                return
        if not self.enabled:
            return
        if not self._last_is_live or self._last_getter is None:
            return
        if not self._in_record_window():
            return
        elapsed = time.time() - self._last_crash_ts
        if self._last_crash_ts > 0 and elapsed < self.CRASH_RETRY_COOLDOWN:
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._try_start_recording(self._last_getter), loop)
        except Exception:
            pass

    async def on_live_state_change(self, is_live, stream_url_getter):
        try:
            self._loop = asyncio.get_running_loop()
        except Exception:
            pass
        self._last_is_live = bool(is_live)
        self._last_getter = stream_url_getter

        if not self.enabled:
            if self._should_log():
                log(f"房间 {self.room_id} 录制未启用，跳过",
                    "REC", show=False, room_id=self.room_id)
            return

        with self._state_lock:
            is_recording = self.recording
            proc = self._process

        if is_recording:
            if not is_live:
                self.stop_recording()
                log(f"房间 {self.room_id} 检测到下播，停止录制",
                    "REC", room_id=self.room_id)
                return
            if proc is not None and proc.poll() is not None:
                with self._state_lock:
                    code = proc.returncode
                    self._cleanup_after_exit_locked()
                    self._last_crash_ts = time.time()
                log_err(f"房间 {self.room_id} 录制进程退出 "
                        f"(code={code})，将在 "
                        f"{self.CRASH_RETRY_COOLDOWN:.0f}s 后重试")
            return

        if self._last_crash_ts > 0 and \
                time.time() - self._last_crash_ts < \
                self.CRASH_RETRY_COOLDOWN:
            return

        in_window = self._in_record_window()
        if in_window != self._last_window_decision:
            self._last_window_decision = in_window
            if in_window:
                log(f"房间 {self.room_id} 命中录制日期 "
                    f"(日期={self.dates})", "REC", room_id=self.room_id)

        if is_live and in_window:
            log(f"房间 {self.room_id} 检测到开播，准备开始录制",
                "REC", room_id=self.room_id)
            await self._try_start_recording(stream_url_getter)

    def _should_log(self):
        now = time.time()
        if now - self._last_log_ts > 60:
            self._last_log_ts = now
            return True
        return False

    async def _try_start_recording(self, stream_url_getter):
        with self._state_lock:
            if self.recording:
                return
        try:
            url_info = await stream_url_getter()
        except Exception as e:
            log_err(f"房间 {self.room_id} 获取流地址失败: {e}")
            return
        if not url_info or not url_info.get("urls"):
            log_err(f"房间 {self.room_id} 无法获取有效流地址")
            return
        urls = url_info["urls"]
        fmt = url_info.get("format", "flv")
        log(f"房间 {self.room_id} 已获取流地址 · "
            f"格式={fmt} · 共 {len(urls)} 条线路",
            "REC", room_id=self.room_id)
        self._start_recording(urls, fmt)

    def _start_recording(self, urls, fmt):
        with self._state_lock:
            if self.recording:
                return
            self.segment_index += 1
            output_path = self._make_output_path()
            ok = self._spawn_process(urls, fmt, output_path)
            if not ok:
                log_err(f"房间 {self.room_id} 录制进程启动失败")
                return
            self.recording = True
            self.current_output = output_path
        log(f"房间 {self.room_id} ▶ 开始录制（第 "
            f"{self.segment_index} 场） → {output_path.name}",
            "REC", room_id=self.room_id)

    def _spawn_process(self, urls, fmt, output_path):
        ffmpeg_path = _resolve_ffmpeg_path()
        if not ffmpeg_path:
            log_err(f"房间 {self.room_id} 未找到 bin/ffmpeg/{_EXE}，"
                    f"无法录制")
            return False

        worker_path = _get_worker_script_path()
        program_root = _resolve_program_root()

        token = uuid.uuid4().hex[:8]
        stop_flag = (
            output_path.parent / f".recorder_stop_{self.room_id}_{token}.flag")
        cfg_file = (
            output_path.parent / f".recorder_cfg_{self.room_id}_{token}.json")

        log(f"房间 {self.room_id} ffmpeg: {ffmpeg_path}",
            "REC", room_id=self.room_id)

        if isinstance(urls, str):
            urls = [urls]
        cfg = {
            "room_id": self.room_id,
            "real_room_id": self.room_id,
            "url": urls[0],
            "all_urls": urls,
            "format": fmt,
            "output_path": str(output_path),
            "stop_flag_path": str(stop_flag),
            "ffmpeg_path": ffmpeg_path,
            "program_root": str(program_root) if program_root else "",
        }
        try:
            cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        except Exception as e:
            log_err(f"房间 {self.room_id} 写 cfg 失败: {e}")
            return False

        kw = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kw["creationflags"] = (
                subprocess.CREATE_NO_WINDOW
                if hasattr(subprocess, "CREATE_NO_WINDOW") else 0)
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(worker_path), str(cfg_file)],
                **kw)
        except Exception as e:
            log_err(f"房间 {self.room_id} 启动录制子进程失败: {e}")
            try:
                cfg_file.unlink(missing_ok=True)
            except Exception:
                pass
            return False

        self._process = proc
        self._stop_flag_path = stop_flag
        self._cfg_file = cfg_file

        threading.Thread(
            target=self._log_reader,
            args=(proc,),
            daemon=True,
            name=f"rec-log-{self.room_id}-{self.segment_index}").start()
        return True

    def _log_reader(self, proc):
        rid = self.room_id
        try:
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                if line.startswith("SHOW\t"):
                    log(line[5:], "REC", room_id=rid)
                elif line.startswith("ERR\t"):
                    log_err(line[4:])
                elif line.startswith("LOG\t"):
                    log(line[4:], "REC", show=False, room_id=rid)
                else:
                    is_err = any(
                        k in line for k in
                        ("Traceback", "Error", "Exception",
                         "错误", "异常", "Failed"))
                    log(line, "REC", show=is_err, room_id=rid)
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def stop_recording(self):
        with self._state_lock:
            if not self.recording:
                return
            log(f"房间 {self.room_id} ■ 正在停止录制...",
                "REC", room_id=self.room_id)
            stop_flag = self._stop_flag_path
            proc = self._process

        if stop_flag is not None:
            try:
                Path(stop_flag).write_text("1", encoding="utf-8")
            except Exception:
                pass

        stopped_cleanly = False
        if proc is not None:
            try:
                proc.wait(timeout=self.STOP_WAIT_GRACE)
                stopped_cleanly = True
            except subprocess.TimeoutExpired:
                pass

            if not stopped_cleanly:
                log(f"房间 {self.room_id} 优雅停止超时，发送 SIGTERM",
                    "REC", room_id=self.room_id)
                try:
                    proc.terminate()
                    proc.wait(timeout=self.STOP_WAIT_TERM)
                    stopped_cleanly = True
                except subprocess.TimeoutExpired:
                    pass
                except Exception:
                    pass

            if not stopped_cleanly:
                # ★ Windows: taskkill /T 杀进程树，避免 ffmpeg 孤儿持有 MP4
                log_err(f"房间 {self.room_id} SIGTERM 超时，"
                        f"强制终止进程树")
                try:
                    if os.name == "nt":
                        kwargs = {
                            "stdout": subprocess.DEVNULL,
                            "stderr": subprocess.DEVNULL,
                        }
                        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        if flag:
                            kwargs["creationflags"] = flag
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID",
                             str(proc.pid)],
                            timeout=8, **kwargs)
                    else:
                        proc.kill()
                except Exception as e:
                    log_err(f"房间 {self.room_id} 强杀失败: {e}")
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=self.STOP_WAIT_KILL)
                except Exception:
                    pass

        with self._state_lock:
            self._cleanup_after_exit_locked()
        log(f"房间 {self.room_id} ■ 录制已停止",
            "REC", room_id=self.room_id)

    def _cleanup_after_exit_locked(self):
        for a in ("_stop_flag_path", "_cfg_file"):
            v = getattr(self, a, None)
            if v is not None:
                try:
                    Path(v).unlink(missing_ok=True)
                except Exception:
                    pass
                setattr(self, a, None)
        self.recording = False
        self._process = None
        self.current_output = None

    def _in_record_window(self, now=None):
        with self._cfg_lock:
            if not self.enabled:
                return False
            dates = self.dates
        return self._date_matched(dates, now or datetime.now())

    @staticmethod
    def _date_matched(dates, now):
        if not dates:
            return True
        if isinstance(dates, str):
            dates = [dates]
        if "*" in dates or "all" in dates:
            return True
        for d in dates:
            if isinstance(d, str):
                if d == now.strftime("%Y-%m-%d"):
                    return True
            elif isinstance(d, dict):
                y, m, dd = d.get("year"), d.get("month"), d.get("day")
                if y and int(y) != now.year:
                    continue
                if m and int(m) != now.month:
                    continue
                if dd and int(dd) != now.day:
                    continue
                return True
        return False

    def _make_output_path(self):
        now = time.time()
        ts_base = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
        ms = int((now - int(now)) * 1000)
        ts = f"{ts_base}_{ms:03d}"
        anchor = ""
        if self.anchor_name_getter:
            try:
                anchor = self.anchor_name_getter() or ""
            except Exception:
                anchor = ""
        anchor = "".join(
            c for c in anchor if c not in r'\/:*?"<>|'
        ).strip()[:20] or "anchor"
        with self._cfg_lock:
            od = self.output_dir
            tpl = self.filename_template
        try:
            fn = tpl.format(
                room_id=self.room_id, anchor=anchor, ts=ts,
                date=time.strftime("%Y-%m-%d"),
                segment=self.segment_index)
        except Exception:
            fn = f"{ts}_{anchor}_{self.room_id}.mp4"
        if not fn.lower().endswith(".mp4"):
            fn += ".mp4"
        rd = od / f"room_{self.room_id}"
        rd.mkdir(parents=True, exist_ok=True)
        full = rd / fn
        if full.exists():
            base, ext = os.path.splitext(fn)
            i = 2
            while True:
                c = rd / f"{base}_s{i}{ext}"
                if not c.exists():
                    full = c
                    break
                i += 1
        return full


# ============================================================
#  LiveRecorderManager
# ============================================================
class LiveRecorderManager:
    HEALTH_INTERVAL = 2.0

    def __init__(self):
        self._lock = threading.RLock()
        self._recorders = {}
        self._getters = {}
        self._shutdown = threading.Event()
        self._health_thread = threading.Thread(
            target=self._health_loop, daemon=True,
            name="recorder-health")
        self._health_thread.start()

    def _health_loop(self):
        while not self._shutdown.is_set():
            try:
                with self._lock:
                    recs = list(self._recorders.values())
                for rec in recs:
                    try:
                        rec.check_process_alive()
                    except Exception:
                        pass
            except Exception:
                pass
            self._shutdown.wait(self.HEALTH_INTERVAL)

    def get_recorder(self, room_id, anchor_name_getter=None):
        rid = int(room_id)
        with self._lock:
            if anchor_name_getter is not None:
                self._getters[rid] = anchor_name_getter
            rec = self._recorders.get(rid)
            if rec is not None:
                return rec
            task = ensure_room_config(rid)
            getter = self._getters.get(rid, anchor_name_getter)
            rec = LiveRecorder(rid, task, getter)
            self._recorders[rid] = rec
            log(f"房间 {rid} 录制器已创建"
                f"（{'已启用' if rec.enabled else '未启用'}）",
                "REC", show=False, room_id=rid)
            return rec

    def reload_room(self, room_id):
        rid = int(room_id)
        with self._lock:
            rec = self._recorders.get(rid)
            task = ensure_room_config(rid)
            if rec is not None:
                rec.update_config(task)
                log(f"房间 {rid} 配置已原地更新",
                    "REC", show=False, room_id=rid)
                return rec
            getter = self._getters.get(rid)
            rec = LiveRecorder(rid, task, getter)
            self._recorders[rid] = rec
            return rec

    def reload_all(self):
        with self._lock:
            rids = list(self._recorders.keys())
        for rid in rids:
            try:
                self.reload_room(rid)
            except Exception:
                pass

    def unregister_room(self, room_id):
        rid = int(room_id)
        with self._lock:
            rec = self._recorders.pop(rid, None)
            self._getters.pop(rid, None)
        if rec is not None:
            try:
                rec.stop_recording()
            except Exception:
                pass
            log(f"房间 {rid} 录制器已注销", "REC",
                show=False, room_id=rid)

    def stop_all(self):
        with self._lock:
            rs = list(self._recorders.values())
        for r in rs:
            try:
                r.stop_recording()
            except Exception:
                pass

    def shutdown(self):
        self._shutdown.set()
        self.stop_all()


recorder_manager = LiveRecorderManager()

# ★ 进程退出时确保清理所有 worker + ffmpeg
atexit.register(recorder_manager.shutdown)


# ============================================================
#  启动诊断
# ============================================================
try:
    _root = _resolve_program_root(verbose=True)
    _fp = _resolve_ffmpeg_path()
    if _fp:
        log(f"[REC] ffmpeg 已就绪: {_fp}", "REC")
    else:
        log_err(f"[REC] 未找到 bin/ffmpeg/{_EXE}，录制功能不可用")
        if _root:
            log_err(f"[REC] 程序根目录: {_root}")
            log_err(f"[REC] 请将 ffmpeg 放到: "
                    f"{_root / 'bin' / 'ffmpeg' / _EXE}")
except Exception as _e:
    log_err(f"[REC] 初始化检测异常: {_e}")