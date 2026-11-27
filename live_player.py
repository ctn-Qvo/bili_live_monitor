# -*- coding: utf-8 -*-
"""B 站直播流播放器 —— 基于 ffmpeg 子进程（不依赖 PyAV / 系统 FFmpeg）

★ 关键修复
  - stop() 时不再从主线程操作 sounddevice stream
    → 由音频线程在 finally 里自行 stop/close，杜绝 PortAudio 段错误（exit 255）
  - ffmpeg 子进程读 MJPEG/PCM 管道，UI 线程零阻塞
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from io import BytesIO
from pathlib import PurePosixPath

import tkinter as tk
from PIL import Image, ImageTk


PLAYURL_API = "https://api.live.bilibili.com/room/v1/Room/playUrl"
ROOM_INFO_API = "https://api.live.bilibili.com/room/v1/Room/get_info"
DANMUINFO_API = ("https://api.live.bilibili.com/xlive/web-room/v1/index/"
                 "getDanmuInfo")
REFERER = "https://live.bilibili.com/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")

QUALITY_LABELS = {
    10000: "原画",
    400: "蓝光",
    250: "超清",
    150: "高清",
    80: "流畅",
}

# ── 播放参数 ───────────────────────────────────────────────
_FRAME_QUEUE_MAX = 60
_FIRST_FRAME_DECODE_TIMEOUT = 20.0
_FIRST_FRAME_RENDER_TIMEOUT = 6.0
_VIDEO_STALL_TIMEOUT = 4.0
_VIDEO_RENDER_STALL_TIMEOUT = 3.0
_LINE_OPEN_TIMEOUT = 20.0
_URL_CACHE_TTL = 300
_DEFAULT_AUDIO_SR = 44100
_DEFAULT_AUDIO_CH = 2
_AUDIO_RING_MS = 800
_AUDIO_BLOCKSIZE = 0


# ============================================================
#  ffmpeg 定位与压缩包自动解压（只查 bin/ffmpeg/）
# ============================================================
_FFMPEG_EXE = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
_FFMPEG_CACHE = {"path": None, "scanned": False}


def _extract_bundled_ffmpeg(directory):
    """检测到 ffmpeg.zip 时，解压 ffmpeg 可执行文件及其同目录 DLL。"""
    directory = os.path.abspath(directory)
    executable = os.path.join(directory, _FFMPEG_EXE)
    archive = os.path.join(directory, "ffmpeg.zip")

    # 已解压完成时不覆盖现有文件。
    if os.path.isfile(executable) or not os.path.isfile(archive):
        return

    def member_path(member):
        return PurePosixPath(member.filename.replace("\\", "/"))

    try:
        with zipfile.ZipFile(archive) as package:
            files = [item for item in package.infolist() if not item.is_dir()]
            binaries = [
                item for item in files
                if member_path(item).name.casefold() == _FFMPEG_EXE.casefold()
            ]

            if len(binaries) != 1:
                print(
                    f"[FFmpeg] {archive} 中找到 {len(binaries)} 个 "
                    f"{_FFMPEG_EXE}，请检查压缩包内容。",
                    flush=True,
                )
                return

            binary = binaries[0]
            binary_parent = member_path(binary).parent

            # FFmpeg 发行包可能需要同目录 DLL，一并解压。
            members = [
                item for item in files
                if member_path(item).parent == binary_parent
                and (
                    item is binary
                    or member_path(item).suffix.casefold() == ".dll"
                )
            ]

            os.makedirs(directory, exist_ok=True)

            # 先完整读取到临时目录，避免 ZIP 校验失败时留下半个 exe。
            with tempfile.TemporaryDirectory(
                prefix=".ffmpeg-extract-",
                dir=directory,
            ) as staging:
                staged_files = []

                for item in members:
                    filename = member_path(item).name
                    if (
                        not filename
                        or filename in (".", "..")
                        or "/" in filename
                        or "\\" in filename
                        or ":" in filename
                    ):
                        raise ValueError(
                            f"压缩包内包含无效文件名：{filename!r}"
                        )

                    staged = os.path.join(staging, filename)
                    with package.open(item) as source, open(staged, "wb") as target:
                        shutil.copyfileobj(source, target)

                    staged_files.append(
                        (staged, os.path.join(directory, filename))
                    )

                # 先安装 DLL，最后安装 ffmpeg.exe。
                staged_files.sort(
                    key=lambda pair: os.path.basename(pair[1]).casefold()
                    == _FFMPEG_EXE.casefold()
                )

                for staged, target in staged_files:
                    if os.path.exists(target):
                        continue
                    try:
                        os.replace(staged, target)
                    except OSError:
                        # 另一个程序实例可能刚刚完成了解压。
                        if not os.path.isfile(target):
                            raise

        if os.path.isfile(executable):
            print(f"[FFmpeg] 已自动解压：{executable}", flush=True)

    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        print(f"[FFmpeg] 自动解压失败：{exc}", flush=True)


def _find_ffmpeg_binary(force=False):
    if _FFMPEG_CACHE["scanned"] and not force:
        return _FFMPEG_CACHE["path"]

    starts = []
    try:
        starts.append(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    try:
        starts.append(os.getcwd())
    except Exception:
        pass
    try:
        import sys as _sys
        starts.append(os.path.dirname(os.path.abspath(_sys.argv[0])))
    except Exception:
        pass

    seen = set()
    for start in starts:
        cur = start
        for _ in range(10):
            key = cur.lower() if os.name == "nt" else cur
            if key in seen:
                break
            seen.add(key)

            ffmpeg_dir = os.path.join(cur, "bin", "ffmpeg")
            candidate = os.path.join(ffmpeg_dir, _FFMPEG_EXE)

            if not os.path.isfile(candidate):
                _extract_bundled_ffmpeg(ffmpeg_dir)

            if os.path.isfile(candidate):
                _FFMPEG_CACHE["path"] = candidate
                _FFMPEG_CACHE["scanned"] = True
                return candidate

            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

    _FFMPEG_CACHE["path"] = None
    _FFMPEG_CACHE["scanned"] = True
    return None


def _subprocess_kwargs():
    kw = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kw["creationflags"] = flag
    return kw


def _spawn_ffmpeg(args):
    ffmpeg = _find_ffmpeg_binary()
    if not ffmpeg:
        raise RuntimeError(
            f"未找到 bin/ffmpeg/{_FFMPEG_EXE}，"
            f"请将 ffmpeg 放到程序目录的 bin/ffmpeg/ 下")
    cmd = [ffmpeg] + list(args)
    return subprocess.Popen(cmd, **_subprocess_kwargs())


def _terminate_proc(proc, timeout=1.0):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=timeout)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass


# ============================================================
#  音频环形缓冲
# ============================================================
class _AudioRing:
    def __init__(self, max_bytes):
        self._buf = bytearray()
        self._max = max(1, int(max_bytes))
        self._lock = threading.Lock()

    def write(self, data):
        if not data:
            return
        with self._lock:
            if len(data) > self._max:
                data = data[-self._max:]
            space = self._max - len(self._buf)
            if len(data) > space:
                drop = len(data) - space
                del self._buf[:drop]
            self._buf.extend(data)

    def read(self, n):
        if n <= 0:
            return b""
        with self._lock:
            if not self._buf:
                return b""
            take = min(n, len(self._buf))
            data = bytes(self._buf[:take])
            del self._buf[:take]
            return data

    def clear(self):
        with self._lock:
            self._buf.clear()

    def size(self):
        with self._lock:
            return len(self._buf)


# ============================================================
#  音频设备探测
# ============================================================
_PROBED_AUDIO = None
_PROBED_AUDIO_OK = False
_PROBE_LOCK = threading.Lock()


def _query_audio_device(force=False):
    global _PROBED_AUDIO, _PROBED_AUDIO_OK
    with _PROBE_LOCK:
        if _PROBED_AUDIO_OK and not force:
            return _PROBED_AUDIO
        try:
            import sounddevice as sd
        except ImportError:
            _PROBED_AUDIO = None
            _PROBED_AUDIO_OK = False
            return None
        try:
            dev = sd.query_devices(kind="output")
            default_sr = float(dev.get("default_samplerate",
                                        _DEFAULT_AUDIO_SR))
            max_ch = int(dev.get("max_output_channels",
                                  _DEFAULT_AUDIO_CH))
            if default_sr <= 0:
                default_sr = _DEFAULT_AUDIO_SR
            if max_ch <= 0:
                _PROBED_AUDIO = None
                _PROBED_AUDIO_OK = False
                return None
            channels = 2 if max_ch >= 2 else 1
            samplerate = int(round(default_sr))
            if samplerate <= 0:
                samplerate = _DEFAULT_AUDIO_SR
            result = (samplerate, channels, None)
            _PROBED_AUDIO = result
            _PROBED_AUDIO_OK = True
            return result
        except Exception:
            _PROBED_AUDIO = None
            _PROBED_AUDIO_OK = False
            return None


def prewarm_audio():
    return _query_audio_device(force=False)


def prewarm_all_rooms(room_ids, qn=10000, platform_="web", on_done=None):
    ids = list(room_ids)
    total = len(ids)

    def _worker():
        ok = 0
        for rid in ids:
            try:
                url_provider.fetch_sync(rid, qn=qn, platform_=platform_)
                ok += 1
            except Exception:
                pass
        if on_done:
            try:
                on_done(ok, total)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True,
                     name="url-prewarm").start()


# ============================================================
#  URL 提供者
# ============================================================
class StreamURLProvider:
    _MAX_ENTRIES = 200
    _CLEAN_INTERVAL = 60

    def __init__(self):
        self._lock = threading.RLock()
        self._cache = {}
        self._prefetching = set()
        self._cleaner_started = False
        self._ensure_cleaner()

    def _ensure_cleaner(self):
        if self._cleaner_started:
            return
        self._cleaner_started = True

        def _loop():
            while True:
                try:
                    time.sleep(self._CLEAN_INTERVAL)
                    self._clean_expired()
                except Exception:
                    pass

        threading.Thread(target=_loop, daemon=True,
                         name="url-cleaner").start()

    def _clean_expired(self):
        now = time.time()
        with self._lock:
            dead = [k for k, e in self._cache.items()
                    if now - e.get("ts", 0) > _URL_CACHE_TTL]
            for k in dead:
                self._cache.pop(k, None)
            if len(self._cache) > self._MAX_ENTRIES:
                items = sorted(
                    self._cache.items(),
                    key=lambda x: x[1].get("last_access",
                                            x[1].get("ts", 0)))
                drop = len(self._cache) - int(self._MAX_ENTRIES * 0.7)
                for k, _ in items[:drop]:
                    self._cache.pop(k, None)

    @staticmethod
    def _cache_key(room_id, qn, platform_):
        return (int(room_id), int(qn), str(platform_))

    def get_cached(self, room_id, qn, platform_):
        key = self._cache_key(room_id, qn, platform_)
        now = time.time()
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            if now - entry["ts"] > _URL_CACHE_TTL:
                self._cache.pop(key, None)
                return None
            entry["last_access"] = now
            return dict(entry)

    def fetch_sync(self, room_id, qn=10000, platform_="web"):
        cached = self.get_cached(room_id, qn, platform_)
        if cached:
            return cached
        info = fetch_stream_urls(room_id, qn=qn, platform_=platform_)
        entry = {
            "urls": list(info.get("urls", [])),
            "format": info.get("format", "flv"),
            "quality": info.get("quality", qn),
            "accept_quality": info.get("accept_quality", []) or [],
            "quality_description":
                info.get("quality_description", []) or [],
            "ts": time.time(),
            "last_access": time.time(),
        }
        if not entry["urls"]:
            raise RuntimeError("接口返回空线路列表")
        key = self._cache_key(room_id, qn, platform_)
        with self._lock:
            self._cache[key] = entry
            if len(self._cache) > self._MAX_ENTRIES:
                items = sorted(
                    self._cache.items(),
                    key=lambda x: x[1].get("last_access", 0))
                drop = len(self._cache) - int(self._MAX_ENTRIES * 0.7)
                for k, _ in items[:drop]:
                    if k != key:
                        self._cache.pop(k, None)
        return dict(entry)

    def prefetch_async(self, room_id, qn=10000, platform_="web",
                       on_done=None):
        cached = self.get_cached(room_id, qn, platform_)
        if cached:
            if on_done:
                try:
                    on_done(cached, None)
                except Exception:
                    pass
            return
        key = self._cache_key(room_id, qn, platform_)
        with self._lock:
            if key in self._prefetching:
                return
            self._prefetching.add(key)

        def _worker():
            err = None
            result = None
            try:
                result = self.fetch_sync(room_id, qn=qn,
                                          platform_=platform_)
            except Exception as e:
                err = e
            finally:
                with self._lock:
                    self._prefetching.discard(key)
            if on_done:
                try:
                    on_done(result, err)
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    def clear(self):
        with self._lock:
            self._cache.clear()

    def get_stats(self):
        with self._lock:
            return {"entries": len(self._cache),
                    "prefetching": len(self._prefetching)}


# ============================================================
#  接口
# ============================================================
def _http_get_json(url, params=None, extra_headers=None):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": UA, "Referer": REFERER}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_real_room_id(short_room_id):
    return int(short_room_id)


def fetch_danmu_info(real_room_id):
    data = _http_get_json(DANMUINFO_API, {"id": real_room_id})
    if data.get("code") != 0:
        raise RuntimeError(
            f"getDanmuInfo 接口错误: code={data.get('code')} "
            f"message={data.get('message')}")
    return data["data"]


def fetch_stream_urls(room_id, qn=10000, platform_="web"):
    params = {"cid": room_id, "qn": qn, "platform": platform_}
    data = _http_get_json(PLAYURL_API, params)
    if data.get("code") != 0:
        raise RuntimeError(
            f"playUrl 接口错误: code={data.get('code')} "
            f"message={data.get('message')}")
    d = data.get("data", {})
    durl = d.get("durl", []) or []
    urls_sorted = []
    for item in durl:
        u = item.get("url", "")
        if not u:
            continue
        order = item.get("order", 0) or 0
        urls_sorted.append((order, u))
    urls_sorted.sort(key=lambda x: x[0])
    urls = [u for _, u in urls_sorted]
    if not urls:
        raise RuntimeError("接口返回 durl 为空，房间可能未开播")
    first_path = urls[0].split("?")[0].lower()
    fmt = "m3u8" if first_path.endswith(".m3u8") else "flv"
    return {
        "quality": d.get("current_quality", qn),
        "accept_quality": d.get("accept_quality", []) or [],
        "quality_description": d.get("quality_description", []) or [],
        "format": fmt,
        "urls": urls,
        "line_count": len(urls),
    }


# ============================================================
#  MJPEG 帧解析
# ============================================================
def _parse_mjpeg_frames(stdout, on_frame, stop_evt, session_id_getter,
                        session_id):
    buf = bytearray()
    max_buf = 8 * 1024 * 1024
    try:
        while not stop_evt.is_set() and session_id == session_id_getter():
            chunk = stdout.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_buf:
                del buf[:len(buf) - max_buf]
            while True:
                soi = buf.find(b"\xff\xd8")
                if soi < 0:
                    break
                eoi = buf.find(b"\xff\xd9", soi + 2)
                if eoi < 0:
                    if soi > 0:
                        del buf[:soi]
                    break
                frame_bytes = bytes(buf[soi:eoi + 2])
                del buf[:eoi + 2]
                try:
                    on_frame(frame_bytes)
                except Exception:
                    pass
    except Exception:
        pass


# ============================================================
#  播放器
# ============================================================
class PyAVPlayer:
    """播放器（对外 API 与原来一致，内部使用 ffmpeg 子进程）。"""

    def __init__(self, canvas):
        self.canvas = canvas

        self._playing = False
        self._stop_evt = threading.Event()

        self._session_lock = threading.Lock()
        self._session_id = 0

        self._video_process = None
        self._audio_process = None

        self._frame_queue = deque(maxlen=_FRAME_QUEUE_MAX)
        self._frame_lock = threading.Lock()

        self._audio_ring = None
        self._sd_stream = None
        self._has_audio = False
        self._audio_sr = _DEFAULT_AUDIO_SR
        self._audio_ch = _DEFAULT_AUDIO_CH
        self._audio_bytes_per_frame = self._audio_ch * 2

        self._video_reader_thread = None
        self._audio_reader_thread = None
        self._audio_thread = None
        self._watchdog_thread = None

        self._urls = []
        self._current_url_idx = 0

        self._photo = None
        self._canvas_image_id = None
        self._last_canvas_size = None

        self._dropped = 0
        self._rendered = 0
        self._decoded_video = 0
        self._decoded_audio = 0
        self._underflows = 0
        self._render_errors = 0
        self._decode_errors = 0

        self._decode_start_time = 0.0
        self._first_decode_time = 0.0
        self._last_decode_time = 0.0
        self._last_render_time = 0.0

        self._first_frame_decoded_evt = threading.Event()
        self._first_frame_rendered_evt = threading.Event()
        self._first_render_timeout_reported = False

        self._reconnect_lock = threading.Lock()
        self._reconnecting = False
        self._last_reconnect_at = 0.0
        self._reconnect_count = 0

        self.on_status = None
        self.on_error = None
        self.on_stream_ended = None

    def _new_session(self):
        with self._session_lock:
            self._session_id += 1
            return self._session_id

    def _get_session(self):
        with self._session_lock:
            return self._session_id

    # ==========================================================
    #  开始播放
    # ==========================================================
    def play(self, urls):
        self.stop()
        if isinstance(urls, str):
            all_urls = [urls]
        else:
            all_urls = [u for u in (urls or []) if u]
        if not all_urls:
            self._playing = False
            self._notify_error("没有可用的流 URL")
            return

        if not _find_ffmpeg_binary():
            self._playing = False
            self._notify_error(
                f"未找到 bin/ffmpeg/{_FFMPEG_EXE}，无法播放")
            return

        self._urls = list(all_urls)
        self._playing = True
        self._reconnect_count = 0
        session_id = self._get_session()

        probed = _query_audio_device(force=not _PROBED_AUDIO_OK)
        if probed:
            self._audio_sr, self._audio_ch, _ = probed
            self._audio_bytes_per_frame = self._audio_ch * 2
        else:
            self._has_audio = False
            self._audio_sr = _DEFAULT_AUDIO_SR
            self._audio_ch = _DEFAULT_AUDIO_CH

        last_err = None
        for idx in range(len(self._urls)):
            if self._stop_evt.is_set() or \
                    session_id != self._get_session():
                self._playing = False
                return
            try:
                self._try_open_url(idx)
                self._notify_status(
                    f"已连接线路 {idx + 1}/{len(self._urls)}", "ok")
                return
            except Exception as e:
                last_err = e
                self._notify_status(
                    f"线路 {idx + 1}/{len(self._urls)} 失败: {e}", "warn")
                self._kill_processes()
                continue

        self._playing = False
        self._notify_error(
            f"全部 {len(self._urls)} 条线路都失败: {last_err}"
            if last_err else f"全部 {len(self._urls)} 条线路都失败")

    def switch_line(self, index):
        if index < 0 or index >= len(self._urls):
            return False
        if not self._urls:
            return False
        if index == self._current_url_idx and self._playing:
            return True
        self._notify_status(
            f"正在切换到线路 {index + 1}/{len(self._urls)}...", "info")
        self._stop_threads_and_processes()
        session_id = self._get_session()
        try:
            self._try_open_url(index)
            return True
        except Exception as e:
            self._notify_error(f"切换到线路 {index + 1} 失败: {e}")
            self._playing = False
            return False

    def set_urls(self, urls):
        self._urls = list(urls)

    # ==========================================================
    #  打开单条线路
    # ==========================================================
    def _try_open_url(self, idx):
        url = self._urls[idx]
        self._current_url_idx = idx

        with self._frame_lock:
            self._frame_queue.clear()
        self._first_frame_decoded_evt.clear()
        self._first_frame_rendered_evt.clear()
        self._first_render_timeout_reported = False
        self._decode_start_time = time.monotonic()
        self._first_decode_time = 0.0
        self._last_decode_time = 0.0
        self._last_render_time = 0.0
        self._has_audio = _PROBED_AUDIO_OK

        session_id = self._get_session()

        # 视频 ffmpeg
        video_args = [
            "-loglevel", "error",
            "-re",
            "-rw_timeout", "15000000",
            "-user_agent", UA,
            "-headers",
            f"Referer: {REFERER}\r\nOrigin: https://live.bilibili.com\r\n",
            "-i", url,
            "-an",
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "-q:v", "2",
            "-",
        ]
        self._video_process = _spawn_ffmpeg(video_args)

        self._video_reader_thread = threading.Thread(
            target=self._video_pipe_loop,
            args=(session_id, self._stop_evt, self._video_process.stdout),
            daemon=True, name=f"vpipe-{session_id}")
        self._video_reader_thread.start()

        if not self._first_frame_decoded_evt.wait(
                timeout=_FIRST_FRAME_DECODE_TIMEOUT):
            code = self._video_process.poll()
            _terminate_proc(self._video_process)
            self._video_process = None
            if code is not None:
                raise RuntimeError(f"ffmpeg 异常退出 code={code}")
            raise RuntimeError(
                f"首帧超时（{_FIRST_FRAME_DECODE_TIMEOUT}s）")

        # 音频 ffmpeg
        if self._has_audio:
            try:
                audio_args = [
                    "-loglevel", "quiet",
                    "-re",
                    "-rw_timeout", "15000000",
                    "-user_agent", UA,
                    "-headers",
                    f"Referer: {REFERER}\r\n"
                    f"Origin: https://live.bilibili.com\r\n",
                    "-i", url,
                    "-vn",
                    "-f", "s16le",
                    "-acodec", "pcm_s16le",
                    "-ar", str(int(self._audio_sr)),
                    "-ac", str(int(self._audio_ch)),
                    "-",
                ]
                self._audio_process = _spawn_ffmpeg(audio_args)
                self._audio_reader_thread = threading.Thread(
                    target=self._audio_pipe_loop,
                    args=(session_id, self._stop_evt,
                          self._audio_process.stdout),
                    daemon=True, name=f"apipe-{session_id}")
                self._audio_reader_thread.start()
            except Exception as e:
                self._has_audio = False
                self._notify_status(
                    f"音频进程启动失败，仅播放视频: {e}", "warn")
                self._audio_process = None

        if self._has_audio:
            self._audio_thread = threading.Thread(
                target=self._audio_loop,
                args=(session_id, self._stop_evt),
                daemon=True, name=f"audio-{session_id}")
            self._audio_thread.start()

        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            args=(session_id, self._stop_evt),
            daemon=True, name=f"watchdog-{session_id}")
        self._watchdog_thread.start()

    # ==========================================================
    #  进程生命周期
    # ==========================================================
    def _kill_processes(self):
        vp = self._video_process
        ap = self._audio_process
        self._video_process = None
        self._audio_process = None
        if vp is not None:
            _terminate_proc(vp)
        if ap is not None:
            _terminate_proc(ap)

    def _stop_threads_and_processes(self):
        """★ 关键：不在主线程操作 sounddevice stream。
        只置空引用，音频线程持局部引用自行 close。
        """
        self._new_session()
        try:
            self._stop_evt.set()
        except Exception:
            pass

        old_threads = [
            self._video_reader_thread,
            self._audio_reader_thread,
            self._audio_thread,
            self._watchdog_thread,
        ]
        old_vp = self._video_process
        old_ap = self._audio_process

        self._video_reader_thread = None
        self._audio_reader_thread = None
        self._audio_thread = None
        self._watchdog_thread = None
        self._video_process = None
        self._audio_process = None
        # ★ 不操作 sd_stream，只置空引用
        self._sd_stream = None
        self._audio_ring = None

        def _cleanup():
            if old_vp is not None:
                _terminate_proc(old_vp)
            if old_ap is not None:
                _terminate_proc(old_ap)
            for t in old_threads:
                if t and t.is_alive():
                    try:
                        t.join(timeout=3.0)
                    except Exception:
                        pass

        threading.Thread(target=_cleanup, daemon=True,
                         name="player-cleanup").start()

        self._stop_evt = threading.Event()
        with self._frame_lock:
            self._frame_queue.clear()

    # ==========================================================
    #  视频读线程
    # ==========================================================
    def _video_pipe_loop(self, session_id, stop_evt, stdout):
        def on_frame(frame_bytes):
            self._on_mjpeg_frame(frame_bytes)

        _parse_mjpeg_frames(
            stdout, on_frame, stop_evt,
            self._get_session, session_id)

        try:
            stdout.close()
        except Exception:
            pass

        if not stop_evt.is_set() and session_id == self._get_session():
            self._request_reconnect("视频流结束")

    def _on_mjpeg_frame(self, frame_bytes):
        now_mono = time.monotonic()
        try:
            bio = BytesIO(frame_bytes)
            pil_img = Image.open(bio)
            pil_img.load()
            if pil_img.mode != "RGB":
                pil_img = pil_img.convert("RGB")
        except Exception:
            self._decode_errors += 1
            return

        with self._frame_lock:
            self._frame_queue.append(pil_img)
            self._decoded_video += 1

        if self._first_decode_time == 0.0:
            self._first_decode_time = now_mono
        self._last_decode_time = now_mono
        if not self._first_frame_decoded_evt.is_set():
            self._first_frame_decoded_evt.set()

    # ==========================================================
    #  音频读线程
    # ==========================================================
    def _audio_pipe_loop(self, session_id, stop_evt, stdout):
        bpf = self._audio_bytes_per_frame
        chunk_size = max(4096, bpf * 128)
        try:
            while not stop_evt.is_set() and \
                    session_id == self._get_session():
                data = stdout.read(chunk_size)
                if not data:
                    break
                ring = self._audio_ring
                if ring is not None:
                    ring.write(data)
                    self._decoded_audio += 1
        except Exception:
            pass
        finally:
            try:
                stdout.close()
            except Exception:
                pass

    # ==========================================================
    #  音频播放线程（唯一持有 sd.stream 引用的线程）
    # ==========================================================
    def _audio_loop(self, session_id, stop_evt):
        if session_id != self._get_session():
            return
        if not self._has_audio:
            return
        try:
            import sounddevice as sd
        except ImportError:
            self._has_audio = False
            self._notify_status("未安装 sounddevice，音频静音", "warn")
            return

        sr = int(self._audio_sr) if self._audio_sr > 0 \
            else _DEFAULT_AUDIO_SR
        ch = int(self._audio_ch)
        if ch not in (1, 2):
            ch = 2
        bytes_per_frame = ch * 2
        self._audio_bytes_per_frame = bytes_per_frame

        ring_bytes = int(sr * bytes_per_frame * _AUDIO_RING_MS / 1000)
        ring = _AudioRing(ring_bytes)
        self._audio_ring = ring
        stopped = threading.Event()

        def _callback(outdata, frames, time_info, status):
            try:
                if stopped.is_set() or stop_evt.is_set() or \
                        session_id != self._get_session():
                    outdata[:] = b"\x00" * (frames * bytes_per_frame)
                    return
                needed = frames * bytes_per_frame
                data = ring.read(needed)
                if len(data) < needed:
                    outdata[:] = data + b"\x00" * (needed - len(data))
                    self._underflows += 1
                else:
                    outdata[:] = data
            except Exception:
                try:
                    outdata[:] = b"\x00" * (frames * bytes_per_frame)
                except Exception:
                    pass

        stream = None
        try:
            stream = sd.RawOutputStream(
                samplerate=sr, channels=ch, dtype="int16",
                blocksize=_AUDIO_BLOCKSIZE, callback=_callback)
            self._sd_stream = stream
            stream.start()
            self._notify_status(f"音频已启用：{sr}Hz / {ch}ch", "ok")
        except Exception as e:
            self._has_audio = False
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            if self._sd_stream is stream:
                self._sd_stream = None
            if self._audio_ring is ring:
                self._audio_ring = None
            ring.clear()
            self._notify_status(
                f"音频设备打开失败，视频继续播放: {e}", "warn")
            return

        try:
            while not stop_evt.wait(0.5):
                if session_id != self._get_session():
                    break
        finally:
            stopped.set()
            # ★ 唯一的 sd stream 关闭点：当前线程自己持有引用
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
            if self._sd_stream is stream:
                self._sd_stream = None
            if self._audio_ring is ring:
                self._audio_ring = None
            ring.clear()

    # ==========================================================
    #  Watchdog
    # ==========================================================
    def _watchdog_loop(self, session_id, stop_evt):
        while not stop_evt.wait(1.0):
            if session_id != self._get_session():
                return
            now = time.monotonic()

            vp = self._video_process
            if vp is not None and vp.poll() is not None:
                if not stop_evt.is_set():
                    self._notify_status(
                        f"视频进程退出 code={vp.returncode}，尝试切线路",
                        "warn")
                    self._request_reconnect("ffmpeg 退出")
                    return

            if not self._first_frame_decoded_evt.is_set():
                if self._decode_start_time > 0 and \
                        now - self._decode_start_time > \
                        _FIRST_FRAME_DECODE_TIMEOUT:
                    self._notify_error("首帧解码超时")
                    self._request_reconnect("首帧解码超时")
                    return
                continue

            if not self._first_frame_rendered_evt.is_set() and \
                    not self._first_render_timeout_reported:
                if self._first_decode_time > 0 and \
                        now - self._first_decode_time > \
                        _FIRST_FRAME_RENDER_TIMEOUT:
                    self._first_render_timeout_reported = True
                    self._notify_status("首帧渲染超时，尝试切线路", "warn")
                    self._request_reconnect("首帧渲染超时")
                    return

            if self._last_decode_time > 0 and \
                    now - self._last_decode_time > _VIDEO_STALL_TIMEOUT:
                self._notify_status("视频解码停止，尝试切线路", "warn")
                self._request_reconnect("视频解码停止")
                return

            if self._last_render_time > 0 and \
                    now - self._last_render_time > \
                    _VIDEO_RENDER_STALL_TIMEOUT:
                self._notify_status("视频渲染停止，尝试切线路", "warn")
                self._request_reconnect("视频渲染停止")
                return

    # ==========================================================
    #  自动重连
    # ==========================================================
    def _request_reconnect(self, reason):
        with self._reconnect_lock:
            if self._reconnecting or self._stop_evt.is_set():
                return
            now = time.monotonic()
            backoff = min(30.0, 2.0 ** self._reconnect_count)
            if now - self._last_reconnect_at < backoff:
                return
            self._last_reconnect_at = now
            self._reconnect_count += 1
            self._reconnecting = True
        if not self._stop_evt.is_set():
            self._notify_status(f"检测到 {reason}，尝试恢复", "warn")
        threading.Thread(
            target=self._reconnect_worker, args=(reason,),
            daemon=True, name="reconnect").start()

    def _reconnect_worker(self, reason):
        try:
            if self._stop_evt.is_set():
                return
            urls = list(self._urls)
            n = len(urls)
            if n == 0:
                self._playing = False
                self._notify_error(f"{reason}：无可用线路")
                return
            current = self._current_url_idx
            for offset in range(1, n + 1):
                if not self._playing:
                    return
                next_idx = (current + offset) % n
                self._stop_threads_and_processes()
                session_id = self._get_session()
                if not self._playing:
                    return
                try:
                    self._try_open_url(next_idx)
                    if self._playing:
                        self._notify_status(
                            f"已恢复线路 {next_idx + 1}/{n}", "ok")
                        with self._reconnect_lock:
                            self._reconnect_count = 0
                        return
                except Exception:
                    self._kill_processes()
                    continue
            self._playing = False
            self._notify_error(f"{reason}：全部线路无法恢复")
            self._notify_stream_ended()
        finally:
            with self._reconnect_lock:
                self._reconnecting = False

    # ==========================================================
    #  UI 渲染
    # ==========================================================
    def update_canvas(self):
        if not self._playing or self._stop_evt.is_set():
            return
        frame = None
        with self._frame_lock:
            if self._frame_queue:
                frame = self._frame_queue.popleft()
        if frame is None:
            return
        ok = self._render_frame(frame)
        if ok:
            self._last_render_time = time.monotonic()
            if not self._first_frame_rendered_evt.is_set():
                self._first_frame_rendered_evt.set()

    def _render_frame(self, pil_img):
        try:
            cw = self.canvas.winfo_width()
            ch = self.canvas.winfo_height()
            if cw <= 1 or ch <= 1:
                cw, ch = 640, 360
            iw, ih = pil_img.size
            scale = min(cw / iw, ch / ih)
            nw = max(1, int(iw * scale))
            nh = max(1, int(ih * scale))
            if (nw, nh) != (iw, ih):
                pil_img = pil_img.resize((nw, nh), Image.BILINEAR)
            self._photo = ImageTk.PhotoImage(pil_img)
            self.canvas.delete("live_frame")
            self._canvas_image_id = self.canvas.create_image(
                cw // 2, ch // 2, anchor=tk.CENTER,
                image=self._photo, tags="live_frame")
            self._last_canvas_size = (cw, ch)
            self._rendered += 1
            return True
        except Exception:
            self._render_errors += 1
            return False

    # ==========================================================
    #  停止
    # ==========================================================
    def stop(self):
        self._playing = False
        self._stop_threads_and_processes()
        self._has_audio = False
        try:
            if self.canvas is not None and self.canvas.winfo_exists():
                self.canvas.delete("live_frame")
        except Exception:
            pass
        self._canvas_image_id = None
        self._last_canvas_size = None
        self._photo = None

    # ==========================================================
    #  查询
    # ==========================================================
    def is_playing(self):
        return self._playing

    @property
    def current_url_index(self):
        return self._current_url_idx

    @property
    def total_urls(self):
        return len(self._urls)

    @property
    def has_audio(self):
        return self._has_audio

    @property
    def urls(self):
        return list(self._urls)

    def get_stats(self):
        with self._frame_lock:
            fq = len(self._frame_queue)
        return {
            "playing": self._playing,
            "has_audio": self._has_audio,
            "frame_q": fq,
            "decoded_video": self._decoded_video,
            "decoded_audio": self._decoded_audio,
            "rendered": self._rendered,
            "underflows": self._underflows,
            "render_errors": self._render_errors,
            "decode_errors": self._decode_errors,
            "line": self._current_url_idx + 1,
            "total_lines": len(self._urls),
            "audio_sr": self._audio_sr,
            "audio_ch": self._audio_ch,
            "session": self._get_session(),
        }

    def _notify_status(self, text, color="info"):
        if self.on_status:
            try:
                self.on_status(text, color)
            except Exception:
                pass

    def _notify_error(self, msg):
        if self.on_error:
            try:
                self.on_error(msg)
            except Exception:
                pass

    def _notify_stream_ended(self):
        if self.on_stream_ended:
            try:
                self.on_stream_ended()
            except Exception:
                pass


url_provider = StreamURLProvider()
