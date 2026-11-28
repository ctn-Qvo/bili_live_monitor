
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cookie 与多账号管理

功能：
1. Cookie 统一存放在 accounts/cookie.txt
2. 多账号信息存放在 accounts/accounts.json
3. 支持旧文件自动迁移
4. 切换账号时同步文件和内存状态
5. 线程安全读写
6. 原子文件写入
"""

import copy
import json
import os
import threading
import time
from pathlib import Path

from logger import log_err


# ============================================================
# 路径配置
# ============================================================

ACCOUNTS_DIR = Path("accounts")
ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)

COOKIE_FILE = ACCOUNTS_DIR / "cookie.txt"
ACCOUNTS_FILE = ACCOUNTS_DIR / "accounts.json"

_old_cookie = Path("cookie.txt")
_old_accounts = Path("accounts.json")

_lock = threading.RLock()


# ============================================================
# 文件操作
# ============================================================

def _log_error(message):
    try:
        log_err(message)
    except Exception:
        pass


def _atomic_write(path, content):
    """原子写入文本文件。"""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")

    try:
        path.parent.mkdir(parents=True, exist_ok=True)

        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp, path)
        return True

    except Exception as e:
        _log_error(f"文件写入失败 ({path.name}): {e}")

        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass

        return False


def _migrate_old_files():
    """迁移旧目录下的 Cookie 和账号文件。"""
    migrations = (
        (_old_cookie, COOKIE_FILE),
        (_old_accounts, ACCOUNTS_FILE),
    )

    for old_file, new_file in migrations:
        if not old_file.exists() or new_file.exists():
            continue

        try:
            content = old_file.read_text(encoding="utf-8")

            if _atomic_write(new_file, content):
                old_file.unlink(missing_ok=True)

        except Exception as e:
            _log_error(f"迁移文件失败 ({old_file.name}): {e}")


_migrate_old_files()

if not COOKIE_FILE.exists():
    _atomic_write(COOKIE_FILE, "")


# ============================================================
# 全局登录状态
# ============================================================

_cookie_dict = {}
cookie_str = ""

UID = 0
BUVID3 = ""
CSRF = ""
SESSDATA = ""

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120 Safari/537.36"
    ),
    "Referer": "https://live.bilibili.com/",
    "Origin": "https://live.bilibili.com",
    "Cookie": "",
    "Accept": "application/json,text/plain,*/*",
}

account_info = {
    "is_login": False,
    "mid": 0,
    "uname": "",
    "face": "",
    "level": 0,
    "coin": 0.0,
    "bcoin": 0.0,
    "vip_status": 0,
    "vip_label": "",
}


def _parse_uid(value):
    try:
        return int(str(value or "0").strip())
    except (TypeError, ValueError, OverflowError):
        return 0


def _normalize_cookie(cookie_dict):
    """标准化 Cookie 字典。"""
    if not isinstance(cookie_dict, dict):
        return {}

    result = {}

    for key, value in cookie_dict.items():
        if key is None or value is None:
            continue

        key = str(key).strip()
        value = str(value).strip()

        if not key:
            continue

        if ";" in key or "=" in key:
            continue

        if "\r" in value or "\n" in value:
            continue

        if ";" in value:
            continue

        result[key] = value

    return result


def _cookie_to_string(cookie_dict):
    return "; ".join(
        f"{key}={value}"
        for key, value in cookie_dict.items()
    )


# ============================================================
# Cookie 管理
# ============================================================

def load_cookies():
    """从 Cookie 文件读取 Cookie。"""
    with _lock:
        try:
            content = COOKIE_FILE.read_text(
                encoding="utf-8"
            ).strip()
        except FileNotFoundError:
            return {}
        except Exception as e:
            _log_error(f"读取 Cookie 失败: {e}")
            return {}

        result = {}

        for item in content.split(";"):
            item = item.strip()

            if "=" not in item:
                continue

            key, value = item.split("=", 1)
            key = key.strip()
            value = value.strip()

            if key:
                result[key] = value

        return _normalize_cookie(result)


def save_cookies(cookie_dict):
    """保存 Cookie 并立即同步内存状态。"""
    cookie_dict = _normalize_cookie(cookie_dict)

    with _lock:
        content = _cookie_to_string(cookie_dict)

        if not _atomic_write(COOKIE_FILE, content):
            return False

        _reload_headers_locked(cookie_dict)
        return True


def _reload_headers_locked(cookie_dict=None):
    """内部刷新函数，调用时必须持有 _lock。"""
    global _cookie_dict
    global cookie_str
    global UID
    global BUVID3
    global CSRF
    global SESSDATA
    global account_info

    if cookie_dict is None:
        cookie_dict = load_cookies()

    cookie_dict = _normalize_cookie(cookie_dict)

    _cookie_dict = cookie_dict
    cookie_str = _cookie_to_string(_cookie_dict)

    UID = _parse_uid(_cookie_dict.get("DedeUserID"))
    BUVID3 = _cookie_dict.get("buvid3", "")
    CSRF = _cookie_dict.get("bili_jct", "")
    SESSDATA = _cookie_dict.get("SESSDATA", "")

    HEADERS["Cookie"] = cookie_str

    account_info["is_login"] = bool(
        UID and SESSDATA and CSRF
    )
    account_info["mid"] = UID

    return True


def reload_headers():
    """重新从 Cookie 文件加载并刷新请求头。"""
    with _lock:
        return _reload_headers_locked()


def get_cookie_dict():
    """返回 Cookie 副本，避免外部修改内部状态。"""
    with _lock:
        return dict(_cookie_dict)


def has_login():
    """判断当前 Cookie 是否具备基本登录字段。"""
    with _lock:
        return bool(UID and SESSDATA and CSRF)


# ============================================================
# 多账号文件管理
# ============================================================

def _empty_accounts():
    return {
        "current": None,
        "accounts": {},
    }


def _normalize_accounts_data(data):
    """校验账号 JSON 结构。"""
    if not isinstance(data, dict):
        return _empty_accounts()

    accounts = data.get("accounts")

    if not isinstance(accounts, dict):
        accounts = {}

    normalized = {}

    for mid, acc in accounts.items():
        if not isinstance(acc, dict):
            continue

        mid = str(mid).strip()

        if not mid or mid == "0":
            continue

        cookie = _normalize_cookie(acc.get("cookie", {}))

        normalized[mid] = {
            "cookie": cookie,
            "uname": str(acc.get("uname", "") or ""),
            "face": str(acc.get("face", "") or ""),
            "mid": _parse_uid(acc.get("mid") or mid),
            "level": acc.get("level", 0),
            "coin": acc.get("coin", 0),
            "bcoin": acc.get("bcoin", 0),
            "vip_status": acc.get("vip_status", 0),
            "vip_label": str(acc.get("vip_label", "") or ""),
            "saved_at": acc.get("saved_at", 0),
        }

    current = data.get("current")

    if current is not None:
        current = str(current)

    if current not in normalized:
        current = None

    return {
        "current": current,
        "accounts": normalized,
    }


def load_accounts():
    """加载多账号数据。"""
    with _lock:
        if not ACCOUNTS_FILE.exists():
            return _empty_accounts()

        try:
            raw = ACCOUNTS_FILE.read_text(
                encoding="utf-8"
            )

            data = json.loads(raw)

            return _normalize_accounts_data(data)

        except Exception as e:
            _log_error(f"读取账号数据失败: {e}")
            return _empty_accounts()


def save_accounts(data):
    """保存多账号数据。"""
    with _lock:
        try:
            normalized = _normalize_accounts_data(data)

            content = json.dumps(
                normalized,
                ensure_ascii=False,
                indent=2,
            )

            return _atomic_write(ACCOUNTS_FILE, content)

        except Exception as e:
            _log_error(f"保存账号失败: {e}")
            return False


# ============================================================
# 账号添加与更新
# ============================================================

def add_or_update_account(cookie_dict, info):
    """添加或更新账号，并将其设置为当前账号。"""
    if not isinstance(info, dict):
        info = {}

    cookie_dict = _normalize_cookie(cookie_dict)

    mid = str(
        info.get("mid")
        or cookie_dict.get("DedeUserID")
        or "0"
    ).strip()

    if not mid or mid == "0":
        return False

    with _lock:
        data = load_accounts()

        data["accounts"][mid] = {
            "cookie": cookie_dict,
            "uname": str(info.get("uname", "") or ""),
            "face": str(info.get("face", "") or ""),
            "mid": _parse_uid(info.get("mid") or mid),
            "level": info.get("level", 0),
            "coin": info.get("coin", 0),
            "bcoin": info.get("bcoin", 0),
            "vip_status": info.get("vip_status", 0),
            "vip_label": str(info.get("vip_label", "") or ""),
            "saved_at": time.time(),
        }

        data["current"] = mid

        if not save_accounts(data):
            return False

        # 新账号立即应用到当前 Cookie。
        return apply_account_to_cookie_file(mid)


# ============================================================
# 账号切换
# ============================================================

def apply_account_to_cookie_file(mid):
    """将指定账号应用到 Cookie 文件和内存。"""
    mid = str(mid)

    with _lock:
        data = load_accounts()
        acc = data["accounts"].get(mid)

        if not acc:
            return False

        cookie = _normalize_cookie(acc.get("cookie", {}))
        content = _cookie_to_string(cookie)

        if not _atomic_write(COOKIE_FILE, content):
            return False

        _reload_headers_locked(cookie)

        return True


def set_current_account(mid):
    """切换当前账号，并立即同步 Cookie。"""
    mid = str(mid)

    with _lock:
        data = load_accounts()

        if mid not in data["accounts"]:
            return False

        old_current = data.get("current")
        data["current"] = mid

        if not save_accounts(data):
            return False

        if not apply_account_to_cookie_file(mid):
            # 应用失败时恢复原 current 标记。
            data["current"] = old_current
            save_accounts(data)
            return False

        return True


# ============================================================
# 删除账号
# ============================================================

def remove_account(mid):
    """删除账号。

    如果删除的是当前账号：
    - 自动选择剩余账号；
    - 将剩余账号 Cookie 应用到当前文件；
    - 没有剩余账号时清空 Cookie。
    """
    mid = str(mid)

    with _lock:
        data = load_accounts()

        if mid not in data["accounts"]:
            return data.get("current")

        was_current = data.get("current") == mid

        del data["accounts"][mid]

        if was_current:
            keys = list(data["accounts"].keys())
            new_current = keys[0] if keys else None
            data["current"] = new_current
        else:
            new_current = data.get("current")

        if not save_accounts(data):
            return data.get("current")

        if was_current:
            if new_current:
                if not apply_account_to_cookie_file(new_current):
                    _log_error("切换剩余账号失败")
                    return None
            else:
                if not _atomic_write(COOKIE_FILE, ""):
                    return None

                _reload_headers_locked({})

        return new_current


# ============================================================
# 账号信息
# ============================================================

def get_current_account():
    """获取当前账号信息副本。"""
    with _lock:
        data = load_accounts()
        mid = data.get("current")

        if not mid:
            return None

        acc = data["accounts"].get(mid)

        if not acc:
            return None

        return copy.deepcopy(acc)


def get_account(mid):
    """根据 UID 获取账号信息副本。"""
    with _lock:
        data = load_accounts()
        acc = data["accounts"].get(str(mid))

        if not acc:
            return None

        return copy.deepcopy(acc)


def get_account_list():
    """获取账号列表，Cookie 不向外暴露。"""
    with _lock:
        data = load_accounts()
        result = []

        for mid, acc in data["accounts"].items():
            result.append({
                "mid": mid,
                "uname": acc.get("uname", ""),
                "face": acc.get("face", ""),
                "level": acc.get("level", 0),
                "coin": acc.get("coin", 0),
                "bcoin": acc.get("bcoin", 0),
                "vip_status": acc.get("vip_status", 0),
                "vip_label": acc.get("vip_label", ""),
                "saved_at": acc.get("saved_at", 0),
                "is_current": data.get("current") == mid,
            })

        return result


# ============================================================
# 初始化
# ============================================================

reload_headers()
