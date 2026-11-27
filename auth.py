#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# auth.py
"""B 站登录相关 API（含极验验证服务 + 登录桥 + 国家冠字码 + favicon + 直播用户 API + 风控二次验证）

风控二次验证（2026-11-26 抓包对齐版）：
    /x/safecenter/captcha/pre 返回 recaptcha_type = "geetest4"，
    实际走 gcaptcha4.geetest.com + v4/gt4.js。

    全链路关键点（按 Via / mark.via 实抓逐字节对齐）：
      1) /x/safecenter/captcha/pre
             body: source=risk&csrf=<bili_jct>
      2) /x/safecenter/common/sms/send
             body: tmp_code=<tmp_token>
                   sms_type=loginTelCheck
                   recaptcha_token=<captcha/pre 下发>
                   gee_lot_number / gee_captcha_output / gee_pass_token / gee_gen_time
                   csrf=<bili_jct>
      3) /x/safecenter/login/tel/verify
             body: tmp_code=<tmp_token>
                   captcha_key=<sms/send 返回>
                   type=loginTelCheck      ★ 这里是 type，不是 sms_type
                   code=<短信码>
                   request_id=<风控 request_id>
                   source=risk
                   csrf=<bili_jct>
             → 成功返回 {"code":0,"data":{"code":"5a2af3f7bbf48fc894abaf566cb016b2"}}
      4) /x/passport-login/web/exchange_cookie
             ★ 这个才是换 Cookie 的关键步骤，凭据是上一步的 data.code，
               不是 tmp_token，也不是 tmp_code！
             query: x-bili-redirect=1&x-bili-locale-json=...&x-bili-device-req-json=...[&b_ret=...]
             body : source=risk&code=<verify code>&go_url=https:%2F%2Fwww.bilibili.com%2F&csrf=<bili_jct>
             → 响应 Set-Cookie: SESSDATA / bili_jct / DedeUserID / DedeUserID__ckMd5 / sid
               body: {"code":0,"data":{"url":"<crossDomain ticket url>","refresh_token":"..."}}

    历史问题（本次已全部修掉）：
      - exchange_cookie 用 tmp_token → 永远拿不到 SESSDATA；
      - 缺 go_url / 缺 csrf / x-bili-* 放 header → -400；
      - 把整只 session cookie jar 当登录结果返回 → 旧 SESSDATA 冒充新登录；
      - tel/verify 误用 sms_type → -400；
      - 风控会话重建时丢掉 base_cookies → -101；
      - body 中 csrf 与当前会话 bili_jct 不一致 → -111；
      - 响应 content-encoding: br 解不出来 → 假失败。

    编码/解码要点：
      服务端响应可能带 content-encoding: br。_risk_api_headers 显式声明
      Accept-Encoding: gzip, deflate 避开 br；_safe_json 再用 bili-status-code 兜底。
"""
import asyncio
import base64
import json
import socket
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

import aiohttp
import requests
from Crypto.PublicKey import RSA
from Crypto.Cipher import PKCS1_v1_5
from flask import Flask, jsonify, render_template_string, request, Response

import account
from logger import log, log_err


# ============================================================
#  常量
# ============================================================
API_TIMEOUT = 10

PASSPORT_H = {
    "User-Agent": account.HEADERS["User-Agent"],
    "Referer": "https://passport.bilibili.com/login",
    "Origin": "https://passport.bilibili.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
}

CAPTCHA_URL = "https://passport.bilibili.com/x/passport-login/captcha?source=main_web"
CHALLENGE_TTL = 300

# 命中这些返回码 → 账号被风控，要求短信二次验证
NEED_RISK_SMS_CODES = {-2100}

RISK_CAPTCHA_PRE = "https://passport.bilibili.com/x/safecenter/captcha/pre"
RISK_SMS_SEND = "https://passport.bilibili.com/x/safecenter/common/sms/send"
RISK_TEL_VERIFY = "https://passport.bilibili.com/x/safecenter/login/tel/verify"
EXCHANGE_COOKIE_URL = "https://passport.bilibili.com/x/passport-login/web/exchange_cookie"

# exchange_cookie 的 go_url，按浏览器实抓只编码斜杠，保持字节一致
GO_URL_ENC = "https:%2F%2Fwww.bilibili.com%2F"
GO_URL_RAW = "https://www.bilibili.com/"

# 风控极验版本（当前实抓为 4）
RISK_GEETEST_VERSION = 4
GEETEST4_JS_URL = "https://static.geetest.com/v4/gt4.js"

BILI_FAVICON_URL = "https://www.bilibili.com/favicon.ico"
_FAVICON_CACHE_FILE = Path("assets") / "bilibili.ico"

LIVE_UCENTER = "https://api.live.bilibili.com"


# ============================================================
#  原有异步 API
# ============================================================
async def api_qrcode_generate():
    async with aiohttp.ClientSession() as s:
        async with s.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
            headers=PASSPORT_H, timeout=API_TIMEOUT) as resp:
            return await resp.json()


async def api_qrcode_poll(qrcode_key):
    async with aiohttp.ClientSession() as s:
        async with s.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
            params={"qrcode_key": qrcode_key},
            headers=PASSPORT_H, timeout=API_TIMEOUT) as resp:
            data = await resp.json()
            ck = {k: m.value for k, m in resp.cookies.items()}
            return data, ck


async def api_captcha():
    async with aiohttp.ClientSession() as s:
        async with s.get(
            "https://passport.bilibili.com/x/passport-login/captcha",
            params={"source": "main_web"},
            headers=PASSPORT_H, timeout=API_TIMEOUT) as resp:
            return await resp.json()


async def api_get_pubkey(session=None):
    """获取登录公钥。session 用于复用极验会话，避免验证票据跨会话失效。"""
    own = session is None
    if own:
        session = aiohttp.ClientSession(cookies=_geetest_cookie_dict())
    try:
        async with session.get(
            "https://passport.bilibili.com/x/passport-login/web/key",
            headers=PASSPORT_H, timeout=API_TIMEOUT) as resp:
            return await resp.json()
    finally:
        if own:
            await session.close()


def rsa_encrypt_password(pubkey_pem, salt, password):
    key = RSA.importKey(pubkey_pem)
    cipher = PKCS1_v1_5.new(key)
    enc = cipher.encrypt((salt + password).encode("utf-8"))
    return base64.b64encode(enc).decode()


async def api_password_login(username, pw_b64, token, challenge,
                             validate, seccode, session=None):
    """密码登录。

    必须和获取极验参数的请求处于同一会话（同一套 cookies），
    否则会出现“浏览器验证完成但登录失败”。
    """
    if seccode and "|" not in seccode:
        seccode = f"{seccode}|jordan"
    url = "https://passport.bilibili.com/x/passport-login/web/login"
    data = {
        "username": username, "password": pw_b64, "keep": 0,
        "token": token, "challenge": challenge,
        "validate": validate, "seccode": seccode,
        "go_url": "https://www.bilibili.com",
        "source": "main_web",
    }
    h = PASSPORT_H.copy()
    h["Content-Type"] = "application/x-www-form-urlencoded"

    own = session is None
    if own:
        session = aiohttp.ClientSession(cookies=_geetest_cookie_dict())
    try:
        async with session.post(url, data=data, headers=h,
                                timeout=API_TIMEOUT) as resp:
            res = await resp.json()
            ck = {k: m.value for k, m in resp.cookies.items()}
            return res, ck
    finally:
        if own:
            await session.close()


async def api_sms_send(cid, tel, token, challenge, validate, seccode):
    if seccode and "|" not in seccode:
        seccode = f"{seccode}|jordan"
    url = "https://passport.bilibili.com/x/passport-login/web/sms/send"
    data = {
        "cid": cid, "tel": tel, "source": "main_web",
        "token": token, "challenge": challenge,
        "validate": validate, "seccode": seccode,
    }
    h = PASSPORT_H.copy()
    h["Content-Type"] = "application/x-www-form-urlencoded"
    async with aiohttp.ClientSession() as s:
        async with s.post(url, data=data, headers=h,
                          timeout=API_TIMEOUT) as resp:
            return await resp.json()


async def api_sms_login(cid, tel, code, captcha_key):
    url = "https://passport.bilibili.com/x/passport-login/web/login/sms"
    data = {
        "cid": cid, "tel": tel, "code": code,
        "captcha_key": captcha_key, "source": "main_web",
    }
    h = PASSPORT_H.copy()
    h["Content-Type"] = "application/x-www-form-urlencoded"
    async with aiohttp.ClientSession() as s:
        async with s.post(url, data=data, headers=h,
                          timeout=API_TIMEOUT) as resp:
            res = await resp.json()
            ck = {k: m.value for k, m in resp.cookies.items()}
            return res, ck


async def api_logout():
    if not account.CSRF:
        return False
    try:
        h = account.HEADERS.copy()
        h["Content-Type"] = "application/x-www-form-urlencoded"
        async with aiohttp.ClientSession() as s:
            async with s.post(
                "https://passport.bilibili.com/login/exit/v2",
                data={"biliCSRF": account.CSRF},
                headers=h, timeout=API_TIMEOUT) as resp:
                data = await resp.json()
                return data.get("code") == 0 and data.get("status")
    except Exception:
        return False


