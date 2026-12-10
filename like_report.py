#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B站直播间点赞上报（自动 UA + 自动点赞 v4.1）

本模块为内部模块，禁止单文件执行。
仅作为库被 main.py / like_panel.py 导入使用。

对外稳定接口（全部保持）：
- UA 管理：
    current_ua_name() / get_current_ua() / is_probe_done()
    list_ua_profiles() / set_ua_profile(name) / set_custom_ua(ua)
    reset_ua() / apply_generated_ua() / start_probe_sync()
- 点赞上报：
    report_like() / report_like_sync()
- 自动点赞：
    auto_like_manager.set_status_callback(cb)
    auto_like_manager.set_target(room_id, count, interval, cooldown)
    auto_like_manager.start() / stop() / is_enabled() / get_status()

设计要点：
1. import 时后台线程探测 UA，不阻塞主线程
2. WBI 签名含 w_webid / buvid3 自动补全 / 批次拆分 + 随机延迟
3. -352 风控立即停止
4. AutoLikeManager 采用"上报一次后自动停止"的策略，
   使 like_panel 的全局自动点赞队列可以顺畅切换到下一个房间
"""

import asyncio
import hashlib
import json
import random
import re
import sys as _sys
import threading
import time
import urllib.parse
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import aiohttp


# ============================================================
# 禁止单文件执行
# ============================================================
if __name__ == "__main__":
    _sys.stderr.write(
        "============================================================\n"
        "like_report.py 是内部模块，不能单独执行。\n"
        "请通过主程序 main.py 启动，或作为模块导入使用：\n"
        "\n"
        "    from like_report import auto_like_manager\n"
        "    from like_report import report_like_sync\n"
        "\n"
        "============================================================\n"
    )
    _sys.exit(1)


# ============================================================
# 常量
# ============================================================
LIKE_REPORT_API = (
    "https://api.live.bilibili.com/xlive/app-ucenter/v1/"
    "like_info_v3/like/likeReportV3"
)
GETBUVID_API = "https://api.bilibili.com/x/web-frontend/getbuvid"
FINGER_SPI_API = "https://api.bilibili.com/x/frontend/finger/spi"
NAV_API = "https://api.bilibili.com/x/web-interface/nav"
RENDER_PAGE_URL = "https://www.bilibili.com/"
ROOM_INFO_API = "https://api.live.bilibili.com/room/v1/Room/get_info"


# ============================================================
# 预置 UA
# ============================================================
_UA_PROFILES = [
    {
        "name": "Win-Chrome-148",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/148.0.0.0 Safari/537.36"),
        "sec_ch_ua": ('"Not_A Brand";v="8", '
                      '"Chromium";v="148", '
                      '"Google Chrome";v="148"'),
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_platform": '"Windows"',
    },
    {
        "name": "Win-Chrome-125",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/125.0.0.0 Safari/537.36"),
        "sec_ch_ua": ('"Chromium";v="125", '
                      '"Google Chrome";v="125", '
                      '"Not-A.Brand";v="99"'),
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_platform": '"Windows"',
    },
    {
        "name": "Win-Edge-125",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0"),
        "sec_ch_ua": ('"Microsoft Edge";v="125", '
                      '"Chromium";v="125", '
                      '"Not.A/Brand";v="24"'),
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_platform": '"Windows"',
    },
    {
        "name": "Win-Firefox-127",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) "
               "Gecko/20100101 Firefox/127.0"),
        "sec_ch_ua": None,
    },
    {
        "name": "macOS-Safari-17.5",
        "ua": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) "
               "AppleWebKit/605.1.15 (KHTML, like Gecko) "
               "Version/17.5 Safari/605.1.15"),
        "sec_ch_ua": None,
    },
    {
        "name": "macOS-Chrome-125",
        "ua": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/125.0.0.0 Safari/537.36"),
        "sec_ch_ua": ('"Chromium";v="125", '
                      '"Google Chrome";v="125", '
                      '"Not-A.Brand";v="99"'),
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_platform": '"macOS"',
    },
    {
        "name": "Win-Opera-111",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/125.0.0.0 Safari/537.36 OPR/111.0.0.0"),
        "sec_ch_ua": ('"Opera";v="111", '
                      '"Chromium";v="125", '
                      '"Not.A/Brand";v="24"'),
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_platform": '"Windows"',
    },
]

_UA_PROBE_ORDER = [
    "Win-Chrome-148",
    "Win-Chrome-125",
    "Win-Edge-125",
    "Win-Firefox-127",
    "macOS-Safari-17.5",
    "macOS-Chrome-125",
    "Win-Opera-111",
]
_UA_DEFAULT = "Win-Chrome-148"


# ============================================================
# 状态
# ============================================================
_state = {
    "ua_profile": None,
    "custom": None,
    "probe_done": False,
}
_probe_lock = threading.Lock()
_probe_thread = None

_WBI_CACHE = {"img_key": "", "sub_key": "", "w_webid": "", "ts": 0.0}
_BUVID_CACHE = {"buvid3": "", "buvid4": ""}

_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_MAX_NET_ATTEMPTS = 3
_NET_BACKOFF_BASE = 1.0
_NET_BACKOFF_MAX = 8.0
_REQUEST_TIMEOUT = 15
_WBI_CACHE_TTL = 43200
_BATCH_SIZE_RANGE = (40, 70)
_BATCH_DELAY_RANGE = (0.6, 1.6)

_WBI_SIGNER = None
try:
    from wbi import wbi_signer as _WBI_SIGNER  # type: ignore
except Exception:
    _WBI_SIGNER = None

_account_module = None
_logger_module = None


def _get_account():
    global _account_module
    if _account_module is None:
        import account as _account_module
    return _account_module


def _get_logger():
    global _logger_module
    if _logger_module is None:
        import logger as _logger_module
    return _logger_module


def _log(msg, tag="LIKE", show=False):
    try:
        _get_logger().log(msg, tag, show=show)
    except Exception:
        pass


def _log_err(msg):
    try:
        _get_logger().log_err(msg)
    except Exception:
        pass


# ============================================================
# UA 管理
# ============================================================
def _get_profile_by_name(name):
    for p in _UA_PROFILES:
        if p["name"] == name:
            return p
    return None


def _ensure_ua_profile():
    if _state["ua_profile"] is None:
        prof = _get_profile_by_name(_UA_DEFAULT) or _UA_PROFILES[0]
        _state["ua_profile"] = dict(prof)
    return _state["ua_profile"]


def _current_ua_headers():
    if _state["custom"]:
        prof = _state["custom"]
    else:
        prof = _ensure_ua_profile()
    h = {"User-Agent": prof["ua"]}
    if prof.get("sec_ch_ua"):
        h["Sec-Ch-Ua"] = prof["sec_ch_ua"]
        h["Sec-Ch-Ua-Mobile"] = prof.get("sec_ch_ua_mobile", "?0")
        h["Sec-Ch-Ua-Platform"] = prof.get(
            "sec_ch_ua_platform", '"Windows"')
    return h


def current_ua_name():
    if _state["custom"]:
        return "自定义"
    return _ensure_ua_profile()["name"]


def get_current_ua():
    if _state["custom"]:
        return _state["custom"]["ua"]
    return _ensure_ua_profile()["ua"]


def list_ua_profiles():
    return [p["name"] for p in _UA_PROFILES]


def set_ua_profile(name):
    prof = _get_profile_by_name(name)
    if not prof:
        return False
    _state["ua_profile"] = dict(prof)
    _state["custom"] = None
    _log(f"UA 切换: {name}", show=False)
    return True


def set_custom_ua(ua_string, sec_ch_ua=None,
                  mobile="?0", platform='"Windows"'):
    if not ua_string or not ua_string.strip():
        return False
    _state["custom"] = {
        "name": "自定义",
        "ua": ua_string.strip(),
        "sec_ch_ua": sec_ch_ua,
        "sec_ch_ua_mobile": mobile,
        "sec_ch_ua_platform": platform,
    }
    _log(f"UA 已手动设置: {ua_string[:60]}…", show=False)
    return True


def clear_custom_ua():
    _state["custom"] = None


def reset_ua():
    _state["custom"] = None
    prof = _get_profile_by_name(_UA_DEFAULT) or _UA_PROFILES[0]
    _state["ua_profile"] = dict(prof)
    _state["probe_done"] = False
    return prof["name"]


_CHROME_VERSIONS = list(range(120, 150))
_FIREFOX_VERSIONS = list(range(115, 135))
_SAFARI_VERSIONS = [("17", "17.5"), ("17", "17.4"),
                    ("16", "16.6"), ("16", "16.5")]
_ANDROID_VERSIONS = ["12", "13", "14", "15"]
_ANDROID_MODELS = [
    "Pixel 6", "Pixel 7", "Pixel 8", "Pixel 8 Pro",
    "SM-S918B", "SM-S928B", "SM-S921B",
    "Mi 11", "Mi 12", "Mi 13",
    "OnePlus 11", "OnePlus 12",
]
_MAC_OS_VERSIONS = ["13_6", "14_0", "14_1", "14_2", "14_5"]


def _rand_chrome_ver():
    return random.choice(_CHROME_VERSIONS)


def _rand_firefox_ver():
    return random.choice(_FIREFOX_VERSIONS)


def _make_chrome_headers(ver, platform):
    if platform == "Windows":
        return {
            "sec_ch_ua": (f'"Not_A Brand";v="8", '
                          f'"Chromium";v="{ver}", '
                          f'"Google Chrome";v="{ver}"'),
            "sec_ch_ua_mobile": "?0",
            "sec_ch_ua_platform": '"Windows"',
        }
    if platform == "macOS":
        return {
            "sec_ch_ua": (f'"Chromium";v="{ver}", '
                          f'"Google Chrome";v="{ver}", '
                          f'"Not-A.Brand";v="99"'),
            "sec_ch_ua_mobile": "?0",
            "sec_ch_ua_platform": '"macOS"',
        }
    return {
        "sec_ch_ua": (f'"Chromium";v="{ver}", '
                      f'"Google Chrome";v="{ver}", '
                      f'"Not-A.Brand";v="99"'),
        "sec_ch_ua_mobile": "?1",
        "sec_ch_ua_platform": '"Android"',
    }


def generate_random_ua(platform=None, browser=None):
    if platform is None:
        platform = random.choice(["Windows", "macOS", "Android"])
    if browser is None:
        browser = random.choice(["Chrome", "Edge", "Firefox", "Safari"])

    if platform == "Windows":
        if browser == "Chrome":
            ver = _rand_chrome_ver()
            ua = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  f"AppleWebKit/537.36 (KHTML, like Gecko) "
                  f"Chrome/{ver}.0.0.0 Safari/537.36")
            return {"name": f"虚拟-Win-Chrome-{ver}", "ua": ua,
                    **_make_chrome_headers(ver, "Windows")}
        if browser == "Edge":
            ver = _rand_chrome_ver()
            ua = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  f"AppleWebKit/537.36 (KHTML, like Gecko) "
                  f"Chrome/{ver}.0.0.0 Safari/537.36 Edg/{ver}.0.0.0")
            return {"name": f"虚拟-Win-Edge-{ver}", "ua": ua,
                    "sec_ch_ua": (f'"Microsoft Edge";v="{ver}", '
                                  f'"Chromium";v="{ver}", '
                                  f'"Not.A/Brand";v="24"'),
                    "sec_ch_ua_mobile": "?0",
                    "sec_ch_ua_platform": '"Windows"'}
        if browser == "Firefox":
            ver = _rand_firefox_ver()
            ua = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{ver}.0) "
                  f"Gecko/20100101 Firefox/{ver}.0")
            return {"name": f"虚拟-Win-Firefox-{ver}", "ua": ua,
                    "sec_ch_ua": None}

    if platform == "macOS":
        mac_ver = random.choice(_MAC_OS_VERSIONS)
        if browser in ("Chrome", "Edge") or browser == "Safari":
            if browser == "Safari":
                s_ver = random.choice(_SAFARI_VERSIONS)
                ua = (f"Mozilla/5.0 (Macintosh; Intel Mac OS X {mac_ver}) "
                      f"AppleWebKit/605.1.15 (KHTML, like Gecko) "
                      f"Version/{s_ver[1]} Safari/605.1.15")
                return {"name": f"虚拟-macOS-Safari-{s_ver[1]}", "ua": ua,
                        "sec_ch_ua": None}
            ver = _rand_chrome_ver()
            ua = (f"Mozilla/5.0 (Macintosh; Intel Mac OS X {mac_ver}) "
                  f"AppleWebKit/537.36 (KHTML, like Gecko) "
                  f"Chrome/{ver}.0.0.0 Safari/537.36")
            return {"name": f"虚拟-macOS-Chrome-{ver}", "ua": ua,
                    **_make_chrome_headers(ver, "macOS")}

    if platform == "Android":
        av = random.choice(_ANDROID_VERSIONS)
        model = random.choice(_ANDROID_MODELS)
        ver = _rand_chrome_ver()
        ua = (f"Mozilla/5.0 (Linux; Android {av}; {model}) "
              f"AppleWebKit/537.36 (KHTML, like Gecko) "
              f"Chrome/{ver}.0.6422.113 Mobile Safari/537.36")
        return {"name": f"虚拟-Android-{model}-{ver}", "ua": ua,
                **_make_chrome_headers(ver, "Android")}

    return generate_random_ua("Windows", "Chrome")


def apply_generated_ua(platform=None, browser=None):
    prof = generate_random_ua(platform, browser)
    set_custom_ua(
        prof["ua"],
        prof.get("sec_ch_ua"),
        prof.get("sec_ch_ua_mobile", "?0"),
        prof.get("sec_ch_ua_platform", '"Windows"'),
    )
    return prof


# ---------- 后台自动探测 ----------
def _start_background_probe():
    global _probe_thread
    with _probe_lock:
        if _probe_thread is not None and _probe_thread.is_alive():
            return
        _probe_thread = threading.Thread(
            target=_probe_worker, daemon=True,
            name="like-ua-probe")
        _probe_thread.start()


def _probe_worker():
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_probe_async())
    except Exception as exc:
        _log(f"UA 后台探测异常: {exc}", show=False)
    finally:
        try:
            loop.close()
        except Exception:
            pass


async def _probe_async():
    timeout = aiohttp.ClientTimeout(total=8)
    connector = aiohttp.TCPConnector(limit=1)
    try:
        async with aiohttp.ClientSession(
            timeout=timeout, connector=connector,
        ) as session:
            cookies = _get_cookies_safe()
            await _auto_probe_ua(session, cookies)
    except Exception as exc:
        _log(f"UA 探测失败: {exc}", show=False)
    finally:
        _state["probe_done"] = True


async def _probe_ua(session, prof, cookies):
    headers = {"User-Agent": prof["ua"],
               "Referer": "https://www.bilibili.com/",
               "Accept": "application/json, text/plain, */*"}
    if prof.get("sec_ch_ua"):
        headers["Sec-Ch-Ua"] = prof["sec_ch_ua"]
        headers["Sec-Ch-Ua-Mobile"] = prof.get("sec_ch_ua_mobile", "?0")
        headers["Sec-Ch-Ua-Platform"] = prof.get(
            "sec_ch_ua_platform", '"Windows"')
    try:
        async with session.get(
            NAV_API, headers=headers, cookies=cookies,
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status != 200:
                return False
            data = await resp.json(content_type=None)
        return data.get("code") in (0, -101)
    except Exception:
        return False


async def _auto_probe_ua(session, cookies):
    for name in _UA_PROBE_ORDER:
        prof = _get_profile_by_name(name)
        if not prof:
            continue
        ok = await _probe_ua(session, prof, cookies)
        _log(f"UA 探测 [{name}]: {'可用' if ok else '失败'}",
             show=False)
        if ok:
            _state["ua_profile"] = dict(prof)
            return prof
    prof = _get_profile_by_name(_UA_DEFAULT) or _UA_PROFILES[0]
    _state["ua_profile"] = dict(prof)
    return prof


def start_probe_sync():
    _state["probe_done"] = False
    _start_background_probe()


def is_probe_done():
    return _state["probe_done"]


_start_background_probe()


# ============================================================
# WBI 签名
# ============================================================
def _get_mixin_key(img_key, sub_key):
    raw = img_key + sub_key
    return "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB
                   if i < len(raw))[:32]


async def _fetch_wbi_keys(session, cookies):
    now = time.time()
    if (_WBI_CACHE["img_key"] and _WBI_CACHE["sub_key"]
            and now - _WBI_CACHE["ts"] < _WBI_CACHE_TTL):
        return _WBI_CACHE["img_key"], _WBI_CACHE["sub_key"]

    img_key = sub_key = ""
    try:
        async with session.get(
            NAV_API,
            headers={**_current_ua_headers(),
                     "Referer": "https://www.bilibili.com/",
                     "Accept": "application/json, text/plain, */*"},
            cookies=cookies,
        ) as resp:
            data = await resp.json(content_type=None)
        wbi = ((data.get("data") or {}).get("wbi_img") or {})
        img_url = wbi.get("img_url", "")
        sub_url = wbi.get("sub_url", "")
        if img_url and sub_url:
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    except Exception as exc:
        _log(f"获取 WBI keys 失败: {exc}", show=False)

    w_webid = _WBI_CACHE.get("w_webid", "")
    if not w_webid:
        w_webid = await _fetch_w_webid(session, cookies)

    if img_key and sub_key:
        _WBI_CACHE.update(
            img_key=img_key, sub_key=sub_key,
            w_webid=w_webid or _WBI_CACHE.get("w_webid", ""),
            ts=now,
        )
    return img_key, sub_key


async def _fetch_w_webid(session, cookies):
    try:
        async with session.get(
            RENDER_PAGE_URL,
            headers={
                **_current_ua_headers(),
                "Accept": ("text/html,application/xhtml+xml,"
                           "application/xml;q=0.9,*/*;q=0.8"),
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Upgrade-Insecure-Requests": "1",
            },
            cookies=cookies,
        ) as resp:
            html = await resp.text(errors="replace")
    except Exception as exc:
        _log(f"获取 w_webid 失败: {exc}", show=False)
        return ""

    match = re.search(
        r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>',
        html, re.DOTALL,
    )
    if not match:
        return ""
    raw = urllib.parse.unquote(match.group(1))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return ""

    for path in (
        ("app", "odin", "user_unique_id"),
        ("app", "user", "uid"),
        ("user", "uid"),
    ):
        cur = data
        ok = True
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                ok = False
                break
        if ok and cur:
            return str(cur)
    return ""


def _sign_params_builtin(params, img_key, sub_key, w_webid):
    mixin_key = _get_mixin_key(img_key, sub_key)
    signed = dict(params)
    signed["wts"] = int(time.time())
    if w_webid:
        signed["w_webid"] = w_webid
    parts = []
    for key in sorted(signed):
        value = "".join(
            ch for ch in str(signed[key]) if ch not in "!'()*"
        )
        parts.append((key, value))
    query = urllib.parse.urlencode(parts, quote_via=urllib.parse.quote)
    signed["w_rid"] = hashlib.md5(
        (query + mixin_key).encode("utf-8")
    ).hexdigest()
    return signed


async def _sign_params(session, params, cookies):
    if _WBI_SIGNER is not None:
        try:
            await _WBI_SIGNER.ensure_keys(session)
            if getattr(_WBI_SIGNER, "mixin_key", ""):
                return _WBI_SIGNER.sign(params)
        except Exception as exc:
            _log(f"项目 WBI signer 失败，使用内置: {exc}", show=False)
    img_key, sub_key = await _fetch_wbi_keys(session, cookies)
    if not img_key or not sub_key:
        raise RuntimeError("无法获取 WBI 签名密钥")
    return _sign_params_builtin(
        params, img_key, sub_key, _WBI_CACHE.get("w_webid", "")
    )


# ============================================================
# buvid3
# ============================================================
def _get_cookies_safe():
    try:
        return _get_account().get_cookie_dict() or {}
    except Exception:
        return {}


async def _ensure_buvid(session, cookies):
    if cookies.get("buvid3"):
        return cookies
    _log("Cookie 缺少 buvid3，尝试自动获取", show=False)

    try:
        async with session.get(
            FINGER_SPI_API,
            headers={**_current_ua_headers(),
                     "Referer": "https://www.bilibili.com/"},
        ) as resp:
            data = await resp.json(content_type=None)
        d = data.get("data") or {}
        b_3 = d.get("b_3", "")
        b_4 = d.get("b_4", "")
        if b_3:
            cookies = dict(cookies)
            cookies["buvid3"] = b_3
            if b_4:
                cookies["buvid4"] = b_4
            _BUVID_CACHE.update(buvid3=b_3, buvid4=b_4)
            _log(f"自动获取 buvid3: {b_3[:20]}…", show=False)
            return cookies
    except Exception as exc:
        _log(f"finger/spi 失败: {exc}", show=False)

    try:
        async with session.get(
            GETBUVID_API, headers=_current_ua_headers(),
        ) as resp:
            data = await resp.json(content_type=None)
        buvid = (data.get("data") or {}).get("buvid", "")
        if buvid:
            cookies = dict(cookies)
            cookies["buvid3"] = buvid
            _BUVID_CACHE["buvid3"] = buvid
            return cookies
    except Exception as exc:
        _log(f"getbuvid 失败: {exc}", show=False)

    return cookies


# ============================================================
# 工具
# ============================================================
def _retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def _parse_api_response(raw):
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 解析失败: {exc}; raw={raw[:300]!r}")
    if not isinstance(result, dict):
        raise ValueError(f"非 JSON 对象: {raw[:300]!r}")
    if "code" not in result:
        raise ValueError(f"缺少 code 字段: {raw[:300]!r}")
    return result


def _build_headers(room_id):
    h = {
        "Origin": "https://live.bilibili.com",
        "Referer": f"https://live.bilibili.com/{room_id}",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Content-Length": "0",
        "X-Requested-With": "XMLHttpRequest",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
    }
    h.update(_current_ua_headers())
    return h


# ============================================================
# 单批上报
# ============================================================
async def _report_single_batch(session, room_id, anchor_id,
                               uid, click_time, csrf, cookies):
    params = {
        "click_time": click_time,
        "room_id": room_id,
        "uid": uid,
        "anchor_id": anchor_id,
        "web_location": "444.8",
        "csrf": csrf,
    }
    try:
        signed = await _sign_params(session, params, cookies)
    except Exception as exc:
        return False, f"签名失败: {type(exc).__name__}: {exc}"

    query = urllib.parse.urlencode(signed)
    url = f"{LIKE_REPORT_API}?{query}"

    try:
        async with session.post(
            url, cookies=cookies, allow_redirects=False,
        ) as resp:
            raw = await resp.text(errors="replace")
            status = resp.status
            if status == 429:
                ra = _retry_after_seconds(
                    resp.headers.get("Retry-After"))
                return False, (
                    f"HTTP 429 限流; Retry-After={ra:.1f}s"
                    if ra is not None else "HTTP 429 限流"
                )
            if status in (301, 302, 303, 307, 308):
                return False, f"HTTP {status} 重定向，已停止"
            if status >= 500:
                return False, f"服务端 HTTP {status}"
            if status != 200:
                return False, f"HTTP {status}: {raw[:300]}"
    except (aiohttp.ClientConnectorError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ClientOSError,
            asyncio.TimeoutError) as exc:
        return False, f"网络异常: {type(exc).__name__}: {exc}"
    except aiohttp.ClientError as exc:
        return False, f"客户端异常: {type(exc).__name__}: {exc}"

    try:
        result = _parse_api_response(raw)
    except ValueError as exc:
        return False, str(exc)

    code = result.get("code")
    message = result.get("message") or result.get("msg") or ""

    if code == 0:
        return True, f"OK: {message}"
    if code == -352:
        return False, ("触发 -352 风控：已停止。请检查 buvid3 / "
                       "WBI / 频率，或在官方客户端确认账号状态。")
    if code in (-101, -111):
        return False, f"认证失败 [{code}]: {message}"
    if code == -400:
        return False, f"参数错误: {message}"
    if code == 1009102:
        return True, f"重复操作: {message}"
    return False, f"[{code}] {message}"


# ============================================================
# 主入口
# ============================================================
async def report_like(room_id, anchor_id, uid, count=1000):
    try:
        acc = _get_account()
        if not acc.has_login():
            return False, "未登录"
        csrf = str(getattr(acc, "CSRF", "") or "").strip()
        if not csrf:
            return False, "无 CSRF"
        room_id = int(room_id)
        anchor_id = int(anchor_id)
        uid = int(uid)
        count = int(count)
    except (TypeError, ValueError):
        return False, "参数错误"
    except Exception as exc:
        return False, f"账号状态读取失败: {type(exc).__name__}: {exc}"

    if min(room_id, anchor_id, uid, count) <= 0:
        return False, "参数必须为正整数"
    if count > 1000:
        return False, "单次 count 超过上限 1000"

    cookies = _get_cookies_safe()
    if not isinstance(cookies, dict) or not cookies:
        return False, "Cookie 不可用"

    timeout = aiohttp.ClientTimeout(
        total=_REQUEST_TIMEOUT, connect=8, sock_read=10,
    )
    connector = aiohttp.TCPConnector(
        limit=4, ttl_dns_cache=300, enable_cleanup_closed=True,
    )

    async with aiohttp.ClientSession(
        timeout=timeout,
        connector=connector,
        headers=_build_headers(room_id),
        cookie_jar=aiohttp.CookieJar(),
    ) as session:
        cookies = await _ensure_buvid(session, cookies)
        if not cookies.get("buvid3"):
            return False, "缺少 buvid3 且自动获取失败，已停止"

        _log(
            f"点赞上报: UA={current_ua_name()} "
            f"room={room_id} uid={uid} count={count}",
            show=False,
        )

        remaining = count
        batches = []
        while remaining > 0:
            size = random.randint(*_BATCH_SIZE_RANGE)
            size = min(size, remaining)
            batches.append(size)
            remaining -= size

        total_ok = 0
        last_error = ""

        for idx, batch_size in enumerate(batches, 1):
            if idx > 1:
                await asyncio.sleep(random.uniform(*_BATCH_DELAY_RANGE))

            for attempt in range(1, _MAX_NET_ATTEMPTS + 1):
                ok, msg = await _report_single_batch(
                    session, room_id, anchor_id, uid,
                    batch_size, csrf, cookies,
                )
                if ok:
                    total_ok += batch_size
                    _log(
                        f"批次 {idx}/{len(batches)} OK "
                        f"(click={batch_size}, "
                        f"累计 {total_ok}/{count})",
                        show=False,
                    )
                    break

                last_error = msg
                if any(tag in msg for tag in (
                    "-352", "认证失败", "参数错误",
                    "HTTP 429", "重定向", "缺少 buvid3", "签名失败",
                )):
                    return False, (
                        f"已上报 {total_ok}/{count} 后停止。"
                        f"原因: {msg}"
                    )
                if attempt < _MAX_NET_ATTEMPTS:
                    backoff = min(
                        _NET_BACKOFF_MAX,
                        _NET_BACKOFF_BASE * (2 ** (attempt - 1)),
                    )
                    await asyncio.sleep(backoff)
                else:
                    return False, (
                        f"已上报 {total_ok}/{count} 后停止。"
                        f"原因: {msg}"
                    )

        if total_ok > 0:
            return True, f"成功上报 {total_ok}/{count} 点赞"
        return False, last_error or "所有批次均失败"


def report_like_sync(room_id, anchor_id, uid, count=1000):
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.set_exception_handler(_silent_exception_handler)
        return loop.run_until_complete(
            report_like(room_id, anchor_id, uid, count=count)
        )
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        _log_err(f"点赞上报同步异常: {type(exc).__name__}: {exc}")
        return False, str(exc)
    finally:
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        try:
            loop.close()
        except Exception:
            pass
        try:
            asyncio.set_event_loop(None)
        except Exception:
            pass


_SILENT_EXC = (
    ConnectionResetError, ConnectionAbortedError,
    ConnectionRefusedError, BrokenPipeError, TimeoutError, OSError,
)


def _silent_exception_handler(loop, context):
    try:
        exc = context.get("exception")
        if isinstance(exc, _SILENT_EXC):
            return
        msg = context.get("message", "asyncio 未处理异常")
        _log_err(f"asyncio: {msg} ({exc!r})")
    except Exception:
        pass


# ============================================================
# 房间信息查询
# ============================================================
async def _fetch_room_info(session, room_id):
    try:
        async with session.get(
            ROOM_INFO_API,
            params={"room_id": room_id},
            headers=_current_ua_headers(),
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            data = await resp.json(content_type=None)
        if data.get("code") == 0:
            return data.get("data") or {}
    except Exception:
        pass
    return {}


# ============================================================
# 自动点赞管理器
# ============================================================
class AutoLikeManager:
    """指定主播自动点赞。

    行为约定（与 like_panel 全局队列配套）：
    - 每 interval 秒检测一次目标房间是否在直播
    - 开播状态下，且距离上次上报超过 cooldown 秒 → 上报 count 次点赞
    - 上报完成后（无论成功 / 失败）本任务即视为完成，自动停止线程，
      让 like_panel 的全局队列可以继续处理下一个房间
    - 房间未开播 / 冷却中 / 无法获取 UID 时同样视为本轮任务结束，自动停止

    因此本管理器面向的是"每场开播触发一次"的语义，
    与 like_panel 的 handled 去重配合，可实现"开播一次只上报一次"。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._enabled = False
        self._room_id = 0
        self._anchor_id = 0
        self._uid = 0
        self._count = 1000
        self._interval = 60.0
        self._cooldown = 300.0
        self._last_report_ts = 0.0
        self._last_check_ts = 0.0
        self._last_live_status = -1
        self._last_msg = ""

        self._thread = None
        self._stop_event = None

        self._loop = None
        self._task = None

        self._status_cb = None

    # ---------------- 状态与回调 ----------------
    def _status_locked(self):
        return {
            "enabled": self._enabled,
            "room_id": self._room_id,
            "anchor_id": self._anchor_id,
            "uid": self._uid,
            "count": self._count,
            "interval": self._interval,
            "cooldown": self._cooldown,
            "last_report_ts": self._last_report_ts,
            "last_live_status": self._last_live_status,
            "last_msg": self._last_msg,
        }

    def get_status(self):
        with self._lock:
            return self._status_locked()

    def _emit(self):
        with self._lock:
            cb = self._status_cb
            status = self._status_locked()

        if cb:
            try:
                cb(status)
            except Exception:
                pass

    def _set_msg(self, msg):
        with self._lock:
            self._last_msg = msg
        self._emit()

    def set_status_callback(self, cb):
        with self._lock:
            self._status_cb = cb

    # ---------------- 参数 ----------------
    def set_target(self, room_id, count=1000,
                   interval=60.0, cooldown=300.0,
                   anchor_id=0, uid=0):
        with self._lock:
            self._room_id = int(room_id)
            self._count = min(int(count), 1000)
            self._interval = max(10.0, float(interval))
            self._cooldown = max(60.0, float(cooldown))
            self._anchor_id = int(anchor_id)
            self._uid = int(uid)
        self._emit()

    def is_enabled(self):
        with self._lock:
            return self._enabled

    # ---------------- 启动 / 停止 ----------------
    def start(self):
        need_emit = False
        ok = False

        with self._lock:
            if self._enabled:
                return False

            if self._thread is not None and self._thread.is_alive():
                self._last_msg = "上一个任务正在停止，请稍后再试"
                need_emit = True
            elif self._room_id <= 0:
                self._last_msg = "未设置目标房间"
                need_emit = True
            else:
                self._enabled = True
                self._stop_event = threading.Event()
                self._last_msg = "启动中…"

                t = threading.Thread(
                    target=self._run_thread,
                    daemon=True,
                    name="auto-like",
                )
                self._thread = t
                t.start()

                ok = True
                need_emit = True

        if need_emit:
            self._emit()

        return ok

    def stop(self):
        with self._lock:
            ev = self._stop_event
            self._enabled = False
            if ev is not None:
                ev.set()
            self._last_msg = "已停止"

        self._emit()

    # ---------------- 线程入口 ----------------
    def _run_thread(self):
        loop = None

        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._run())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._set_msg(f"运行异常: {exc}")
        finally:
            if loop is not None:
                try:
                    pending = [
                        t for t in asyncio.all_tasks(loop)
                        if not t.done()
                    ]
                    for t in pending:
                        t.cancel()

                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(
                                *pending, return_exceptions=True
                            )
                        )
                except Exception:
                    pass

                try:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:
                    pass

                try:
                    loop.close()
                except Exception:
                    pass

                try:
                    asyncio.set_event_loop(None)
                except Exception:
                    pass

            with self._lock:
                self._thread = None
                self._enabled = False
                self._stop_event = None
                self._loop = None
                self._task = None

            self._emit()

    async def _run(self):
        with self._lock:
            stop_event = self._stop_event

        if stop_event is None or stop_event.is_set():
            return

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
        ) as session:
            while not stop_event.is_set():
                try:
                    await self._one_cycle(session)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._set_msg(f"检测异常: {exc}")
                    self._stop_after_cycle()

                if stop_event.is_set():
                    break

                with self._lock:
                    interval = self._interval

                deadline = asyncio.get_running_loop().time() + interval
                while not stop_event.is_set():
                    remain = (
                        deadline - asyncio.get_running_loop().time()
                    )
                    if remain <= 0:
                        break
                    await asyncio.sleep(min(remain, 0.5))

    def _stop_after_cycle(self):
        """通知线程本轮任务结束（用于上报完成 / 未开播 / 冷却等）。"""
        with self._lock:
            ev = self._stop_event
        if ev is not None:
            ev.set()

    async def _one_cycle(self, session):
        with self._lock:
            room_id = self._room_id
            count = self._count
            cooldown = self._cooldown
            last_report = self._last_report_ts
            anchor_id = self._anchor_id
            uid = self._uid
            self._last_check_ts = time.time()

        # 1. 房间信息（网络失败 → 继续循环重试）
        info = await _fetch_room_info(session, room_id)
        if not info:
            self._set_msg(
                f"房间 {room_id} 信息获取失败，稍后重试"
            )
            return

        live_status = int(info.get("live_status", 0))

        with self._lock:
            self._last_live_status = live_status

        anchor_uid = int(info.get("uid", 0)) or anchor_id

        if live_status != 1:
            self._set_msg(
                f"房间 {room_id} 未开播 (live_status={live_status})"
            )
            self._stop_after_cycle()
            return

        # 2. 冷却检查
        now = time.time()
        if now - last_report < cooldown:
            remain = int(cooldown - (now - last_report))
            self._set_msg(f"冷却中，还需 {remain}s")
            self._stop_after_cycle()
            return

        # 3. 获取自身 UID / 主播 UID
        my_uid = uid
        if not my_uid:
            try:
                my_uid = int(
                    getattr(_get_account(), "UID", 0) or 0
                )
            except Exception:
                my_uid = 0

        if not my_uid:
            self._set_msg("无法获取自己的 UID")
            self._stop_after_cycle()
            return

        if not anchor_uid:
            self._set_msg("无法获取主播 UID")
            self._stop_after_cycle()
            return

        # 4. 上报
        self._set_msg(
            f"房间 {room_id} 直播中，开始上报 {count} 赞…"
        )

        ok, msg = await report_like(
            room_id, anchor_uid, my_uid, count=count
        )

        if ok:
            with self._lock:
                self._last_report_ts = time.time()

        self._set_msg(f"{'成功' if ok else '失败'}: {msg}")

        # 5. 本轮任务结束，自动停止线程
        self._stop_after_cycle()


auto_like_manager = AutoLikeManager()