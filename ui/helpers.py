# -*- coding: utf-8 -*-
"""UI 工具函数 - 无状态、可复用"""
import hashlib
import json
import threading
import time
import urllib.parse
import urllib.request

import account
from logger import log_err

from .constants import _UA, _MIXIN_KEY_ENC_TAB


# ============================================================
#  WBI 签名
# ============================================================
_WBI_CACHE = {"img_key": "", "sub_key": "", "ts": 0.0}
_WBI_LOCK = threading.Lock()


def _http_get_json(url, timeout=8, with_cookie=False,
                   referer=None, params=None):
    if params:
        sep = "&" if "?" in url else "?"
        url = url + sep + urllib.parse.urlencode(params)
    headers = {
        "User-Agent": _UA,
        "Referer": referer or "https://live.bilibili.com/",
        "Origin": "https://live.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }
    if with_cookie:
        try:
            ck = account.get_cookie_dict()
            if ck:
                cs = "; ".join(
                    f"{k}={v}" for k, v in ck.items()
                    if v is not None and str(v) != "")
                if cs:
                    headers["Cookie"] = cs
        except Exception:
            pass
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _get_wbi_keys(force=False):
    with _WBI_LOCK:
        now = time.time()
        if not force and _WBI_CACHE["img_key"] and \
                now - _WBI_CACHE["ts"] < 43200:
            return _WBI_CACHE["img_key"], _WBI_CACHE["sub_key"]
    try:
        d = _http_get_json(
            "https://api.bilibili.com/x/web-interface/nav",
            with_cookie=True)
        wbi = ((d.get("data") or {}).get("wbi_img") or {})
        img_url = wbi.get("img_url", "")
        sub_url = wbi.get("sub_url", "")
        if img_url and sub_url:
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
            with _WBI_LOCK:
                _WBI_CACHE["img_key"] = img_key
                _WBI_CACHE["sub_key"] = sub_key
                _WBI_CACHE["ts"] = time.time()
            return img_key, sub_key
    except Exception:
        pass
    return "", ""


def _get_mixin_key(img_key, sub_key):
    raw = img_key + sub_key
    return "".join(
        raw[i] for i in _MIXIN_KEY_ENC_TAB if i < len(raw))[:32]


def _wbi_sign(params):
    img_key, sub_key = _get_wbi_keys()
    if not img_key or not sub_key:
        return dict(params)
    mixin_key = _get_mixin_key(img_key, sub_key)
    params = dict(params)
    params["wts"] = int(time.time())
    sorted_items = sorted(params.items())
    query = urllib.parse.urlencode(sorted_items)
    w_rid = hashlib.md5(
        (query + mixin_key).encode()).hexdigest()
    params["w_rid"] = w_rid
    return params


# ============================================================
#  颜色工具
# ============================================================
def _norm_color(c, fallback=""):
    if not c:
        return fallback
    if isinstance(c, int):
        return "#{:06X}".format(c & 0xFFFFFF)
    s = str(c).strip()
    if s.startswith("#"):
        s = s[1:]
    if s.startswith("0x") or s.startswith("0X"):
        s = s[2:]
    if len(s) >= 6:
        return "#" + s[:6].upper()
    return fallback


def _pick_text_color(bg_hex, fallback="#FFFFFF"):
    try:
        r = int(bg_hex[1:3], 16)
        g = int(bg_hex[3:5], 16)
        b = int(bg_hex[5:7], 16)
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        return "#000000" if luma > 160 else "#FFFFFF"
    except Exception:
        return fallback


# ============================================================
#  状态工具
# ============================================================
def _empty_pk_state():
    return {
        "active": False,
        "pk_id": 0,
        "my_name": "我", "my_uid": 0, "my_room_id": 0,
        "my_face": "", "my_color": "", "my_votes": 0,
        "oppo_name": "对手", "oppo_uid": 0, "oppo_room_id": 0,
        "oppo_face": "", "oppo_color": "", "oppo_votes": 0,
        "members": [], "session_id": "",
    }


def _is_interact_msg(msg):
    return not (msg.startswith("[弹幕]")
                or msg.startswith("[历史弹幕]"))


# ============================================================
#  Tk 工具
# ============================================================
def widget_alive(widget):
    """判断 Tk 控件是否仍存活"""
    try:
        return widget is not None and bool(widget.winfo_exists())
    except Exception:
        return False


def safe_after(widget, ms, func, *args):
    """安全调度：widget 已销毁则忽略，异常也忽略"""
    if not widget_alive(widget):
        return None
    try:
        return widget.after(ms, func, *args)
    except Exception:
        return None


def safe_config(widget, **kwargs):
    """安全设置控件属性"""
    if not widget_alive(widget):
        return False
    try:
        widget.config(**kwargs)
        return True
    except Exception:
        return False


def safe_text_set(text_widget, state_normal=False):
    """安全切换 Text 控件的可写状态"""
    if not widget_alive(text_widget):
        return False
    try:
        text_widget.configure(
            state=state_normal and "normal" or "disabled")
        return True
    except Exception:
        return False


def bind_mousewheel(canvas, *widgets):
    """绑定鼠标滚轮到 Canvas"""
    def _scroll(event):
        if not widget_alive(canvas):
            return "break"
        try:
            delta = event.delta
            if delta == 0:
                return "break"
            canvas.yview_scroll(int(-delta / 120), "units")
        except Exception:
            pass
        return "break"

    for w in [canvas] + list(widgets):
        if w is None:
            continue
        try:
            w.bind("<MouseWheel>", _scroll, add="+")
            w.bind("<Button-4>",
                   lambda e: canvas.yview_scroll(-1, "units"),
                   add="+")
            w.bind("<Button-5>",
                   lambda e: canvas.yview_scroll(1, "units"),
                   add="+")
        except Exception:
            pass


def bind_mousewheel_recursive(canvas, parent):
    """递归绑定鼠标滚轮（防重复）"""
    try:
        if getattr(parent, "_mwheel_bound", False):
            return
        parent._mwheel_bound = True
    except Exception:
        pass
    try:
        bind_mousewheel(canvas, parent)
    except Exception:
        pass
    try:
        for child in parent.winfo_children():
            bind_mousewheel_recursive(canvas, child)
    except Exception:
        pass