async def fetch_account_info():
    info = {"is_login": False, "mid": 0, "uname": "", "face": "", "level": 0,
            "coin": 0.0, "bcoin": 0.0, "vip_status": 0, "vip_label": ""}
    if not account.has_login():
        return info
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                "https://api.bilibili.com/x/web-interface/nav",
                headers=account.HEADERS, timeout=API_TIMEOUT) as resp:
                data = await resp.json()
    except Exception as e:
        log(f"账户检测失败: {e}", "ERR")
        return info
    if data.get("code") != 0:
        return info
    d = data.get("data") or {}
    li = d.get("level_info") or {}
    w = d.get("wallet") or {}
    vl = d.get("vip_label") or {}
    face = d.get("face", "")
    if face.startswith("http://"):
        face = "https://" + face[7:]
    info.update({
        "is_login": bool(d.get("isLogin")),
        "mid": int(d.get("mid", 0) or 0),
        "uname": d.get("uname", ""),
        "face": face,
        "level": int(li.get("current_level", 0) or 0),
        "coin": float(d.get("money", 0) or 0),
        "bcoin": float(w.get("bcoin_balance", 0) or 0),
        "vip_status": int(d.get("vipStatus", 0) or 0),
        "vip_label": vl.get("text", ""),
    })
    return info


# ============================================================
#  国家/地区冠字码
# ============================================================
_COUNTRY_CACHE = None


async def api_country_list(use_cache=True):
    global _COUNTRY_CACHE
    if use_cache and _COUNTRY_CACHE is not None:
        return _COUNTRY_CACHE

    url = "https://passport.bilibili.com/web/generic/country/list"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=PASSPORT_H,
                             timeout=API_TIMEOUT) as resp:
                data = await resp.json()
    except Exception as e:
        log(f"获取国家列表失败: {e}", "AUTH", show=False)
        return None

    if data.get("code") != 0:
        return None

    d = data.get("data") or {}
    common = [(str(x.get("country_id", "")), x.get("cname", ""))
              for x in d.get("common", []) if x.get("country_id")]
    others = [(str(x.get("country_id", "")), x.get("cname", ""))
              for x in d.get("others", []) if x.get("country_id")]

    result = {"common": common, "others": others}
    _COUNTRY_CACHE = result
    return result


def clear_country_cache():
    global _COUNTRY_CACHE
    _COUNTRY_CACHE = None


# ============================================================
#  favicon 获取
# ============================================================
_favicon_bytes_cache = None


def _get_favicon_bytes():
    global _favicon_bytes_cache
    if _favicon_bytes_cache:
        return _favicon_bytes_cache

    try:
        if _FAVICON_CACHE_FILE.exists() and _FAVICON_CACHE_FILE.stat().st_size > 0:
            data = _FAVICON_CACHE_FILE.read_bytes()
            _favicon_bytes_cache = data
            return data
    except Exception:
        pass

    try:
        _FAVICON_CACHE_FILE.parent.mkdir(exist_ok=True)
        r = requests.get(
            BILI_FAVICON_URL,
            headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 Chrome/120 Safari/537.36"),
                "Referer": "https://www.bilibili.com/",
            },
            timeout=10)
        if r.status_code == 200 and len(r.content) > 100:
            _FAVICON_CACHE_FILE.write_bytes(r.content)
            _favicon_bytes_cache = r.content
            return r.content
    except Exception as e:
        log(f"下载 favicon 失败: {e}", "AUTH", show=False)

    return None


# ============================================================
#  极验会话（普通登录验证码）
# ============================================================
_geetest_session = requests.Session()
_geetest_session.headers.update({
    "User-Agent": account.HEADERS["User-Agent"],
    "Referer": "https://passport.bilibili.com/login",
    "Origin": "https://passport.bilibili.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
})

_geetest_app = Flask("bili_geetest")


def _ensure_buvid():
    """确保会话里有 buvid3/buvid4，避免极验参数与登录请求被识别为两个客户端。"""
    try:
        if "buvid3" in _geetest_session.cookies:
            return
        j = _geetest_session.get(
            "https://api.bilibili.com/x/frontend/finger/spi",
            timeout=API_TIMEOUT).json()
        d = j.get("data") or {}
        if d.get("b_3"):
            _geetest_session.cookies.set(
                "buvid3", d["b_3"], domain=".bilibili.com")
        if d.get("b_4"):
            _geetest_session.cookies.set(
                "buvid4", d["b_4"], domain=".bilibili.com")
    except Exception:
        pass


def _geetest_cookie_dict():
    _ensure_buvid()
    try:
        return _geetest_session.cookies.get_dict()
    except Exception:
        return {}


# ============================================================
#  极验验证状态（提前定义，供风控段引用）
# ============================================================
_geetest_state = {
    "mode": "login",          # login / risk
    # 普通登录极验 3
    "gt": "", "challenge": "", "token": "",
    "challenge_time": 0,
    "validate": "", "seccode": "", "validate_challenge": "",
    "validate_time": 0,
    # 风控（极验4 为主，兼容极验3 兜底）
    "risk_tmp_token": "",
    "risk_request_id": "",
    "risk_geetest_version": 4,
    "risk_captcha_id": "",       # 极验4 captchaId（= gee_gt）
    "risk_challenge": "",        # gee_challenge，回传 B 站
    "risk_gt": "",               # 极验3 兜底
    "risk_token": "",            # 极验3 token / recaptcha_token
    "risk_recaptcha_token": "",
    "risk_recaptcha_type": "",
    "risk_ready": False,
    "risk_lot_number": "",
    "risk_captcha_output": "",
    "risk_pass_token": "",
    "risk_gen_time": "",
    "risk_captcha_type": "",
    "risk_validate": "",
    "risk_seccode": "",
    "risk_validate_challenge": "",
    "risk_time": 0,
    "risk_result": None,
    # ★ 登录返回的 cookie 持久化 + 短信 captcha_key
    "risk_base_cookies": {},
    "risk_captcha_key": "",
    # ★ tel/verify 返回的 verify code（exchange_cookie 唯一凭据）
    "risk_verify_code": "",
    "risk_b_ret": "",
    "risk_cross_domain_url": "",
    "risk_refresh_token": "",
}


# ============================================================
#  ★ 风控二次验证（status=2 / -2100）—— 极验4 + CSRF + exchange_cookie
# ============================================================
_risk_session = None
_risk_lock = threading.RLock()

# B站 web 端 CSRF cookie 名（统一为 bili_jct，其余为灰度兼容）
_CSRF_COOKIE_NAMES = ("bili_jct", "csrf", "csrf_token", "biliCSRF")


def risk_referer(tmp_token, request_id=""):
    """风控页地址，同时用作 safecenter POST 的 Referer。

    与浏览器实抓一致：gourl 带结尾斜杠，参数顺序
    gourl / request_id / source / tmp_token。
    """
    q = urllib.parse.urlencode({
        "gourl": GO_URL_RAW,
        "request_id": request_id,
        "source": "risk",
        "tmp_token": tmp_token,
    })
    return "https://passport.bilibili.com/pc/passport/riskVerify?" + q


def _safe_json(r):
    """容错解析：json → text → bili-status-code → 兜底 dict。

    服务端可能返回 content-encoding: br；若本机缺 brotli，
    resp.json() / resp.text 都可能失败。此时用响应头 bili-status-code
    兜底，避免把「服务端 200 成功」误判成 -1 失败。
    """
    try:
        d = r.json()
        if isinstance(d, dict):
            return d
    except Exception:
        pass

    raw = ""
    try:
        raw = (r.text or "").strip()
    except Exception:
        raw = ""

    if raw:
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    d = json.loads(line)
                    if isinstance(d, dict):
                        return d
                except Exception:
                    pass

    hdr = r.headers.get("bili-status-code")
    if hdr is not None:
        try:
            return {"code": int(hdr),
                    "message": "（响应体解码失败，取自 bili-status-code）",
                    "data": None}
        except (TypeError, ValueError):
            pass

    return {"code": -1, "message": raw[:200] or "空响应", "data": None}


def _cookie_dict_any(cookies):
    """dict / 'a=1; b=2' 字符串 / CookieJar → dict"""
    if not cookies:
        return {}
    if isinstance(cookies, str):
        out = {}
        for part in cookies.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip():
                    out[k.strip()] = v.strip()
        return out
    if isinstance(cookies, dict):
        return {str(k): str(v) for k, v in cookies.items()
                if v not in (None, "")}
    try:
        return requests.utils.dict_from_cookiejar(cookies)
    except Exception:
        return {}


def _merge_cookies(sess, cookies):
    """同时写到 .bilibili.com 和 passport.bilibili.com，避免子域匹配不上。"""
    d = _cookie_dict_any(cookies)
    for k, v in d.items():
        for dom in (".bilibili.com", "passport.bilibili.com"):
            try:
                sess.cookies.set_cookie(requests.cookies.create_cookie(
                    name=k, value=str(v), domain=dom, path="/"))
            except Exception:
                pass
    return d


def _ensure_buvid_into(sess):
    """会话里缺 buvid3/4 时补一对，避免被识别成新客户端。"""
    names = {c.name for c in sess.cookies}
    if "buvid3" in names or "buvid4" in names:
        return
    try:
        r = sess.get(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers={"User-Agent": account.HEADERS["User-Agent"],
                     "Referer": "https://www.bilibili.com/"},
            timeout=API_TIMEOUT)
        d = (_safe_json(r) or {}).get("data") or {}
        add = {}
        if d.get("b_3"):
            add["buvid3"] = d["b_3"]
        if d.get("b_4"):
            add["buvid4"] = d["b_4"]
        _merge_cookies(sess, add)
    except Exception as e:
        log(f"风控 buvid 预热失败: {e}", "AUTH", show=False)


