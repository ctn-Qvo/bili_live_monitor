# -*- coding: utf-8 -*-
"""IP 属地"""
import asyncio

from logger import log


async def _fetch_ip_zone(timeout=5):
    import aiohttp
    url = "https://api.bilibili.com/x/web-interface/zone"
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/120.0 Safari/537.36"),
        "Referer": "https://www.bilibili.com/",
    }
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)
        ) as s:
            async with s.get(url, headers=headers) as resp:
                data = await resp.json(content_type=None)
    except Exception as e:
        log(f"获取 IP 属地失败: {e}", "AUTH", show=False)
        return None

    if not isinstance(data, dict) or data.get("code") != 0:
        return None

    d = data.get("data") or {}
    return {
        "addr": d.get("addr", ""),
        "country": d.get("country", ""),
        "province": d.get("province", ""),
        "city": d.get("city", ""),
        "isp": d.get("isp", ""),
        "latitude": d.get("latitude", 0),
        "longitude": d.get("longitude", 0),
        "zone_id": d.get("zone_id", 0),
        "country_code": d.get("country_code", 0),
    }


def _fmt_ip_zone(info):
    if not info:
        return "", ""
    try:
        parts = []
        if info.get("country"):
            parts.append(info["country"])
        if info.get("province"):
            parts.append(info["province"])
        if info.get("city") and \
                info.get("city") != info.get("province"):
            parts.append(info["city"])
        location = " · ".join(parts) if parts else "未知"

        short = f"IP属地: {location}"
        isp = info.get("isp", "")
        if isp:
            short += f" · {isp}"

        details = []
        addr = info.get("addr", "")
        if addr:
            details.append(f"IP: {addr}")
        lat = info.get("latitude")
        lng = info.get("longitude")
        if lat or lng:
            details.append(f"坐标: {lat}, {lng}")
        cc = info.get("country_code")
        if cc:
            details.append(f"国码: {cc}")
        zone_id = info.get("zone_id")
        if zone_id:
            details.append(f"zone: {zone_id}")

        return short, " · ".join(details)
    except Exception:
        return "", ""


def _load_ip_zone_sync():
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_fetch_ip_zone())
    except Exception:
        return None
    finally:
        try:
            loop.close()
        except Exception:
            pass