#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# avatar_cache.py
"""头像磁盘 + 内存缓存（统一 RGBA 模式，杜绝色块）

v3 优化：
  1) 内存 LRU + 定时清理
  2) 磁盘 LRU + 定时清理（容量 / 文件数 / 过期）
  3) 原子写（.tmp -> os.replace），避免半截文件
  4) get_stats() 便于监控
  5) 磁盘文件 5 天后自动删除（_DISK_MAX_AGE = 5 天）
  6) URL 归一化：http:// 与 https:// 视为同一资源
"""
import io
import hashlib
import os
import threading
import time
import urllib.request
from pathlib import Path
from PIL import Image

CACHE_DIR = Path("cache") / "avatars"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

AVATAR_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 Chrome/120 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# ---------- 缓存参数 ----------
_MEM_MAX = 300                              # 内存最多 300 张
_MEM_TRIM_RATIO = 0.25                      # 清理时砍掉 25%
_MEM_CLEAN_INTERVAL = 300                   # 内存清理间隔（秒）
_DISK_MAX_BYTES = 200 * 1024 * 1024         # 磁盘上限 200MB
_DISK_MAX_FILES = 3000                      # 磁盘最多文件数
_DISK_TRIM_RATIO = 0.7                      # 清理后保留 70%
_DISK_MAX_AGE = 5 * 86400                   # ★ 5 天未修改则删除
_DISK_CLEAN_INTERVAL = 600                  # 磁盘清理节流（秒）

_mem_pil = {}
_mem_lru = {}                               # url -> 最后访问时间
_mem_lock = threading.RLock()

_cleaner_started = False
_cleaner_lock = threading.Lock()
_last_disk_clean = 0.0