def _account_cookie_dict():
    try:
        return account.get_cookie_dict() or {}
    except Exception:
        return {}


def set_risk_base_cookies(cookies):
    """把登录返回的 cookie 记进 state，任何时刻重建会话都能取回。"""
    d = _cookie_dict_any(cookies)
    if d:
        _geetest_state["risk_base_cookies"] = d
        has_csrf = any(d.get(k) for k in _CSRF_COOKIE_NAMES)
        log(f"风控 base_cookies: {sorted(d.keys())} "
            f"csrf={'Y' if has_csrf else 'N'}", "AUTH")
    return d


def _risk_csrf_token(sess=None):
    """取 CSRF token：会话 cookie 优先，其次 state 里持久化的 base_cookies。"""
    cands = []
    if sess is not None:
        try:
            cands.append(_cookie_dict_any(sess.cookies))
        except Exception:
            pass
    cands.append(_geetest_state.get("risk_base_cookies") or {})
    for src in cands:
        d = _cookie_dict_any(src)
        for name in _CSRF_COOKIE_NAMES:
            v = d.get(name)
            if v:
                return str(v)
    return ""


def _ensure_csrf_in_session(sess):
    """保证会话里存在 bili_jct，并返回它。"""
    if sess is None:
        return ""
    try:
        d = _cookie_dict_any(sess.cookies)
    except Exception:
        d = {}
    for name in _CSRF_COOKIE_NAMES:
        v = d.get(name)
        if v:
            if name != "bili_jct":
                _merge_cookies(sess, {"bili_jct": str(v)})
            return str(v)
    tok = _risk_csrf_token(sess)
    if tok:
        _merge_cookies(sess, {"bili_jct": tok})
    return tok


def _risk_params():
    """x-bili-* 三件套：与浏览器一致，放在 URL query 而不是 header。"""
    return {
        "x-bili-redirect": "1",
        "x-bili-locale-json": json.dumps(
            {"c_locale": {"language": "zh", "script": "Hans"},
             "always_translate": False},
            separators=(",", ":")),
        "x-bili-device-req-json": json.dumps(
            {"platform": "web", "device": "pc",
             "spmid": "333.1228", "mobi_app": "web_cn"},
            separators=(",", ":")),
    }


