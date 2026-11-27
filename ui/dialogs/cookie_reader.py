# -*- coding: utf-8 -*-
"""浏览器 Cookie 读取（含 Chrome v20 绕过方案）

优先级：
  1) 远程调试端口（Remote Debugging Protocol） → 无需解密
  2) browser_cookie3
  3) 手动读 SQLite + DPAPI（v10/v11；v20 明确提示）
"""
import base64
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.request

from logger import log

from .constants import BILI_COOKIE_NAMES, _LAST_COOKIE_READ_ERROR


# ============================================================
#  一级：远程调试协议（Chrome / Edge v20+ 绕过）
# ============================================================
_DEBUG_PORT = 9222
_DEBUG_PORTS = (9222, 9223, 9224, 9225)


def _http_json(url, timeout=2):
    req = urllib.request.Request(
        url, headers={"Host": f"127.0.0.1:{_DEBUG_PORT}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _find_existing_debug_port():
    """检查是否已经有开着的调试端口"""
    for port in _DEBUG_PORTS:
        try:
            targets = _http_json(
                f"http://127.0.0.1:{port}/json/list", timeout=1)
            if isinstance(targets, list) and targets:
                return port
        except Exception:
            continue
    return None


def _launch_browser_with_debug(exe_path, user_data_dir=None):
    """启动浏览器并开启调试端口"""
    if user_data_dir is None:
        user_data_dir = os.path.join(
            tempfile.gettempdir(), "bili_cookie_profile")
    os.makedirs(user_data_dir, exist_ok=True)

    args = [
        exe_path,
        f"--remote-debugging-port={_DEBUG_PORT}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "https://www.bilibili.com",
    ]
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return True
    except Exception as e:
        log(f"启动浏览器失败: {e}", "AUTH", show=False)
        return False


def _get_debug_ws_url(port):
    """从 /json/list 找 page 目标的 webSocketDebuggerUrl"""
    try:
        targets = _http_json(
            f"http://127.0.0.1:{port}/json/list", timeout=2)
    except Exception:
        return None
    if not isinstance(targets, list):
        return None
    # 优先找 bilibili 页面，其次任意 page
    for t in targets:
        if not isinstance(t, dict):
            continue
        url = t.get("url", "")
        ws = t.get("webSocketDebuggerUrl", "")
        if not ws:
            continue
        if "bilibili.com" in url:
            return ws
    for t in targets:
        if isinstance(t, dict) and t.get("type") == "page":
            ws = t.get("webSocketDebuggerUrl", "")
            if ws:
                return ws
    return None


def _ws_get_all_cookies(ws_url, timeout=8):
    """连接 WebSocket，发送 Network.getAllCookies，取回所有 cookie"""
    try:
        import websocket
    except ImportError:
        _LAST_COOKIE_READ_ERROR["msg"] = (
            "远程调试读取需要 websocket-client："
            "pip install websocket-client")
        return []

    result = {}
    done = threading.Event()

    def _on_open(ws):
        try:
            ws.send(json.dumps({
                "id": 1,
                "method": "Network.getAllCookies",
                "params": {},
            }))
        except Exception:
            done.set()

    def _on_message(ws, msg):
        try:
            obj = json.loads(msg)
            if obj.get("id") == 1 and "result" in obj:
                cookies = obj["result"].get("cookies", [])
                for c in cookies:
                    try:
                        domain = c.get("domain", "")
                        if "bilibili.com" not in domain:
                            continue
                        name = c.get("name")
                        value = c.get("value")
                        if name in BILI_COOKIE_NAMES and value:
                            result[name] = value
                    except Exception:
                        continue
        except Exception:
            pass
        done.set()
        try:
            ws.close()
        except Exception:
            pass

    def _on_error(ws, err):
        done.set()

    ws = None
    try:
        ws = websocket.WebSocketApp(
            ws_url,
            on_open=_on_open,
            on_message=_on_message,
            on_error=_on_error,
        )
        t = threading.Thread(target=ws.run_forever, daemon=True)
        t.start()
        done.wait(timeout)
    except Exception as e:
        log(f"调试协议读取失败: {e}", "AUTH", show=False)
    finally:
        try:
            if ws:
                ws.close()
        except Exception:
            pass

    return list(result.items())


def _read_cookies_via_debug_auto_launch():
    """自动找浏览器 → 启动带调试 → 读取 → 关闭

    返回 dict，SESSDATA 为空表示失败
    """
    _LAST_COOKIE_READ_ERROR["msg"] = ""
    _LAST_COOKIE_READ_ERROR["app_bound"] = False

    port = _find_existing_debug_port()
    launched_pid = None
    user_data_dir = None

    if port is None:
        # 找浏览器可执行文件
        candidates = []
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("PROGRAMFILES", "")
        pf86 = os.environ.get("PROGRAMFILES(X86)", "")

        if local:
            candidates.append(
                os.path.join(local, "Google", "Chrome",
                             "Application", "chrome.exe"))
        if pf:
            candidates.append(
                os.path.join(pf, "Google", "Chrome",
                             "Application", "chrome.exe"))
        if pf86:
            candidates.append(
                os.path.join(pf86, "Google", "Chrome",
                             "Application", "chrome.exe"))
        if local:
            candidates.append(
                os.path.join(local, "Microsoft", "Edge",
                             "Application", "msedge.exe"))
        if pf:
            candidates.append(
                os.path.join(pf, "Microsoft", "Edge",
                             "Application", "msedge.exe"))
        if pf86:
            candidates.append(
                os.path.join(pf86, "Microsoft", "Edge",
                             "Application", "msedge.exe"))

        exe = None
        for p in candidates:
            if p and os.path.isfile(p):
                exe = p
                break

        if not exe:
            _LAST_COOKIE_READ_ERROR["msg"] = (
                "未找到 Chrome / Edge，无法启动调试模式")
            return {}

        user_data_dir = os.path.join(
            tempfile.gettempdir(), f"bili_debug_{int(time.time())}")
        log(f"启动浏览器（调试模式）: {exe}", "AUTH", show=False)
        if not _launch_browser_with_debug(exe, user_data_dir):
            _LAST_COOKIE_READ_ERROR["msg"] = (
                "启动浏览器失败，请手动打开 Chrome 后重试")
            return {}

        # 等浏览器就绪
        port = None
        for _ in range(30):
            time.sleep(0.5)
            port = _find_existing_debug_port()
            if port:
                break

        if not port:
            _LAST_COOKIE_READ_ERROR["msg"] = (
                "浏览器调试端口未就绪，请重试")
            return {}

    ws_url = _get_debug_ws_url(port)
    if not ws_url:
        _LAST_COOKIE_READ_ERROR["msg"] = (
            "未找到 bilibili 页面，请在新窗口登录 B站后重试")
        return {}

    cookie_items = _ws_get_all_cookies(ws_url)
    result = dict(cookie_items)

    if result.get("SESSDATA"):
        log(f"调试协议读取成功：{len(result)} 个字段",
            "AUTH", show=False)
        return result

    _LAST_COOKIE_READ_ERROR["msg"] = (
        "调试模式未拿到 SESSDATA。\n"
        "请在弹出的浏览器里登录 B站，然后重新点击「从浏览器读取」")
    return {}


# ============================================================
#  二级：browser_cookie3（可能对 v20 失败）
# ============================================================
def _read_via_browser_cookie3():
    result = {}
    try:
        import browser_cookie3
    except ImportError:
        return {}

    for name in ("chrome", "edge", "brave", "chromium",
                 "vivaldi", "opera", "firefox", "safari"):
        getter = getattr(browser_cookie3, name, None)
        if getter is None:
            continue
        try:
            cj = getter(domain_name="bilibili.com")
        except Exception:
            continue
        for c in cj:
            try:
                if c.name in BILI_COOKIE_NAMES and c.value:
                    result.setdefault(c.name, c.value)
            except Exception:
                continue
        if result.get("SESSDATA"):
            log(f"browser_cookie3 从 {name} 读到 cookies",
                "AUTH", show=False)
            return result
    return result


# ============================================================
#  三级：手动 SQLite + DPAPI（v10/v11）
# ============================================================
def _decrypt_chromium_value(enc, key, AES):
    if not enc:
        return ""
    prefix = enc[:3]
    if prefix in (b"v10", b"v11"):
        try:
            nonce = enc[3:15]
            ciphertext = enc[15:-16]
            tag = enc[-16:]
            cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
            return cipher.decrypt_and_verify(ciphertext, tag).decode(
                "utf-8", "ignore")
        except Exception:
            return ""
    if prefix == b"v20":
        _LAST_COOKIE_READ_ERROR["app_bound"] = True
        return None
    try:
        import win32crypt
        return win32crypt.CryptUnprotectData(
            enc, None, None, None, 0)[1].decode("utf-8", "ignore")
    except Exception:
        return ""


def _read_via_sqlite_manual():
    import shutil
    import sqlite3

    result = {}
    local = os.environ.get("LOCALAPPDATA", "")
    appdata = os.environ.get("APPDATA", "")

    roots = []
    if local:
        roots = [
            os.path.join(local, "Google", "Chrome", "User Data"),
            os.path.join(local, "Microsoft", "Edge", "User Data"),
            os.path.join(local, "BraveSoftware",
                         "Brave-Browser", "User Data"),
            os.path.join(local, "Chromium", "User Data"),
            os.path.join(local, "Vivaldi", "User Data"),
        ]

    try:
        import win32crypt
        has_dpapi = True
    except Exception:
        has_dpapi = False
    try:
        from Crypto.Cipher import AES
        has_aes = True
    except Exception:
        try:
            from Cryptodome.Cipher import AES
            has_aes = True
        except Exception:
            has_aes = False

    if not has_dpapi or not has_aes:
        _LAST_COOKIE_READ_ERROR["msg"] = (
            "缺少 pywin32 / pycryptodome，无法手动解密")
        return {}

    for root in roots:
        if not os.path.isdir(root):
            continue

        key = None
        try:
            ls_path = os.path.join(root, "Local State")
            if os.path.isfile(ls_path):
                with open(ls_path, "r", encoding="utf-8") as f:
                    ls = json.load(f)
                enc_key_b64 = (ls.get("os_crypt") or {}).get(
                    "encrypted_key", "")
                if enc_key_b64:
                    enc_key = base64.b64decode(enc_key_b64)
                    if enc_key[:5] == b"DPAPI":
                        enc_key = enc_key[5:]
                    key = win32crypt.CryptUnprotectData(
                        enc_key, None, None, None, 0)[1]
        except Exception:
            key = None

        subdirs = ["Default"]
        try:
            for name in os.listdir(root):
                if name.startswith("Profile ") and \
                        name not in subdirs:
                    subdirs.append(name)
        except Exception:
            pass

        for sub in subdirs:
            candidates = [
                os.path.join(root, sub, "Network", "Cookies"),
                os.path.join(root, sub, "Cookies"),
            ]
            cookie_path = None
            for p in candidates:
                if os.path.isfile(p):
                    cookie_path = p
                    break
            if not cookie_path:
                continue

            tmp = None
            rows = []
            try:
                fd, tmp = tempfile.mkstemp(suffix=".sqlite")
                os.close(fd)
                shutil.copy2(cookie_path, tmp)
                conn = sqlite3.connect(tmp)
                cur = conn.cursor()
                cur.execute(
                    "SELECT name, value, encrypted_value "
                    "FROM cookies "
                    "WHERE host_key LIKE '%bilibili.com'")
                rows = cur.fetchall()
                conn.close()
            except Exception:
                rows = []
            finally:
                if tmp and os.path.isfile(tmp):
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass

            for name, value, enc_value in rows:
                if name not in BILI_COOKIE_NAMES:
                    continue
                if name in result:
                    continue
                if value:
                    result[name] = value
                elif enc_value and key and has_aes:
                    v = _decrypt_chromium_value(
                        enc_value, key, AES)
                    if v:
                        result[name] = v

            if result.get("SESSDATA"):
                return result

    if _LAST_COOKIE_READ_ERROR["app_bound"]:
        _LAST_COOKIE_READ_ERROR["msg"] = (
            "检测到 v20 App-Bound 加密，手动解密不可行。\n"
            "请用「远程调试」方式，或切换到「Cookie 登录」"
            "标签手动粘贴。")
    return result


# ============================================================
#  对外：统一入口
# ============================================================
def _read_browser_cookies_for_bilibili():
    """主入口：三级回退

    返回 dict（SESSDATA 为有效值表示成功）
    """
    _LAST_COOKIE_READ_ERROR["msg"] = ""
    _LAST_COOKIE_READ_ERROR["app_bound"] = False

    # 1) 远程调试（最可靠）
    try:
        r = _read_cookies_via_debug_auto_launch()
        if r.get("SESSDATA"):
            return r
    except Exception as e:
        log(f"调试协议读取异常: {e}", "AUTH", show=False)

    # 2) browser_cookie3
    try:
        r = _read_via_browser_cookie3()
        if r.get("SESSDATA"):
            return r
    except Exception as e:
        log(f"browser_cookie3 异常: {e}", "AUTH", show=False)

    # 3) 手动 SQLite
    try:
        r = _read_via_sqlite_manual()
        if r.get("SESSDATA"):
            return r
    except Exception as e:
        log(f"手动读取异常: {e}", "AUTH", show=False)

    # 全失败
    if not _LAST_COOKIE_READ_ERROR["msg"]:
        _LAST_COOKIE_READ_ERROR["msg"] = (
            "所有读取方式均失败。\n"
            "请切换到「Cookie 登录」标签手动粘贴，"
            "或安装 websocket-client 后重试：\n"
            "pip install websocket-client")
    return {}