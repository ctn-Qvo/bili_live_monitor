# -*- coding: utf-8 -*-
"""国家区号"""
import asyncio

import auth
from logger import log

from .constants import _COUNTRY_LIST_CACHE, _fmt_cid


def _load_country_list_sync():
    if _COUNTRY_LIST_CACHE["loaded"]:
        return _COUNTRY_LIST_CACHE

    loop = asyncio.new_event_loop()
    try:
        data = loop.run_until_complete(auth.api_country_list())
    except Exception as e:
        log(f"加载国家列表异常: {e}", "AUTH", show=False)
        data = None
    finally:
        try:
            loop.close()
        except Exception:
            pass

    if not data:
        data = {
            "common": [
                ("86", "中国大陆"), ("852", "中国香港特别行政区"),
                ("853", "中国澳门特别行政区"), ("886", "中国台湾"),
                ("1", "美国"), ("81", "日本"), ("82", "韩国"),
                ("65", "新加坡"), ("60", "马来西亚"),
                ("44", "英国"), ("61", "澳大利亚"),
                ("33", "法国"), ("49", "德国"), ("7", "俄罗斯"),
            ],
            "others": [],
        }

    _COUNTRY_LIST_CACHE["common"] = data.get("common", [])
    _COUNTRY_LIST_CACHE["others"] = data.get("others", [])
    _COUNTRY_LIST_CACHE["loaded"] = True
    return _COUNTRY_LIST_CACHE


def _build_cid_values(default_code="86"):
    cache = _load_country_list_sync()
    common = cache["common"]
    others = cache["others"]

    seen = set()
    all_items = []
    for code, name in common + others:
        key = (code, name)
        if key in seen:
            continue
        seen.add(key)
        all_items.append((code, name))

    common_set = set(common)
    common_items = [(c, n) for c, n in common]
    other_items = [(c, n) for c, n in all_items
                   if (c, n) not in common_set]
    other_items.sort(key=lambda x: x[1])

    values = [_fmt_cid(c, n) for c, n in common_items + other_items]

    default_text = _fmt_cid("86", "中国大陆")
    for c, n in common_items + other_items:
        if c == default_code:
            default_text = _fmt_cid(c, n)
            break

    code_map = {_fmt_cid(c, n): c
                for c, n in common_items + other_items}
    return values, default_text, code_map