def _risk_api_headers(tmp_token="", request_id="", content_type=None):
    """safecenter 公共 header（只放浏览器真实会带的头）。

    显式声明 Accept-Encoding 排除 br：本机没装 brotli 时，
    requests 无法解码 content-encoding: br 的响应，resp.json() 会抛异常，
    导致日志里出现莫名其妙的“解析失败/假失败”。
    """
    h = {
        "User-Agent": account.HEADERS["User-Agent"],
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate",
        "Origin": "https://passport.bilibili.com",
        "Referer": (risk_referer(tmp_token, request_id) if tmp_token
                    else "https://passport.bilibili.com/"),
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if content_type:
        h["Content-Type"] = content_type
    return h


def _risk_headers():
    """兼容旧引用：普通 form POST 头。"""
    h = PASSPORT_H.copy()
    h["Content-Type"] = "application/x-www-form-urlencoded"
    h["Sec-Fetch-Site"] = "same-origin"
    return h


def _extract_risk_params(data):
    """兼容两种下发：{tmp_token, request_id} 或 {url: '...riskVerify?...'}"""
    data = data or {}
    tmp_token = data.get("tmp_token") or data.get("tmpToken") or ""
    request_id = data.get("request_id") or data.get("requestId") or ""
    url = data.get("url") or data.get("risk_url") or ""
    if url and (not tmp_token or not request_id):
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            tmp_token = tmp_token or (q.get("tmp_token") or [""])[0]
            request_id = request_id or (q.get("request_id") or [""])[0]
        except Exception:
            pass
    return tmp_token, request_id, url


def _cookies_from_payload(data):
    """从响应 JSON 里提取 cookie（兼容 cookie_info.cookies 结构）。"""
    d = (data or {}).get("data") or {}
    out = {}
    ci = d.get("cookie_info") or {}
    for item in (ci.get("cookies") or []):
        try:
            n = item.get("name")
            v = item.get("value")
        except Exception:
            continue
        if n and v:
            out[str(n)] = str(v)
    for n in ("SESSDATA", "bili_jct", "DedeUserID",
              "DedeUserID__ckMd5", "sid", "buvid3", "buvid4"):
        v = d.get(n)
        if v and n not in out:
            out[n] = str(v)
    return out


def _risk_rewarm(sess, tmp_token, request_id=""):
    """重新 GET 一次 riskVerify，让服务端刷新/下发 bili_jct，再取 csrf。"""
    if sess is None or not tmp_token:
        return ""
    try:
        r = sess.get(
            risk_referer(tmp_token, request_id),
            headers=_risk_api_headers(tmp_token, request_id, "text/html"),
            timeout=API_TIMEOUT)
        for k in _CSRF_COOKIE_NAMES:
            try:
                v = r.cookies.get(k)
            except Exception:
                v = None
            if v:
                _merge_cookies(sess, {"bili_jct": v})
                break
    except Exception as e:
        log(f"风控页重新预热失败: {e}", "AUTH")
    return _ensure_csrf_in_session(sess)


# ---------- body 工具 ----------
def _q(v):
    """严格 percent-encode（抓包里这些值本身都是纯字母数字/数字）。"""
    return urllib.parse.quote(str(v or ""), safe="")


def _append_csrf(body, csrf):
    """把 csrf 放到 body 末尾，并去掉 body 里已有的 csrf（若存在）。"""
    parts = [p for p in (body or "").split("&")
             if p and not p.startswith("csrf=")]
    if csrf:
        parts.append("csrf=" + _q(csrf))
    return "&".join(parts)


def _risk_post(sess, url, form=None, body=None, tmp_token="",
               request_id="", extra_params=None):
    """safecenter / exchange_cookie 统一 POST 出口（2026-11-26 抓包字节对齐版）。

    - body 支持两种：
        * form=dict   → requests 自动 form-encode，csrf 追加在最后；
        * body=str    → 调用方给「不含 csrf 的原始 body」，这里把 csrf 追加到末尾，
                        从而做到与浏览器抓包完全一致的字段顺序与编码；
    - x-bili-* 全部走 URL query；
    - -111 自动重新预热 riskVerify 刷新 bili_jct 后重试一次；
    - 非 200 / -400 打印原始响应，便于定位。

    返回 (解析后的 dict, response 或 None)。
    """
    body_orig = body
    csrf = _ensure_csrf_in_session(sess)
    if body_orig is not None:
        data = _append_csrf(body_orig, csrf)
    else:
        form = dict(form or {})
        if csrf:
            form["csrf"] = csrf
        data = form

    params = _risk_params()
    if extra_params:
        for k, v in extra_params.items():
            if v:
                params[k] = str(v)

    h = _risk_api_headers(
        tmp_token, request_id,
        "application/x-www-form-urlencoded")

    def _do_post():
        return sess.post(url, params=params, data=data,
                         headers=h, timeout=API_TIMEOUT)

    short = url.rsplit("/", 1)[-1]
    try:
        r = _do_post()
    except Exception as e:
        log(f"风控 POST {short} 请求异常: {e}", "AUTH")
        return {"code": -1, "message": f"请求失败: {e}"}, None

    res = _safe_json(r)
    log(f"风控 POST {short} http={r.status_code} "
        f"csrf={'Y' if csrf else 'N'} "
        f"bili-status={r.headers.get('bili-status-code', '-')} → "
        f"{res.get('code')} {res.get('message', '')}", "AUTH")

    if r.status_code >= 400 or res.get("code") == -400:
        body_txt = ""
        try:
            body_txt = (r.text or "")[:600]
        except Exception:
            body_txt = "（响应体无法解码）"
        log(f"风控 POST 异常响应({r.status_code}): {body_txt}", "AUTH")

    # CSRF 失效：重新预热风控页刷新 bili_jct 再试一次
    if res.get("code") == -111 and tmp_token:
        log("风控 -111，重新预热 riskVerify 刷新 bili_jct 后重试", "AUTH")
        _risk_rewarm(sess, tmp_token, request_id)
        csrf2 = _ensure_csrf_in_session(sess)
        if body_orig is not None:
            data = _append_csrf(body_orig, csrf2)
        else:
            form["csrf"] = csrf2
        try:
            r = _do_post()
            res = _safe_json(r)
            log(f"风控 POST(重试) {short} http={r.status_code} → "
                f"{res.get('code')} {res.get('message', '')}", "AUTH")
        except Exception as e:
            res = {"code": -1, "message": f"请求失败: {e}"}

    return res, r


def _make_risk_session(tmp_token, request_id="", base_cookies=None,
                       warm=True):
    """唯一的风控 session 工厂。

    合并优先级（后者覆盖前者）：
        极验会话(buvid3/4)  <  state 持久化  <  本次传入的 base_cookies
    ★ base_cookies 必须最后合并：否则旧的 bili_jct 会覆盖登录响应刚下发的
      新 bili_jct，导致后续 safecenter POST 全部 -111。
    仅当完全没有登录态时，才兜底使用已保存账号的 cookie。
    建好后主动 GET 一次 riskVerify，拿服务端下发的一次性会话 cookie。
    """
    global _risk_session
    s = requests.Session()
    s.headers.update({
        "User-Agent": account.HEADERS["User-Agent"],
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://passport.bilibili.com",
    })

    merged = {}
    merged.update(_cookie_dict_any(_geetest_cookie_dict()) or {})
    merged.update(_cookie_dict_any(
        _geetest_state.get("risk_base_cookies")) or {})
    merged.update(_cookie_dict_any(base_cookies) or {})

    has_login_state = bool(
        _cookie_dict_any(base_cookies)
        or _cookie_dict_any(_geetest_state.get("risk_base_cookies")))
    if not has_login_state:
        merged.update(_cookie_dict_any(_account_cookie_dict()) or {})

    _merge_cookies(s, merged)
    _ensure_buvid_into(s)

    if warm and tmp_token:
        try:
            s.get(risk_referer(tmp_token, request_id),
                  headers=_risk_api_headers(tmp_token, request_id,
                                            "text/html"),
                  timeout=API_TIMEOUT)
        except Exception as e:
            log(f"风控页预热失败: {e}", "AUTH")

    _ensure_csrf_in_session(s)

    log(f"风控会话 cookies: {sorted({c.name for c in s.cookies})} "
        f"csrf={'Y' if _risk_csrf_token(s) else 'N'}", "AUTH")
    with _risk_lock:
        _risk_session = s
    return s


def start_risk_flow(tmp_token, request_id="", base_cookies=None):
    """初始化一次风控流程（极验4）。base_cookies 会被持久化进 state。"""
    global _risk_session
    with _risk_lock:
        st = _geetest_state
        if base_cookies:
            set_risk_base_cookies(base_cookies)

        st["mode"] = "risk"
        st["risk_tmp_token"] = tmp_token
        st["risk_request_id"] = request_id
        st["risk_geetest_version"] = RISK_GEETEST_VERSION
        st["risk_captcha_id"] = ""
        st["risk_challenge"] = ""
        st["risk_gt"] = ""
        st["risk_token"] = ""
        st["risk_recaptcha_token"] = ""
        st["risk_recaptcha_type"] = ""
        st["risk_ready"] = False
        st["risk_lot_number"] = ""
        st["risk_captcha_output"] = ""
        st["risk_pass_token"] = ""
        st["risk_gen_time"] = ""
        st["risk_captcha_type"] = ""
        st["risk_validate"] = ""
        st["risk_seccode"] = ""
        st["risk_validate_challenge"] = ""
        st["risk_time"] = 0
        st["risk_result"] = None
        st["risk_captcha_key"] = ""
        st["risk_verify_code"] = ""
        st["risk_b_ret"] = ""
        st["risk_cross_domain_url"] = ""
        st["risk_refresh_token"] = ""

        _make_risk_session(tmp_token, request_id, base_cookies, warm=True)
        log(f"风控流程已初始化: tmp_token={tmp_token[:16]}... "
            f"request_id={request_id[:12]}...", "AUTH")
        return True


def reset_risk_flow():
    global _risk_session
    with _risk_lock:
        _risk_session = None
        _geetest_state["risk_result"] = None
        _geetest_state["risk_ready"] = False
        _geetest_state["risk_verify_code"] = ""
        _geetest_state["risk_cross_domain_url"] = ""


def fetch_risk_captcha():
    """获取风控验证码参数：POST /x/safecenter/captcha/pre
    真实 body：source=risk&csrf=<bili_jct>
    """
    global _risk_session
    with _risk_lock:
        st = _geetest_state
        tmp_token = (st.get("risk_tmp_token") or "").strip()
        request_id = (st.get("risk_request_id") or "").strip()
        if _risk_session is None:
            _make_risk_session(tmp_token, request_id, warm=True)

        data, _r = _risk_post(
            _risk_session, RISK_CAPTCHA_PRE,
            form={"source": "risk"}, tmp_token=tmp_token,
            request_id=request_id)

        # 会话失效 → 带 base_cookies 重建后重试一次
        if data.get("code") == -101:
            log("风控 captcha/pre -101，重建风控会话后重试", "AUTH")
            sess = _make_risk_session(
                tmp_token, request_id,
                st.get("risk_base_cookies"), warm=True)
            data, _r = _risk_post(
                sess, RISK_CAPTCHA_PRE,
                form={"source": "risk"}, tmp_token=tmp_token,
                request_id=request_id)

        if data.get("code") != 0:
            log(f"风控验证码参数获取失败: {data}", "AUTH")
            return data

        d = data.get("data") or {}
        gee = d.get("geetest") or {}
        rt = str(d.get("recaptcha_type") or "").lower()

        captcha_id = (gee.get("gt") or d.get("gee_gt")
                      or d.get("gt") or "")
        challenge = (gee.get("challenge") or d.get("gee_challenge")
                     or d.get("challenge") or "")
        recaptcha_token = (d.get("recaptcha_token")
                           or d.get("recaptchaToken")
                           or d.get("token") or "")
        b_ret = (d.get("b_ret") or d.get("gee_b_ret")
                 or gee.get("b_ret") or "")

        if "geetest4" in rt or rt.endswith("v4") or rt == "4":
            version = 4
        elif "geetest3" in rt or rt == "geetest" or rt == "3":
            version = 3
        elif gee.get("gt") and gee.get("challenge"):
            version = 3
        else:
            version = RISK_GEETEST_VERSION

        st["risk_geetest_version"] = version
        st["risk_captcha_id"] = captcha_id
        st["risk_gt"] = captcha_id
        st["risk_challenge"] = challenge
        st["risk_token"] = recaptcha_token
        st["risk_recaptcha_token"] = recaptcha_token
        st["risk_recaptcha_type"] = rt or (
            "geetest4" if version == 4 else "geetest3")
        st["risk_b_ret"] = str(b_ret or "")
        st["risk_ready"] = False
        st["risk_lot_number"] = ""
        st["risk_captcha_output"] = ""
        st["risk_pass_token"] = ""
        st["risk_gen_time"] = ""
        st["risk_captcha_type"] = ""
        st["risk_validate"] = ""
        st["risk_seccode"] = ""
        st["risk_validate_challenge"] = ""
        st["risk_result"] = None
        st["risk_time"] = time.time()

        log(f"风控验证码参数: version={version} "
            f"captcha_id={(captcha_id or '')[:12]}... "
            f"recaptcha_token={'Y' if recaptcha_token else 'N'}", "AUTH")
        return data


def risk_send_sms(captcha_key="", tel=""):
    """风控页——发送短信验证码（按浏览器实抓字段）。

    真实 body（835 字节）：
        tmp_code=<tmp_token>
        sms_type=loginTelCheck
        recaptcha_token=<captcha/pre 下发>
        gee_lot_number / gee_captcha_output / gee_pass_token / gee_gen_time
        csrf=<bili_jct>
    """
    with _risk_lock:
        st = _geetest_state
        tmp_token = (st.get("risk_tmp_token") or "").strip()
        request_id = (st.get("risk_request_id") or "").strip()
        if not tmp_token:
            return {"code": -101,
                    "message": "风控会话缺少 tmp_token，请重新触发登录",
                    "data": None}

        lot = st.get("risk_lot_number", "")
        out = st.get("risk_captcha_output", "")
        ptk = st.get("risk_pass_token", "")
        gtm = st.get("risk_gen_time", "")
        if not (lot and out and ptk and gtm):
            return {"code": -1,
                    "message": "尚未完成极验验证，请先在浏览器中完成"}

        recaptcha_token = st.get("risk_recaptcha_token", "")
        if not recaptcha_token:
            return {"code": -1,
                    "message": "缺少 recaptcha_token，请点「重新验证」刷新"}

        base_payload = {
            "tmp_code": tmp_token,
            "recaptcha_token": recaptcha_token,
            "gee_lot_number": lot,
            "gee_captcha_output": out,
            "gee_pass_token": ptk,
            "gee_gen_time": gtm,
        }
        if captcha_key:
            base_payload["captcha_key"] = captcha_key

        res = {"code": -1, "message": "未知错误"}
        for attempt in range(1, 4):
            sess = _risk_session
            if sess is None:
                sess = _make_risk_session(
                    tmp_token, request_id,
                    st.get("risk_base_cookies"), warm=True)

            # 第一轮用 sms_type（浏览器实抓）；若 -400 再退回 type 兜底
            payload = dict(base_payload)
            payload["sms_type"] = "loginTelCheck"
            res, _ = _risk_post(
                sess, RISK_SMS_SEND, form=payload,
                tmp_token=tmp_token, request_id=request_id)

            if res.get("code") == -400:
                log("风控发短信 -400，尝试 type=loginTelCheck 兜底", "AUTH")
                payload = dict(base_payload)
                payload["type"] = "loginTelCheck"
                res, _ = _risk_post(
                    sess, RISK_SMS_SEND, form=payload,
                    tmp_token=tmp_token, request_id=request_id)

            if res.get("code") not in (-101, -111, -400):
                break

            log(f"风控发短信 {res.get('code')}，"
                f"重建风控会话后重试（第 {attempt} 次）", "AUTH")
            _make_risk_session(
                tmp_token, request_id,
                st.get("risk_base_cookies"), warm=True)

        if res.get("code") == 0:
            d = res.get("data") or {}
            if d.get("captcha_key"):
                st["risk_captcha_key"] = d["captcha_key"]
            log("风控短信已发送", "AUTH")
        else:
            log(f"风控短信发送失败: {res}", "AUTH")
        return res


def risk_submit_sms(code, captcha_key=""):
    """风控页——提交短信验证码，并自动完成 exchange_cookie 换登录态。
    返回 (verify_res, fresh_cookies)。

    端点 /x/safecenter/login/tel/verify，字段严格对齐浏览器实抓（2026-11-26）：
        tmp_code / captcha_key / type=loginTelCheck /
        code / request_id / source=risk / csrf（在最后）
    ★ 本端点用 type（不是 sms_type），且要带 request_id 与 source=risk。
    ★ code=86202 表示“验证码错误”（正常业务失败），绝不重试。
    ★ 成功后：用响应里的 data.code 去调 exchange_cookie 换 SESSDATA，
      这才是 B 站真正的“登录完成”动作（tmp_token 换不到 Cookie）。
    """
    with _risk_lock:
        st = _geetest_state
        tmp_token = (st.get("risk_tmp_token") or "").strip()
        request_id = (st.get("risk_request_id") or "").strip()
        if not tmp_token:
            return {"code": -101,
                    "message": "风控会话缺少 tmp_token，请重新触发登录"}, {}

        ck_in = (captcha_key
                 or st.get("risk_captcha_key") or "").strip()
        code = str(code).strip()
        if not code:
            return {"code": -1, "message": "请输入短信验证码"}, {}
        if not ck_in:
            return {"code": -1,
                    "message": "未获取到 captcha_key，请先发送短信"}, {}

        # 严格按抓包顺序拼 body（csrf 由 _risk_post 追加到末尾）
        parts = [
            "tmp_code=" + _q(tmp_token),
            "captcha_key=" + _q(ck_in),
            "type=loginTelCheck",
            "code=" + _q(code),
        ]
        if request_id:
            parts.append("request_id=" + _q(request_id))
        parts.append("source=risk")
        body = "&".join(parts)

        res = {"code": -1, "message": "未知错误"}
        fresh = {}

        for _attempt in range(2):
            sess = _risk_session
            if sess is None:
                sess = _make_risk_session(
                    tmp_token, request_id,
                    st.get("risk_base_cookies"), warm=True)

            res, _r = _risk_post(
                sess, RISK_TEL_VERIFY, body=body,
                tmp_token=tmp_token, request_id=request_id)

            c = res.get("code")
            if c == 0:
                st["risk_result"] = res
                vcode = str((res.get("data") or {}).get("code") or "")
                st["risk_verify_code"] = vcode
                log(f"风控短信验证通过: verify_code={'Y' if vcode else 'N'}",
                    "AUTH")
                if vcode:
                    ex, fresh = exchange_cookie_sync(
                        vcode, tmp_token, request_id)
                    if not fresh:
                        log(f"exchange_cookie 未拿到 Cookie: "
                            f"{ex.get('code')} {ex.get('message', '')}",
                            "AUTH")
                return res, fresh

            if c in (-101, -111):
                log(f"风控提交验证码 {c}，重建会话后重试", "AUTH")
                _make_risk_session(
                    tmp_token, request_id,
                    st.get("risk_base_cookies"), warm=True)
                continue

            # 86202 验证码错误 / 其他业务码：直接返回，不重试
            log(f"风控提交验证码失败: {c} {res.get('message', '')}", "AUTH")
            return res, fresh

        return res, fresh


def exchange_cookie_sync(code="", tmp_token="", request_id=""):
    """用 tel/verify 返回的 code 换最终 Cookie。返回 (data, fresh_cookies)。

    真实请求（2026-11-26 抓包）：
        POST /x/passport-login/web/exchange_cookie
             ?x-bili-redirect=1&x-bili-locale-json=...&x-bili-device-req-json=...[&b_ret=...]
        body: source=risk&code=<verify code>&go_url=https:%2F%2Fwww.bilibili.com%2F&csrf=<bili_jct>

    响应：
        Set-Cookie: SESSDATA / bili_jct / DedeUserID / DedeUserID__ckMd5 / sid / default_sites
        body: {"code":0,"ttl":1,"data":{"url":"<crossDomain>","refresh_token":"..."}}

    ★ 只返回「本次 exchange 响应下发的 cookie」，不要返回整只 session cookie jar，
      否则风控会话里原有的旧 SESSDATA 会让上层误判登录成功。
    """
    with _risk_lock:
        st = _geetest_state
        code = str(code or st.get("risk_verify_code") or "").strip()
        tmp_token = (tmp_token or st.get("risk_tmp_token") or "").strip()
        request_id = (request_id or st.get("risk_request_id") or "").strip()
        if not code:
            return {"code": -1,
                    "message": "缺少 tel/verify 返回的 code，无法换取 Cookie"}, {}

        sess = _risk_session
        if sess is None:
            sess = _make_risk_session(
                tmp_token, request_id,
                st.get("risk_base_cookies"), warm=False)

        # 与浏览器完全一致的 body（go_url 只编码斜杠）
        body = f"source=risk&code={_q(code)}&go_url={GO_URL_ENC}"

        extra = {}
        b_ret = (st.get("risk_b_ret") or "").strip()
        if b_ret:
            extra["b_ret"] = b_ret

        res, r = _risk_post(
            sess, EXCHANGE_COOKIE_URL, body=body,
            tmp_token=tmp_token, request_id=request_id,
            extra_params=extra)

        fresh = {}
        if r is not None:
            # r.cookies 只包含「本次响应 Set-Cookie」，这是关键
            fresh.update(_cookie_dict_any(r.cookies))
        fresh.update(_cookies_from_payload(res))
        if fresh:
            _merge_cookies(sess, fresh)

        if res.get("code") == 0:
            d = res.get("data") or {}
            st["risk_cross_domain_url"] = d.get("url") or ""
            st["risk_refresh_token"] = d.get("refresh_token") or ""
            log(f"exchange_cookie OK cookies={sorted(fresh)} "
                f"crossDomain={'Y' if st['risk_cross_domain_url'] else 'N'}",
                "AUTH")
        else:
            log(f"exchange_cookie 失败: {res}", "AUTH")

        return res, fresh


def get_risk_cross_domain_url():
    """exchange_cookie 返回的 crossDomain 跳转地址（可交给浏览器完成全域登录）。"""
    try:
        return _geetest_state.get("risk_cross_domain_url") or ""
    except Exception:
        return ""


# ---------- 兼容旧异步接口 ----------
async def api_risk_verify_send_sms(tmp_token, csrf=""):
    return await asyncio.to_thread(risk_send_sms, "")


async def api_risk_verify_submit_sms(tmp_token, code, csrf=""):
    res, _ = await asyncio.to_thread(risk_submit_sms, code, "")
    return res


async def api_exchange_cookie(tmp_token):
    return await asyncio.to_thread(exchange_cookie_sync, "")


# ============================================================
#  极验 3 页面（普通登录；风控回退时也用）
# ============================================================
GEETEST_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="theme-color" content="#00a1d6">
<title>B站人机验证</title>
<link rel="icon" type="image/x-icon" href="/favicon.ico">
<link rel="shortcut icon" type="image/x-icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/favicon.ico">
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; background: #f4f5f7; height: 100%; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
    color: #222; padding: 24px 16px;
    padding-bottom: calc(16px + env(safe-area-inset-bottom));
    font-size: 16px;
    display: flex; flex-direction: column;
    min-height: 100vh;
  }
  .card {
    background: #fff; border-radius: 16px; padding: 22px;
    margin: 0 auto; max-width: 480px; width: 100%;
    box-shadow: 0 4px 16px rgba(0,0,0,.06);
  }
  h2 { margin: 0 0 8px; font-size: 18px; font-weight: 600; text-align: center; }
  .sub { font-size: 13px; color: #888; text-align: center; margin-bottom: 18px; }
  #captcha-box {
    margin: 6px 0 14px; min-height: 50px;
    display: flex; justify-content: center; align-items: center;
  }
  .ttl {
    font-size: 12px; color: #f60; text-align: center;
    margin-top: 8px; min-height: 16px;
  }
  .ttl.warn { color: #c33; font-weight: 600; }
  .status {
    font-size: 14px; text-align: center; margin-top: 16px;
    min-height: 22px; line-height: 1.5;
  }
  .status.ok { color: #2a8f2a; font-weight: 600; }
  .status.err { color: #c33; }
  .done-box { display: none; text-align: center; padding: 30px 16px; }
  .done-box.show { display: block; }
  .done-icon { font-size: 60px; line-height: 1; margin-bottom: 14px; }
  .done-title { font-size: 20px; font-weight: 600; color: #2a8f2a; margin-bottom: 10px; }
  .done-tip { font-size: 14px; color: #666; line-height: 1.7; }
  .done-tip strong { color: #00a1d6; }
</style>
<script src="https://static.geetest.com/static/js/gt.0.4.9.js"></script>
</head>
<body>

<div class="card" id="verify-card">
  <h2>B站人机验证</h2>
  <div class="sub">请完成下方验证，完成后回到桌面程序</div>
  <div id="captcha-box">加载验证码中...</div>
  <div class="ttl" id="ttl"></div>
  <div class="status" id="status"></div>
</div>

<div class="card done-box" id="done-card">
  <div class="done-icon">✓</div>
  <div class="done-title">验证成功</div>
  <div class="done-tip">
    请回到<strong>桌面程序</strong>，登录将自动继续。<br>
    本页面可以关闭。
  </div>
</div>

<script>
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var ttlTimer = null;
  var submitted = false;

  function setStatus(text, cls) {
    var el = $("status");
    el.textContent = text || "";
    el.className = "status" + (cls ? " " + cls : "");
  }

  function startTtlCountdown(seconds) {
    if (ttlTimer) clearInterval(ttlTimer);
    var left = seconds;
    function tick() {
      var el = $("ttl");
      if (left <= 0) {
        el.textContent = "验证已超时，请刷新页面重新验证";
        el.className = "ttl warn";
        clearInterval(ttlTimer); ttlTimer = null;
        return;
      }
      var m = Math.floor(left / 60), s = left % 60;
      el.textContent = "剩余有效时间 " + m + ":" + (s < 10 ? "0" + s : s);
      el.className = "ttl" + (left <= 60 ? " warn" : "");
      left--;
    }
    tick();
    ttlTimer = setInterval(tick, 1000);
  }

  function showDone() {
    $("verify-card").style.display = "none";
    $("done-card").classList.add("show");
  }

  function initCaptcha() {
    setStatus("加载验证码中...");
    $("captcha-box").innerHTML = "加载验证码中...";

    fetch("/api/captcha", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data.gt || !data.challenge) {
          setStatus("获取验证参数失败，请刷新页面重试", "err");
          return;
        }
        startTtlCountdown(data.ttl || 300);

        initGeetest({
          gt: data.gt,
          challenge: data.challenge,
          offline: false, new_captcha: true,
          product: "popup", lang: "zh-cn", width: "100%"
        }, function (captcha) {
          $("captcha-box").innerHTML = "";
          captcha.appendTo("#captcha-box");
          setStatus("请点击上方按钮完成验证");

          captcha.onSuccess(function () {
            if (submitted) return;
            submitted = true;

            var r = captcha.getValidate();
            setStatus("验证成功，正在提交...", "ok");

            fetch("/api/submit-geetest", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(r)
            })
            .then(function (res) { return res.json(); })
            .then(function (d) {
              if (d.ok) {
                showDone();
                if (ttlTimer) clearInterval(ttlTimer);
                try {
                  if (window.navigator && window.navigator.vibrate) {
                    window.navigator.vibrate(200);
                  }
                } catch (e) {}
              } else {
                submitted = false;
                setStatus("提交失败：" + (d.msg || ""), "err");
              }
            })
            .catch(function (e) {
              submitted = false;
              setStatus("网络错误：" + e, "err");
            });
          });

          captcha.onError(function () {
            setStatus("验证出错，请刷新重试", "err");
          });
        });
      })
      .catch(function (e) {
        setStatus("初始化失败：" + e, "err");
      });
  }

  initCaptcha();
})();
</script>
</body>
</html>
"""


# ============================================================
#  极验 4 页面（风控专用）
# ============================================================
RISK_GEETEST4_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="theme-color" content="#00a1d6">
<title>B站安全验证</title>
<link rel="icon" type="image/x-icon" href="/favicon.ico">
<link rel="shortcut icon" type="image/x-icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/favicon.ico">
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; background: #f4f5f7; height: 100%; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
    color: #222; padding: 24px 16px;
    padding-bottom: calc(16px + env(safe-area-inset-bottom));
    font-size: 16px;
    display: flex; flex-direction: column;
    min-height: 100vh;
  }
  .card {
    background: #fff; border-radius: 16px; padding: 22px;
    margin: 0 auto; max-width: 480px; width: 100%;
    box-shadow: 0 4px 16px rgba(0,0,0,.06);
  }
  h2 { margin: 0 0 8px; font-size: 18px; font-weight: 600; text-align: center; }
  .sub { font-size: 13px; color: #888; text-align: center; margin-bottom: 18px; line-height: 1.7; }
  #captcha-box {
    margin: 8px 0 14px; min-height: 50px;
    display: flex; justify-content: center; align-items: center;
  }
  .status {
    font-size: 14px; text-align: center; margin-top: 12px;
    min-height: 22px; line-height: 1.5;
  }
  .status.ok { color: #2a8f2a; font-weight: 600; }
  .status.err { color: #c33; }
  .done-box { display: none; text-align: center; padding: 30px 16px; }
  .done-box.show { display: block; }
  .done-icon { font-size: 60px; line-height: 1; margin-bottom: 14px; }
  .done-title { font-size: 20px; font-weight: 600; color: #2a8f2a; margin-bottom: 10px; }
  .done-tip { font-size: 14px; color: #666; line-height: 1.7; }
  .done-tip strong { color: #00a1d6; }
</style>
<script src="https://static.geetest.com/v4/gt4.js"></script>
</head>
<body>

<div class="card" id="verify-card">
  <h2>账号安全验证</h2>
  <div class="sub">检测到登录环境异常，请完成下方图标点选验证<br>完成后回到桌面程序继续</div>
  <div id="captcha-box">加载验证中...</div>
  <div class="status" id="status"></div>
</div>

<div class="card done-box" id="done-card">
  <div class="done-icon">✓</div>
  <div class="done-title">验证成功</div>
  <div class="done-tip">
    请回到<strong>桌面程序</strong>，在弹窗中输入手机验证码。<br>
    本页面可以关闭。
  </div>
</div>

<script>
(function () {
  var CAPTCHA_ID = "__CAPTCHA_ID__";
  var done = false;

  function $(id) { return document.getElementById(id); }

  function setStatus(text, cls) {
    var el = $("status");
    el.textContent = text || "";
    el.className = "status" + (cls ? " " + cls : "");
  }

  function showDone() {
    $("verify-card").style.display = "none";
    $("done-card").classList.add("show");
  }

  function submitPayload(payload) {
    return fetch("/api/submit-risk-geetest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); });
  }

  if (!CAPTCHA_ID) {
    setStatus("缺少验证参数，请回到程序重新发起安全验证", "err");
    return;
  }

  initGeetest4({
    captchaId: CAPTCHA_ID,
    product: "bind",
    language: "zho",
    protocol: "https://",
    hideBar: [],
    mask: { outside: false, bgColor: "#0000004d" }
  }, function (captcha) {
    captcha.onReady(function () {
      setStatus("请点击按钮完成图标点选验证");
      try { captcha.showCaptcha(); } catch (e) {}
    }).onSuccess(function (obj) {
      if (done) return;
      var v = (obj && obj.getValidate) ? obj.getValidate()
                                       : captcha.getValidate();
      v = v || {};
      var payload = {
        lot_number:     v.lot_number     || "",
        captcha_output: v.captcha_output || "",
        pass_token:     v.pass_token     || "",
        gen_time:       v.gen_time       || "",
        captcha_type:   v.captcha_type   || "",
        captcha_id:     CAPTCHA_ID
      };
      if (!payload.lot_number || !payload.captcha_output ||
          !payload.pass_token || !payload.gen_time) {
        setStatus("极验返回字段不完整，请重新验证", "err");
        return;
      }
      setStatus("验证成功，正在提交...", "ok");
      submitPayload(payload).then(function (d) {
        if (d && d.ok) {
          done = true;
          showDone();
          try {
            if (window.navigator && window.navigator.vibrate) {
              window.navigator.vibrate(200);
            }
          } catch (e) {}
        } else {
          setStatus("提交失败：" + ((d && d.msg) || "未知错误"), "err");
        }
      }).catch(function (e) {
        setStatus("网络错误：" + e, "err");
      });
    }).onError(function (err) {
      setStatus("验证出错：" + ((err && err.msg) || JSON.stringify(err)), "err");
    }).onClose(function () {
      if (!done) setStatus("验证窗口已关闭，请点击按钮重新验证");
    });
    try { captcha.appendTo("#captcha-box"); } catch (e) {}
  });
})();
</script>
</body>
</html>
"""


# ============================================================
#  极验服务路由
# ============================================================
def _geetest_fetch_captcha():
    _ensure_buvid()
    r = _geetest_session.get(CAPTCHA_URL, timeout=API_TIMEOUT)
    data = r.json()
    if data.get("code") != 0:
        raise RuntimeError(f"captcha 接口失败: {data}")
    g = data["data"]["geetest"]
    _geetest_state["gt"] = g.get("gt", "")
    _geetest_state["challenge"] = g.get("challenge", "")
    _geetest_state["token"] = data["data"].get("token", "")
    _geetest_state["challenge_time"] = time.time()
    _geetest_state["validate"] = ""
    _geetest_state["seccode"] = ""
    _geetest_state["validate_challenge"] = ""


def _geetest_challenge_expired():
    return time.time() - _geetest_state["challenge_time"] > CHALLENGE_TTL


def _risk_challenge_expired():
    t = _geetest_state.get("risk_time", 0)
    return (not t) or (time.time() - t > CHALLENGE_TTL)


_geetest_callback = None
_risk_callback = None


def set_geetest_callback(cb):
    global _geetest_callback
    _geetest_callback = cb


def set_risk_callback(cb):
    global _risk_callback
    _risk_callback = cb


def _fire_geetest_callback():
    if not _geetest_callback:
        return
    result = {
        "gt": _geetest_state["gt"],
        "challenge": _geetest_state["challenge"],
        "token": _geetest_state["token"],
        "validate": _geetest_state["validate"],
        "seccode": _geetest_state["seccode"],
    }
    try:
        _geetest_callback(result)
    except Exception as e:
        log(f"极验回调异常: {e}", "AUTH")


def _fire_risk_callback():
    if not _risk_callback:
        return
    try:
        _risk_callback(dict(_geetest_state.get("risk_result") or {}))
    except Exception as e:
        log(f"风控极验回调异常: {e}", "AUTH")


@_geetest_app.route("/")
def _geetest_index():
    try:
        _geetest_fetch_captcha()
    except Exception as e:
        log(f"获取 captcha 失败: {e}", "AUTH")
    return render_template_string(GEETEST_PAGE)


@_geetest_app.route("/risk")
def _geetest_risk_index():
    """风控页面：默认极验4；服务端若回退极验3 自动用旧页面。

    注意：这里重建会话时必须把已持久化的 base_cookies 传回去，
    否则会话变匿名 → 后续 /x/safecenter/* 全部 -101。
    """
    tmp_token = request.args.get("tmp_token", "")
    request_id = request.args.get("request_id", "")

    with _risk_lock:
        if _risk_session is None or \
                _geetest_state.get("risk_tmp_token") != tmp_token:
            try:
                start_risk_flow(tmp_token, request_id,
                                _geetest_state.get("risk_base_cookies") or None)
            except Exception as e:
                log(f"初始化风控会话失败: {e}", "AUTH")
        try:
            fetch_risk_captcha()
        except Exception as e:
            log(f"获取风控 captcha 失败: {e}", "AUTH")

        version = _geetest_state.get("risk_geetest_version", 4)
        captcha_id = _geetest_state.get("risk_captcha_id", "")

    if version == 3 and _geetest_state.get("risk_gt"):
        # 兜底：服务端偶发回退极验3
        page = (GEETEST_PAGE
                .replace('"/api/captcha"', '"/api/risk-captcha"')
                .replace('"/api/submit-geetest"', '"/api/submit-risk-geetest"')
                .replace("登录将自动继续", "请在弹窗中输入手机验证码"))
        return Response(page, mimetype="text/html")

    page = RISK_GEETEST4_PAGE.replace("__CAPTCHA_ID__", captcha_id)
    return Response(page, mimetype="text/html")


@_geetest_app.route("/favicon.ico")
def _geetest_favicon():
    data = _get_favicon_bytes()
    if not data:
        return Response(b"", status=204)
    return Response(
        data,
        mimetype="image/x-icon",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Content-Type": "image/x-icon",
        })