def _key(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def _disk_path(url: str) -> Path:
    return CACHE_DIR / (_key(url) + ".png")


def _normalize(url: str) -> str:
    """统一 http:// -> https://，避免同一资源产生两份缓存。"""
    if not url:
        return url
    try:
        if url.startswith("http://"):
            return "https://" + url[7:]
    except Exception:
        pass
    return url


def _to_rgba(img):
    """统一为 RGBA；失败则退回 RGB；再失败返回 None。"""
    try:
        if img.mode == "RGBA":
            return img
        if img.mode in ("RGB", "P", "LA", "L", "1", "CMYK", "YCbCr"):
            return img.convert("RGBA")
        return img.convert("RGBA")
    except Exception:
        try:
            return img.convert("RGB")
        except Exception:
            return None


def _trim_mem(force=False):
    """内存 LRU 清理"""
    with _mem_lock:
        n = len(_mem_pil)
        if n <= _MEM_MAX and not force:
            return
        drop = max(1, int(_MEM_MAX * _MEM_TRIM_RATIO))
        if force and n > 0:
            drop = max(1, int(n * _MEM_TRIM_RATIO))
        old = sorted(_mem_lru.items(), key=lambda x: x[1])[:drop]
        for k, _ in old:
            _mem_pil.pop(k, None)
            _mem_lru.pop(k, None)


def _clean_disk(force=False):
    """磁盘 LRU + 过期清理。

    - force=False：受 _DISK_CLEAN_INTERVAL 节流
    - force=True ：立即执行（但仍只删除真正过期的文件）
    """
    global _last_disk_clean
    try:
        now = time.time()
        if not force:
            if now - _last_disk_clean < _DISK_CLEAN_INTERVAL:
                return

        files = []
        total = 0
        for f in CACHE_DIR.glob("*.png"):
            try:
                st = f.stat()
                files.append([f, st.st_mtime, st.st_size])
                total += st.st_size
            except Exception:
                continue

        # 1) 删过期（5 天未修改）
        keep = []
        for item in files:
            f, mtime, size = item
            if now - mtime > _DISK_MAX_AGE:
                try:
                    f.unlink()
                    total -= size
                    continue
                except Exception:
                    pass
            keep.append(item)
        files = keep

        # 2) 超容量 / 文件数 → 删最旧
        need_trim = (total > _DISK_MAX_BYTES or
                     len(files) > _DISK_MAX_FILES)
        if need_trim:
            files.sort(key=lambda x: x[1])  # 旧 -> 新
            target_bytes = int(_DISK_MAX_BYTES * _DISK_TRIM_RATIO)
            target_files = int(_DISK_MAX_FILES * _DISK_TRIM_RATIO)
            while files and (total > target_bytes or
                             len(files) > target_files):
                f, _mtime, size = files.pop(0)
                try:
                    f.unlink()
                    total -= size
                except Exception:
                    pass
        _last_disk_clean = now
    except Exception:
        pass


def _cleaner_loop():
    while True:
        try:
            time.sleep(_MEM_CLEAN_INTERVAL)
            _trim_mem()
            if time.time() - _last_disk_clean > _DISK_CLEAN_INTERVAL:
                _clean_disk()
        except Exception:
            pass


def _ensure_cleaner():
    global _cleaner_started
    with _cleaner_lock:
        if _cleaner_started:
            return
        _cleaner_started = True
    t = threading.Thread(target=_cleaner_loop, daemon=True,
                         name="avatar-cleaner")
    t.start()


_ensure_cleaner()


def load_image(url: str):
    """返回 PIL.Image（RGBA / RGB）。顺序：内存 → 磁盘 → 网络。
    失败返回 None。绝不抛异常。"""
    if not url:
        return None
    try:
        url = _normalize(url)
    except Exception:
        return None

    # 1) 内存
    with _mem_lock:
        img = _mem_pil.get(url)
        if img is not None:
            _mem_lru[url] = time.time()
            return img

    # 2) 磁盘
    p = _disk_path(url)
    if p.exists():
        try:
            raw = Image.open(p)
            raw.load()
            img = _to_rgba(raw)
            if img is None:
                raise RuntimeError("convert failed")
            # 触发一次 mtime 更新，让清理器识别"近期使用"
            try:
                os.utime(p, None)
            except Exception:
                pass
            with _mem_lock:
                _mem_pil[url] = img
                _mem_lru[url] = time.time()
            _trim_mem()
            return img
        except Exception:
            try:
                p.unlink()
            except Exception:
                pass

    # 3) 网络
    try:
        req = urllib.request.Request(url, headers=AVATAR_HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read()
        if not data:
            return None
        raw = Image.open(io.BytesIO(data))
        raw.load()
        img = _to_rgba(raw)
        if img is None:
            return None
        # 原子写：先写 .tmp，再 rename，避免半截文件
        try:
            tmp = p.with_suffix(".tmp")
            img.save(tmp, format="PNG")
            os.replace(tmp, p)
        except Exception:
            try:
                img.save(p, format="PNG")
            except Exception:
                pass
        with _mem_lock:
            _mem_pil[url] = img
            _mem_lru[url] = time.time()
        _trim_mem()
        return img
    except Exception:
        return None


def has_cache(url: str) -> bool:
    if not url:
        return False
    try:
        url = _normalize(url)
    except Exception:
        return False
    with _mem_lock:
        if url in _mem_pil:
            return True
    return _disk_path(url).exists()


def get_stats():
    with _mem_lock:
        mem_n = len(_mem_pil)
    try:
        disk_n = 0
        disk_bytes = 0
        for f in CACHE_DIR.glob("*.png"):
            try:
                disk_n += 1
                disk_bytes += f.stat().st_size
            except Exception:
                pass
    except Exception:
        disk_n = disk_bytes = 0
    return {"mem": mem_n, "disk": disk_n, "disk_bytes": disk_bytes}


def clear():
    try:
        for f in CACHE_DIR.glob("*.png"):
            f.unlink()
        for f in CACHE_DIR.glob("*.tmp"):
            f.unlink()
    except Exception:
        pass
    with _mem_lock:
        _mem_pil.clear()
        _mem_lru.clear()