@_geetest_app.route("/api/captcha")
def _geetest_api_captcha():
    if not _geetest_state["challenge"] or _geetest_challenge_expired():
        try:
            _geetest_fetch_captcha()
        except Exception as e:
            log(f"刷新 captcha 失败: {e}", "AUTH")
    left = max(0, int(
        CHALLENGE_TTL - (time.time() - _geetest_state["challenge_time"])))
    return jsonify({
        "gt": _geetest_state["gt"],
        "challenge": _geetest_state["challenge"],
        "ttl": left,
    })


@_geetest_app.route("/api/risk-captcha")
def _geetest_api_risk_captcha():
    with _risk_lock:
        if not _geetest_state.get("risk_captcha_id") or _risk_challenge_expired():
            try:
                fetch_risk_captcha()
            except Exception as e:
                log(f"刷新风控 captcha 失败: {e}", "AUTH")
        left = 0
        t = _geetest_state.get("risk_time", 0)
        if t:
            left = max(0, int(CHALLENGE_TTL - (time.time() - t)))
        return jsonify({
            "version": _geetest_state.get("risk_geetest_version", 4),
            "captcha_id": _geetest_state.get("risk_captcha_id", ""),
            "gt": _geetest_state.get("risk_gt", ""),
            "challenge": _geetest_state.get("risk_challenge", ""),
            "ttl": left,
        })


@_geetest_app.route("/api/submit-geetest", methods=["POST"])
def _geetest_api_submit():
    d = request.get_json(force=True) or {}
    validate = d.get("geetest_validate", "")
    seccode = d.get("geetest_seccode", "")
    challenge_from_client = d.get("geetest_challenge", "")

    if challenge_from_client and \
            challenge_from_client != _geetest_state["challenge"]:
        return jsonify({"ok": False, "msg": "challenge 不匹配"})

    if seccode and "|" not in seccode:
        seccode = seccode + "|jordan"
    if not validate or not seccode:
        return jsonify({"ok": False, "msg": "参数为空"})

    _geetest_state["validate"] = validate
    _geetest_state["seccode"] = seccode
    _geetest_state["validate_challenge"] = _geetest_state["challenge"]
    _geetest_state["validate_time"] = time.time()

    log(f"极验通过: validate={validate[:40]}...", "AUTH")
    _fire_geetest_callback()
    return jsonify({"ok": True})


@_geetest_app.route("/api/submit-risk-geetest", methods=["POST"])
def _geetest_api_submit_risk():
    d = request.get_json(force=True, silent=True) or \
        request.form.to_dict() or {}

    # ---------- 极验4（主路径）----------
    lot = str(d.get("lot_number") or "")
    out = str(d.get("captcha_output") or "")
    ptk = str(d.get("pass_token") or "")
    gtm = str(d.get("gen_time") or "")
    ctype = str(d.get("captcha_type") or "")

    if lot and out and ptk and gtm:
        with _risk_lock:
            st = _geetest_state
            st["risk_lot_number"] = lot
            st["risk_captcha_output"] = out
            st["risk_pass_token"] = ptk
            st["risk_gen_time"] = gtm
            st["risk_captcha_type"] = ctype
            st["risk_ready"] = True
            st["risk_result"] = {
                "version": 4,
                "captcha_id": st.get("risk_captcha_id", ""),
                "challenge": st.get("risk_challenge", ""),
                "lot_number": lot,
                "captcha_output": out,
                "pass_token": ptk,
                "gen_time": gtm,
                "captcha_type": ctype,
            }
        log(f"风控极验4 通过: lot={lot[:16]}...", "AUTH")
        _fire_risk_callback()
        return jsonify({"ok": True, "msg": "OK"})

    # ---------- 极验3（回退路径）----------
    validate = d.get("geetest_validate", "") or d.get("validate", "")
    seccode = d.get("geetest_seccode", "") or d.get("seccode", "")
    challenge = d.get("geetest_challenge", "") or d.get("challenge", "")

    if not validate or not seccode:
        return jsonify({"ok": False, "msg": "参数为空"})
    if "|" not in seccode:
        seccode = seccode + "|jordan"

    with _risk_lock:
        _geetest_state["risk_validate"] = validate
        _geetest_state["risk_seccode"] = seccode
        _geetest_state["risk_validate_challenge"] = (
            challenge or _geetest_state.get("risk_challenge", ""))
        _geetest_state["risk_result"] = {
            "version": 3,
            "challenge": challenge or _geetest_state.get("risk_challenge", ""),
            "validate": validate,
            "seccode": seccode,
        }

    log(f"风控极验3 通过: validate={validate[:30]}...", "AUTH")
    _fire_risk_callback()
    return jsonify({"ok": True})


@_geetest_app.route("/api/status")
def _geetest_api_status():
    return jsonify({
        "has_challenge": bool(_geetest_state["challenge"]),
        "expired": _geetest_challenge_expired(),
        "verified": bool(_geetest_state["validate"]),
        "risk_verified": bool(_geetest_state.get("risk_result")),
        "risk_ready": bool(_geetest_state.get("risk_ready")),
        "risk_version": _geetest_state.get("risk_geetest_version", 4),
        "has_verify_code": bool(_geetest_state.get("risk_verify_code")),
    })


# ============================================================
#  登录桥（本地 Flask 服务 + 浏览器）
# ============================================================
class LoginBridge:
    def __init__(self, port=8080):
        self.port = port
        self.host = "0.0.0.0"
        self._thread = None
        self._running = False

        self._geetest_event = threading.Event()
        self._geetest_result = None
        self._geetest_lock = threading.Lock()

        self._risk_event = threading.Event()
        self._risk_result = None
        self._risk_lock = threading.Lock()

    def start(self):
        if self._running:
            return True

        set_geetest_callback(self._on_geetest_ok)
        set_risk_callback(self._on_risk_ok)

        def _run():
            try:
                _geetest_app.run(
                    host=self.host, port=self.port,
                    debug=False, threaded=True, use_reloader=False)
            except Exception as e:
                log_err(f"验证服务异常退出: {e}")

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        self._running = True
        log(f"验证服务已启动: {self.get_login_url()}", "LOGIN")
        return True

    def stop(self):
        self._running = False

    def _on_geetest_ok(self, result):
        with self._geetest_lock:
            self._geetest_result = dict(result)
        self._geetest_event.set()
        log("收到极验结果", "LOGIN")

    def _on_risk_ok(self, result):
        with self._risk_lock:
            self._risk_result = dict(result)
        self._risk_event.set()
        log("收到风控极验结果", "LOGIN")

    def reset_geetest(self):
        self._geetest_event.clear()
        with self._geetest_lock:
            self._geetest_result = None

    def reset_risk(self):
        self._risk_event.clear()
        with self._risk_lock:
            self._risk_result = None

    def wait_geetest(self, timeout=300):
        if self._geetest_event.wait(timeout):
            with self._geetest_lock:
                return dict(self._geetest_result or {})
        return None

    def wait_risk_geetest(self, timeout=300):
        if self._risk_event.wait(timeout):
            with self._risk_lock:
                return dict(self._risk_result or {})
        return None

    def get_local_ip(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        except Exception:
            ip = "127.0.0.1"
        finally:
            s.close()
        return ip

    def get_login_url(self):
        return f"http://{self.get_local_ip()}:{self.port}"

    def get_risk_url(self, tmp_token, request_id=""):
        q = urllib.parse.urlencode({
            "tmp_token": tmp_token,
            "request_id": request_id,
        })
        return f"http://{self.get_local_ip()}:{self.port}/risk?{q}"

    def open_in_browser(self):
        try:
            webbrowser.open(self.get_login_url())
        except Exception:
            pass

    def open_risk_in_browser(self, tmp_token, request_id=""):
        url = self.get_risk_url(tmp_token, request_id)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        return url


login_bridge = LoginBridge()


# ============================================================
#  密码登录（组合 API）
# ============================================================
async def do_password_login(username: str, password: str,
                            geetest: dict) -> dict:
    # 关键：公钥、登录都复用极验会话 cookies
    cookies = _geetest_cookie_dict()
    async with aiohttp.ClientSession(cookies=cookies) as s:
        key_res = await api_get_pubkey(session=s)
        if key_res.get("code") != 0:
            return {"ok": False,
                    "msg": f"获取公钥失败: {key_res.get('message')}"}

        hash_val = key_res["data"]["hash"]
        pubkey = key_res["data"]["key"]

        try:
            pw_b64 = rsa_encrypt_password(pubkey, hash_val, password)
        except Exception as e:
            return {"ok": False, "msg": f"密码加密失败: {e}"}

        res, ck = await api_password_login(
            username=username,
            pw_b64=pw_b64,
            token=geetest["token"],
            challenge=geetest["challenge"],
            validate=geetest["validate"],
            seccode=geetest["seccode"],
            session=s,
        )

        code = res.get("code")
        data = res.get("data") or {}

        # ===== 风控短信验证：status=2（新版）或 -2100（旧版）=====
        if (code == 0 and data.get("status") == 2) or \
                code in NEED_RISK_SMS_CODES:
            tmp_token, request_id, risk_url = _extract_risk_params(data)
            # ★ 关键：把登录响应里的 cookie 持久化，避免重建会话后变匿名
            set_risk_base_cookies(ck)
            log(f"触发风控短信验证: code={code} "
                f"status={data.get('status')} "
                f"tmp_token={(tmp_token or '')[:16]}...", "AUTH")
            return {
                "ok": False,
                "status": 2,
                "need_risk_sms": True,
                "msg": res.get("message") or "触发风控，需完成短信验证",
                "tmp_token": tmp_token,
                "request_id": request_id,
                "risk_url": risk_url,
                "http_cookies": ck,
            }

        if code != 0:
            return {"ok": False,
                    "msg": f"[{code}] {res.get('message', '')}"}

        if not ck:
            return {"ok": False, "msg": "登录成功但未拿到 cookie"}

        try:
            account.save_cookies(ck)
            account.reload_headers()
        except Exception as e:
            log_err(f"保存 cookie 失败: {e}")

        try:
            info = await fetch_account_info()
            if info.get("is_login"):
                account.add_or_update_account(ck, info)
                return {"ok": True, "cookies": ck, "info": info}
        except Exception as e:
            log_err(f"获取账号信息失败: {e}")

        return {"ok": True, "cookies": ck}


# ============================================================
#  直播间用户实用 API
# ============================================================
async def api_get_my_medals(page=1, page_size=10):
    """获取用户持有的粉丝勋章。"""
    if not account.has_login():
        return {"ok": False, "msg": "未登录"}
    if page_size > 10:
        page_size = 10
    if page < 1:
        page = 1

    url = f"{LIVE_UCENTER}/xlive/app-ucenter/v1/user/GetMyMedals"
    params = {"page": page, "page_size": page_size}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, params=params,
                             headers=account.HEADERS,
                             timeout=API_TIMEOUT) as resp:
                data = await resp.json()
    except Exception as e:
        return {"ok": False, "msg": f"请求失败: {e}"}

    if data.get("code") != 0:
        return {"ok": False,
                "msg": f"[{data.get('code')}] {data.get('message')}"}

    d = data.get("data") or {}
    page_info = d.get("page_info") or {}
    return {
        "ok": True,
        "items": d.get("items") or [],
        "count": d.get("count", 0),
        "total_page": page_info.get("total_page", 1),
        "cur_page": page_info.get("cur_page", page),
    }


async def api_get_all_medals(max_pages=20):
    """自动翻页获取用户所有粉丝勋章。"""
    all_items = []
    page = 1
    total_page = 1
    while page <= max_pages:
        r = await api_get_my_medals(page=page, page_size=10)
        if not r.get("ok"):
            if all_items:
                return {"ok": True, "items": all_items,
                        "count": len(all_items),
                        "partial": True, "msg": r.get("msg")}
            return {"ok": False, "msg": r.get("msg"), "items": []}
        all_items.extend(r.get("items") or [])
        total_page = r.get("total_page", 1)
        if page >= total_page:
            break
        page += 1
    return {"ok": True, "items": all_items, "count": len(all_items)}


async def api_wear_medal(medal_id):
    """佩戴指定粉丝勋章。"""
    if not account.has_login():
        return {"ok": False, "msg": "未登录"}
    if not account.CSRF:
        return {"ok": False, "msg": "缺少 CSRF，请重新登录"}

    url = f"{LIVE_UCENTER}/xlive/web-room/v1/fansMedal/wear"
    h = account.HEADERS.copy()
    h["Content-Type"] = "application/x-www-form-urlencoded"
    data = {
        "medal_id": medal_id,
        "csrf": account.CSRF,
        "csrf_token": account.CSRF,
    }
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=data, headers=h,
                              timeout=API_TIMEOUT) as resp:
                res = await resp.json()
    except Exception as e:
        return {"ok": False, "msg": f"请求失败: {e}"}

    if res.get("code") != 0:
        return {"ok": False,
                "msg": f"[{res.get('code')}] {res.get('message')}"}
    return {"ok": True, "msg": res.get("message", "佩戴成功")}


async def api_live_sign():
    """直播签到（每天一次）。"""
    if not account.has_login():
        return {"ok": False, "msg": "未登录"}

    url = f"{LIVE_UCENTER}/xlive/web-ucenter/v1/sign/DoSign"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=account.HEADERS,
                             timeout=API_TIMEOUT) as resp:
                data = await resp.json()
    except Exception as e:
        return {"ok": False, "msg": f"请求失败: {e}"}

    if data.get("code") != 0:
        return {
            "ok": False,
            "msg": f"[{data.get('code')}] {data.get('message')}",
            "data": data.get("data"),
        }
    return {
        "ok": True,
        "msg": data.get("message", "签到成功"),
        "data": data.get("data"),
    }


async def api_get_sign_info():
    """本月直播签到信息。"""
    if not account.has_login():
        return {"ok": False, "msg": "未登录"}

    url = f"{LIVE_UCENTER}/xlive/web-ucenter/v1/sign/WebGetSignInfo"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=account.HEADERS,
                             timeout=API_TIMEOUT) as resp:
                data = await resp.json()
    except Exception as e:
        return {"ok": False, "msg": f"请求失败: {e}"}

    if data.get("code") != 0:
        return {"ok": False,
                "msg": f"[{data.get('code')}] {data.get('message')}"}
    return {"ok": True, "data": data.get("data") or {}}


async def api_get_last_month_sign():
    """上月直播签到信息。"""
    if not account.has_login():
        return {"ok": False, "msg": "未登录"}

    url = f"{LIVE_UCENTER}/sign/getLastMonthSignDays"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=account.HEADERS,
                             timeout=API_TIMEOUT) as resp:
                data = await resp.json()
    except Exception as e:
        return {"ok": False, "msg": f"请求失败: {e}"}

    if data.get("code") != 0:
        return {"ok": False,
                "msg": f"[{data.get('code')}] {data.get('message')}"}
    return {"ok": True, "data": data.get("data") or {}}


async def api_auto_sign():
    """检查并签到。"""
    r = await api_get_sign_info()
    if not r.get("ok"):
        return {"ok": False, "already_signed": False,
                "msg": r.get("msg"), "info": None}

    info = r["data"]
    if info.get("status") == 1:
        return {"ok": True, "already_signed": True,
                "msg": "今日已签到", "info": info}

    sr = await api_live_sign()
    if not sr.get("ok"):
        return {"ok": False, "already_signed": False,
                "msg": sr.get("msg"), "info": info}

    info2 = (await api_get_sign_info()).get("data") or info
    return {"ok": True, "already_signed": False,
            "msg": sr.get("msg", "签到成功"), "info": info2}
