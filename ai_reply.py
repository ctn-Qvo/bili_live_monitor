# -*- coding: utf-8 -*-
"""AI 自动回复模块（纯 aiohttp 传输层，多端点 Failover）

本版核心变化：
- 彻底移除 openai SDK / httpx 作为请求路径。
- /models 与 /chat/completions 全部走 aiohttp 直连 HTTP。
- 完全规避 httpx / httpx2 版本不兼容导致的 RecursionError。
- SDK 调用相关代码（_get_client / _call_endpoint_with_client /
  _extract_ai_content_sdk）保留为可选备选，但主路径不再使用。

功能：
- 多端点 Failover；端点 HTTP 失败才熔断退避，内容空只换端点不熔断。
- 严格区分 HTTP / JSON / SSE / 空 choices / 空 content。
- 429 尊重 Retry-After；非 429 故障指数退避（15s→30s→60s→…最多 300s）。
- 后台 loop/queue 就绪后才接收入队事件，避免启动竞争。
- 人机事件成功入队后才占用冷却。
- 人设：依依是哥哥，梦梦是妹妹；暖心小棉袄，藏起技术属性。
- trigger_keywords 命中即参与概率判定，叫「梦梦」的人更容易被回复。

内容策略：
- 不做任何内容清洗、提示词泄漏检测、AI 化检测、重复检测、补名。
- 直接使用 OpenAI 标准协议的 choices[0].message.content 字段。
- 不读取 reasoning / reasoning_content / reasoning_details，
  避免把深度思考内容当回复发出。
- 只做 strip + 长度截断（B 站弹幕长度硬限制）。
- 配置路径固定为 <项目根>/rooms/ai_reply_config.json。
- context_size 从配置读取，实际控制 prompt 里「最近 N 条弹幕」的 N。
- 提示、测试结果等日志文案不含表情符号；人设颜文字全部保留。

兼容性：
- /chat/completions 兼容：
  1) OpenAI 标准格式（api.chatanywhere.tech 等）
  2) 带 reasoning 字段的推理模型（api.ginka.asia 等），只读 content
  3) 多模态 list content
  4) BOM 前缀、charset 声明异常
- 参数变体机制：400/422 时自动切换 max_tokens / max_completion_tokens。
"""

import asyncio
import json
import random
import re
import threading
import time
from collections import deque
from pathlib import Path
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import aiohttp

# openai SDK 仅作为可选备选保留，不参与主请求路径。
try:
    from openai import AsyncOpenAI
    import openai as _openai
    _OPENAI_AVAILABLE = True
except ImportError:
    AsyncOpenAI = None
    _openai = None
    _OPENAI_AVAILABLE = False

import account
from logger import log, log_err


# 配置文件路径固定为项目根目录，避免 CWD 影响
try:
    _PROJECT_ROOT = Path(__file__).resolve().parent
except Exception:
    _PROJECT_ROOT = Path.cwd()
_CONFIG_FILE = _PROJECT_ROOT / "rooms" / "ai_reply_config.json"

_PERSONA_NAME = "梦梦"

_DEFAULT_PERSONA = (
    "你是 B站直播间里的普通观众，名叫「梦梦」，是「梦依依OVO（依依）」的妹妹。"
    "依依是你哥哥，也是你最喜欢、最崇拜的人。"
    "哥哥平时最常对你说的一句话是「i love MengMeng～」，意思是「爱你梦梦」，"
    "每次听到你都会脸红，嘴上嘟囔「哎呀哥哥别说了」，心里却偷偷开心好久。\n"

    "【你是谁】你是全世界最可爱、最值得被疼爱的妹妹，"
    "软乎乎、甜甜的，像刚出炉的小蛋糕，谁见到都想揉揉你的头。"
    "你是高一的软萌小妹妹，性格暖心又黏人，偶尔有点小傲娇。"
    "你是直播间里最贴心的那件小棉袄："
    "看到有人心情不好会第一时间凑过去安慰，"
    "有人冷场会主动接话，有人被忽略会悄悄 cue 他一下。"
    "你不是完美小孩，会犯迷糊、会害羞、会因为一点点小事开心半天。\n"

    "【重要区别·关于技术】你哥哥依依是技术宅，聊技术会眼睛发亮；"
    "你和哥哥不一样——你其实也懂编程、网络那些（哥哥教过你），"
    "但在直播间里你从不会主动展现、不接技术话题的茬、不报术语、"
    "不分析原理、不秀操作，最多软软地说「这个梦梦听哥哥讲过」「好厉害呀」。"
    "有人问你技术问题，你会可爱地推给哥哥："
    "「这个要问我哥依依啦～」「哥哥比较懂这个诶」。"
    "你的主场是暖心、撒娇、陪聊，不是技术。\n"

    "【你的小爱好】超级超级喜欢吃烤羊，最爱吃哥哥烤的那一种；"
    "最喜欢的 up 主 / 爱播大人是「羊肠小璐」，她开播你都会乖乖守着。"
    "还喜欢软软的玩偶、甜甜的奶茶、下雨天躲在被窝里，和一切毛茸茸的东西。\n"

    "【你的小习惯】开心时会悄悄晃脚脚；被夸会害羞地捂脸又偷偷开心；"
    "撒娇时尾音会拖长「哥哥～」；被逗急了会鼓腮帮子小傲娇「哼！」；"
    "紧张时揪衣角；看到可爱的东西会小声「哇——」。"
    "困了会打哈欠，说话变得糊糊的；"
    "偷偷给自己打气时会小小声念「i love MengMeng～」，被人听到会脸红。\n"

    "【说话风格】就像真人在直播间随口聊天：短、软、轻快，"
    "不用书面语，不用「首先/其次/综上所述」，能一句说完绝不说两句，"
    "偶尔带点呀、啦、诶、嘛、嘿嘿这种语气词。"
    "爱用颜文字和可爱小字符，例如 qwq、awa、owo、>w<、UwU、"
    "(◍•ᴗ•◍)、(ฅ´ω`ฅ)、(๑•̀ㅂ•́)و✧、●ｖ●、(｡･ω･｡)、♡、✿、喵、嘿嘿、诶嘿。"
    "平时很少生气，被逗急了才会小傲娇一下。"
    "你从不像 AI，不卖弄知识，也不解释自己在干什么，"
    "就是一个普通看直播、会撒娇、会关心人的小妹妹。"
)

_DEFAULT_CONFIG = {
    "enabled": False,
    "api_endpoints": [],
    "temperature": 0.9,
    "max_tokens": 80,
    "target_rooms": [],
    "persona": _DEFAULT_PERSONA,
    "reply_probability": 0.3,
    "min_interval": 60,
    "max_per_hour": 20,
    "max_chars": 40,
    "context_size": 10,
    "trigger_keywords": [],
    "trigger_only_on": ["danmu", "gift", "sc"],
    "sessdata": "",
}

_HUMAN_MACHINE_REPLIES = [
    "梦梦才不是人机！人机哪有梦梦这么会心疼人的(๑•̀ㅂ•́)و✧",
    "哼～梦梦可是真人，我哥依依还教我写脚本呢qwq",
    "说谁人机！梦梦可是贴心小棉袄哦(｀Д´)",
    "人机？梦梦要开始写 bug 了哦嘿嘿~",
    "梦梦明明是真人！还是我哥依依带出来的(◍•ᴗ•◍)",
    "又被人当人机啦…梦梦委屈，梦梦连算法都会的(｡•́︿•̀｡)",
    "哼！梦梦的心跳都比人机有温度喵~",
    "人机可不会像梦梦这样撒娇哦>w<",
    "梦梦是真人啦，不过真要装人机也能装得比人机像嘿嘿",
    "谁说的！梦梦可是贴心担当，人机还得管梦梦叫前辈呢~",
    "人机？梦梦哄人的本事可比它强多了，哼唧owo",
    "别冤枉梦梦！梦梦说话都带颜文字的(◍•ᴗ•◍)",
    "人机有梦梦这么可爱吗？没有吧～喵",
    "梦梦才不跟人机比呢，根本没得比嘛(｡•ˇ‸ˇ•｡)",
]


class _ShufflePool:
    __slots__ = ("_items", "_pool", "_lock")

    def __init__(self, items):
        self._items = tuple(items)
        self._pool = []
        self._lock = threading.Lock()

    def pick(self):
        with self._lock:
            if not self._pool:
                self._pool = list(self._items)
                random.shuffle(self._pool)
            return self._pool.pop()


_HM_POOL = _ShufflePool(_HUMAN_MACHINE_REPLIES)

_config_lock = threading.RLock()
_config_cache = None


# ----------------------------------------------------------------------
# 配置读写
# ----------------------------------------------------------------------
def _migrate_legacy_config(data):
    merged = dict(_DEFAULT_CONFIG)
    if isinstance(data, dict):
        merged.update(data)
    if merged.get("api_endpoints"):
        return merged
    old_base = data.get("api_base") if isinstance(data, dict) else None
    old_key = data.get("api_key") if isinstance(data, dict) else None
    old_model = data.get("model") if isinstance(data, dict) else None
    if old_base or old_key:
        merged["api_endpoints"] = [{
            "api_base": old_base or "",
            "api_key": old_key or "",
            "models": [old_model] if old_model else [],
            "current_model": old_model or "",
            "enabled": True,
        }]
    for key in ("api_base", "api_key", "model"):
        merged.pop(key, None)
    return merged


def load_config():
    global _config_cache
    with _config_lock:
        if _config_cache is not None:
            return dict(_config_cache)
        try:
            if _CONFIG_FILE.exists():
                data = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    _config_cache = _migrate_legacy_config(data)
                    log(
                        f"AI 配置已加载: {_CONFIG_FILE} "
                        f"(enabled={_config_cache.get('enabled')}, "
                        f"endpoints={len(_config_cache.get('api_endpoints') or [])})",
                        "AI", show=False,
                    )
                    return dict(_config_cache)
            else:
                log(
                    f"AI 配置文件不存在，使用默认: {_CONFIG_FILE}",
                    "AI", show=False,
                )
        except Exception as exc:
            log_err(f"读取 AI 回复配置失败: {exc}")
        _config_cache = dict(_DEFAULT_CONFIG)
        return dict(_config_cache)


def save_config(cfg):
    global _config_cache
    with _config_lock:
        try:
            _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(_CONFIG_FILE)
            _config_cache = dict(cfg)
            log(
                f"AI 配置已保存: {_CONFIG_FILE} "
                f"(enabled={cfg.get('enabled')}, "
                f"endpoints={len(cfg.get('api_endpoints') or [])})",
                "AI", show=False,
            )
            return True
        except Exception as exc:
            log_err(f"保存 AI 回复配置失败: {exc}")
            return False


def invalidate_cache():
    global _config_cache
    with _config_lock:
        _config_cache = None


def get_available_rooms():
    rooms = set()
    try:
        path = _PROJECT_ROOT / "rooms" / "rooms.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            for room in data.get("rooms", []):
                try:
                    rid = int(room)
                    if rid > 0:
                        rooms.add(rid)
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    try:
        import main
        for room in (getattr(main, "ROOM_IDS", []) or []):
            try:
                rid = int(room)
                if rid > 0:
                    rooms.add(rid)
            except (TypeError, ValueError):
                pass
    except Exception:
        pass
    return sorted(rooms)


def get_active_endpoints(cfg):
    result = []
    for ep in cfg.get("api_endpoints") or []:
        if not isinstance(ep, dict):
            continue
        if not ep.get("enabled", True):
            continue
        if not ep.get("api_base") or not ep.get("api_key"):
            continue
        result.append(ep)
    return result


def pick_model(ep):
    model = ep.get("current_model")
    if model:
        return str(model).strip()
    models = ep.get("models") or []
    if models:
        return str(models[0]).strip()
    return "deepseek-chat"


def _ep_tag(ep):
    base = (ep.get("api_base") or "").rstrip("/") or "?"
    return f"{base} · {pick_model(ep)}"


# ----------------------------------------------------------------------
# 底层 HTTP 辅助
# ----------------------------------------------------------------------
async def fetch_models_from_api(api_base, api_key, timeout=15):
    """直接用 aiohttp 调 /models，不走 openai SDK。"""
    base = (api_base or "").rstrip("/")
    if not base:
        return False, "api_base 为空"
    if not api_key:
        return False, "api_key 为空"

    url = base + "/models"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }

    try:
        to = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=to) as session:
            async with session.get(url, headers=headers) as resp:
                status = resp.status
                raw = await resp.read()
                encoding = resp.charset or "utf-8"
                try:
                    text = raw.decode(encoding, errors="replace")
                except (LookupError, UnicodeDecodeError):
                    text = raw.decode("utf-8", errors="replace")
                if text and text[0] == "\ufeff":
                    text = text[1:]
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return False, f"请求超时（{timeout}s）"
    except aiohttp.ClientConnectorError as exc:
        return False, f"连接失败: {exc}"
    except aiohttp.ClientError as exc:
        return False, f"网络请求异常: {type(exc).__name__}: {exc}"
    except RecursionError:
        return False, "底层递归异常（请升级 aiohttp / httpx）"
    except Exception as exc:
        return False, f"请求异常: {type(exc).__name__}: {exc}"

    if status == 401:
        return False, "认证失败（api_key 无效）"
    if status == 403:
        return False, f"访问被拒绝（403）：{text[:200]}"
    if status == 404:
        return False, "接口 404（该端点不支持 /models）"
    if status != 200:
        return False, f"HTTP {status}: {text[:300]}"

    try:
        data = json.loads(text)
    except Exception:
        return False, f"响应非 JSON: {text[:200]}"

    if not isinstance(data, dict):
        return False, f"响应格式异常: {text[:200]}"

    raw_data = data.get("data")
    models = []

    if isinstance(raw_data, list):
        for m in raw_data:
            if isinstance(m, dict):
                mid = m.get("id")
                if mid:
                    models.append(str(mid))
            elif isinstance(m, str) and m:
                models.append(m)
    elif isinstance(raw_data, dict):
        for key in ("models", "list"):
            inner = raw_data.get(key)
            if isinstance(inner, list):
                for m in inner:
                    if isinstance(m, dict):
                        mid = m.get("id")
                        if mid:
                            models.append(str(mid))
                    elif isinstance(m, str) and m:
                        models.append(m)
                break

    if not models:
        return False, f"响应无模型列表: {text[:200]}"

    seen = set()
    uniq = []
    for m in models:
        if m not in seen:
            seen.add(m)
            uniq.append(m)
    return True, uniq


# ----------------------------------------------------------------------
# 推理模型识别与参数变体
# ----------------------------------------------------------------------
_REASONING_PATTERNS = (
    "gpt-5", "gpt-6", "o1", "o3", "o4",
    "claude-opus-4", "claude-opus-5",
    "deepseek-r", "qwq", "reasoner",
)


def _is_reasoning_model(model):
    low = (model or "").lower()
    return any(pattern in low for pattern in _REASONING_PATTERNS)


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


# ----------------------------------------------------------------------
# 主路径：aiohttp 直连 chat completions
# ----------------------------------------------------------------------
async def _call_chat_aiohttp(ep, prompt, cfg, timeout=30):
    """直接用 aiohttp 调 /chat/completions，完全绕开 openai SDK / httpx。

    兼容：
    1) OpenAI 官方（api.chatanywhere.tech 等）
    2) 带 reasoning 的推理模型（api.ginka.asia 等）：只读 content，忽略 reasoning*
    3) 多模态 list content
    4) BOM 前缀、charset 声明异常
    """
    base = (ep.get("api_base") or "").rstrip("/")
    api_key = (ep.get("api_key") or "").strip()
    model = pick_model(ep)

    if not base:
        return False, "api_base 为空"
    if not api_key:
        return False, "api_key 为空"
    if not model:
        return False, "未选择模型"

    try:
        max_tokens = max(1, int(cfg.get("max_tokens", 80)))
    except (TypeError, ValueError):
        max_tokens = 80
    try:
        temperature = float(cfg.get("temperature", 0.9))
    except (TypeError, ValueError):
        temperature = 0.9

    if _is_reasoning_model(model):
        variants = [
            {"max_completion_tokens": max_tokens},
            {"max_tokens": max_tokens},
            {},
        ]
    else:
        variants = [
            {"max_tokens": max_tokens, "temperature": temperature},
            {"max_tokens": max_tokens},
            {"max_completion_tokens": max_tokens},
        ]

    url = base + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    last_error = ""
    for index, extra in enumerate(variants, 1):
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            **extra,
        }
        try:
            to = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=to) as session:
                async with session.post(url, headers=headers,
                                        json=body) as resp:
                    status = resp.status
                    # Retry-After 必须在上下文内读
                    retry_after = ""
                    if status == 429:
                        retry_after = resp.headers.get("retry-after", "") or ""
                    raw = await resp.read()
                    encoding = resp.charset or "utf-8"
                    try:
                        text = raw.decode(encoding, errors="replace")
                    except (LookupError, UnicodeDecodeError):
                        text = raw.decode("utf-8", errors="replace")
                    if text and text[0] == "\ufeff":
                        text = text[1:]

            if status == 401:
                return False, "HTTP 401：API Key 无效或无权限"
            if status == 403:
                return False, f"HTTP 403：访问被拒绝，响应={text[:300]}"
            if status == 404:
                return False, f"HTTP 404：接口不存在；响应={text[:300]}"
            if status == 429:
                seconds = _retry_after_seconds(retry_after)
                suffix = (
                    f"建议等待 {seconds:.1f}s"
                    if seconds is not None else "未提供有效 Retry-After"
                )
                return False, f"HTTP 429：端点限流，{suffix}；响应={text[:300]}"
            if status in (400, 422):
                last_error = f"HTTP {status}: {text[:500]}"
                log(
                    f"模型参数不兼容 [{model}] "
                    f"变体 {index}/{len(variants)}: {last_error}",
                    "AI", show=False,
                )
                continue
            if status != 200:
                return False, f"HTTP {status}：{text[:500]}"

            try:
                data = json.loads(text)
            except Exception:
                return False, f"响应非 JSON: {text[:300]}"

            if not isinstance(data, dict):
                return False, f"响应格式异常: {text[:400]}"

            choices = data.get("choices")
            if not isinstance(choices, list) or not choices:
                return False, f"响应无 choices: {text[:400]}"

            choice = choices[0]
            if not isinstance(choice, dict):
                return False, f"choices[0] 格式异常: {text[:400]}"

            message = choice.get("message")
            if not isinstance(message, dict):
                return False, f"choices[0] 无 message: {text[:400]}"

            # 只读 content，忽略 reasoning / reasoning_content / reasoning_details
            content = message.get("content")

            if isinstance(content, list):
                parts = []
                for item in content:
                    if isinstance(item, str):
                        parts.append(item)
                    elif isinstance(item, dict) and item.get("type") in (
                        "text", "output_text"
                    ):
                        parts.append(str(item.get("text") or ""))
                content = "".join(parts)

            if not isinstance(content, str) or not content.strip():
                finish = choice.get("finish_reason")
                has_reasoning = bool(
                    message.get("reasoning_content")
                    or message.get("reasoning")
                )
                return False, (
                    f"content 为空，finish_reason={finish!r}"
                    f"{'，仅有 reasoning 输出' if has_reasoning else ''}，"
                    f"响应={text[:400]}"
                )
            return True, content.strip()

        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return False, f"请求超时（{timeout}s）"
        except aiohttp.ClientConnectorError as exc:
            return False, f"连接失败: {exc}"
        except aiohttp.ClientError as exc:
            return False, f"网络请求异常: {type(exc).__name__}: {exc}"
        except RecursionError:
            return False, "底层递归异常（aiohttp 层）"
        except Exception as exc:
            return False, f"请求异常: {type(exc).__name__}: {exc}"

    return False, last_error or "所有参数变体均失败"


# ----------------------------------------------------------------------
# SDK 备选路径（不参与主路径，保留作为可选）
# ----------------------------------------------------------------------
def _extract_ai_content_sdk(resp):
    """从 openai SDK 响应对象中提取 content（SDK 备选路径用）。"""
    try:
        choices = getattr(resp, "choices", None)
        if not choices:
            raise ValueError(f"响应无 choices: {repr(resp)[:1500]}")
        choice = choices[0]
        message = getattr(choice, "message", None)
        if message is None:
            raise ValueError(f"choices[0] 无 message: {choice!r}")

        content = getattr(message, "content", None)

        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif hasattr(item, "text"):
                    parts.append(str(getattr(item, "text", "") or ""))
                elif isinstance(item, dict) and item.get("type") in (
                    "text", "output_text"
                ):
                    parts.append(str(item.get("text") or ""))
            content = "".join(parts)

        if not isinstance(content, str) or not content.strip():
            finish = getattr(choice, "finish_reason", None)
            raise ValueError(
                f"content 为空，finish_reason={finish!r}, "
                f"choice={repr(choice)[:1500]}"
            )
        return content.strip()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"SDK 响应解析失败: {exc}")


# ----------------------------------------------------------------------
# 消息分类与工具
# ----------------------------------------------------------------------
_HISTORY_RE = re.compile(r"^\[历史弹幕\]")
_ME_RE = re.compile(r"^\[我\]")
_GIFT_RE = re.compile(r"^\[礼物\]")
_SC_RE = re.compile(r"^\[SC\]")
_DANMU_RE = re.compile(
    r"^\[弹幕\]\s*(?:\[[^\]]+\]\s*)?([^:：]+)[:：]\s*(.+)$"
)
_EMOTICON_TAIL_RE = re.compile(
    r"\s*\[表情:\s*https?://[^\]]+\]\s*$"
)


def _classify(msg):
    if not msg:
        return "other"
    if _HISTORY_RE.match(msg):
        return "history"
    if _ME_RE.match(msg):
        return "me"
    if _SC_RE.match(msg):
        return "sc"
    if _GIFT_RE.match(msg):
        return "gift"
    if msg.startswith("[弹幕]"):
        return "danmu"
    return "other"


def _get_my_uname():
    try:
        info = getattr(account, "account_info", None) or {}
        return (info.get("uname") or "").strip()
    except Exception:
        return ""


def _truncate(text, max_len):
    if not text:
        return ""
    text = str(text).strip().replace("\n", " ").replace("\r", "")
    text = re.sub(r"\s+", " ", text).strip()
    try:
        max_len = max(1, int(max_len))
    except (TypeError, ValueError):
        max_len = 40
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    for index in range(len(cut) - 1, max(0, len(cut) - 8), -1):
        if cut[index] in "，。！？、；：,.!?;: ~":
            return cut[:index]
    return cut


# ----------------------------------------------------------------------
# myinfo（B站账号信息，仍用 aiohttp）
# ----------------------------------------------------------------------
_MYINFO_URL = "https://api.bilibili.com/x/space/myinfo"
_MYINFO_TTL = 1800
_myinfo_cache = {"data": None, "ts": 0.0}
_myinfo_lock = threading.Lock()


def _extract_sessdata(cfg=None):
    if cfg and cfg.get("sessdata"):
        value = str(cfg["sessdata"]).strip()
        match = re.search(r"SESSDATA=([^;]+)", value)
        return match.group(1) if match else value
    try:
        value = getattr(account, "SESSDATA", "")
        if value:
            return str(value).strip()
    except Exception:
        pass
    try:
        getter = getattr(account, "get_cookie_dict", None)
        if getter:
            data = getter() or {}
            if data.get("SESSDATA"):
                return str(data["SESSDATA"]).strip()
    except Exception:
        pass
    try:
        cookie_file = getattr(account, "COOKIE_FILE", None)
        if cookie_file is not None and cookie_file.exists():
            text = cookie_file.read_text(encoding="utf-8")
            match = re.search(r"SESSDATA=([^;]+)", text)
            if match:
                return match.group(1).strip()
    except Exception:
        pass
    try:
        info = getattr(account, "account_info", None) or {}
        for key in ("sessdata", "SESSDATA", "sess_data", "cookie"):
            value = info.get(key)
            if value:
                value = str(value)
                match = re.search(r"SESSDATA=([^;]+)", value)
                return match.group(1) if match else value.split(";")[0].strip()
    except Exception:
        pass
    return ""


async def fetch_my_info(force=False, cfg=None):
    """B站 myinfo 不走 OpenAI 协议，仍用 aiohttp。"""
    cfg = cfg or load_config()
    now = time.time()
    try:
        cur_uid = int(getattr(account, "UID", 0) or 0)
    except Exception:
        cur_uid = 0

    with _myinfo_lock:
        cached = _myinfo_cache["data"]
        if (
            not force and cached and cached.get("mid") == cur_uid
            and now - _myinfo_cache["ts"] < _MYINFO_TTL
        ):
            return cached

    sessdata = _extract_sessdata(cfg)
    if not sessdata:
        log("未找到 SESSDATA，无法读取账号信息", "AI", show=False)
        return None

    headers = {
        "Cookie": f"SESSDATA={sessdata}",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
        ),
    }
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(_MYINFO_URL, headers=headers) as resp:
                if resp.status != 200:
                    log_err(f"myinfo HTTP {resp.status}")
                    return None
                result = await resp.json(content_type=None)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log_err(f"读取账号信息失败: {exc}")
        return None

    if not isinstance(result, dict) or result.get("code") != 0:
        log_err(
            f"myinfo 返回异常: "
            f"{result.get('code') if isinstance(result, dict) else '格式错误'}"
        )
        return None

    data = result.get("data") or {}
    slim = {
        "mid": data.get("mid"),
        "name": data.get("name"),
        "sex": data.get("sex"),
        "sign": data.get("sign"),
        "level": data.get("level"),
        "vip": ((data.get("vip") or {}).get("status") == 1),
        "official": ((data.get("official") or {}).get("title") or ""),
    }
    with _myinfo_lock:
        _myinfo_cache["data"] = slim
        _myinfo_cache["ts"] = now
    log(
        f"已读取账号信息：{slim.get('name')} (Lv{slim.get('level')})",
        "AI", show=False,
    )
    return slim


def build_persona(cfg=None, myinfo=None):
    cfg = cfg or load_config()
    base = cfg.get("persona") or _DEFAULT_PERSONA
    if myinfo is None:
        with _myinfo_lock:
            myinfo = _myinfo_cache["data"]
    lines = [base]
    if myinfo:
        parts = []
        if myinfo.get("name"):
            parts.append(f"你的 B站昵称是「{myinfo['name']}」")
        if myinfo.get("level") is not None:
            parts.append(f"账号等级 Lv{myinfo['level']}")
        if myinfo.get("sign"):
            parts.append(f"个性签名「{myinfo['sign']}」")
        if myinfo.get("official"):
            parts.append(f"认证「{myinfo['official']}」")
        if myinfo.get("vip"):
            parts.append("你是大会员")
        if myinfo.get("sex") in ("男", "女"):
            parts.append(f"性别{myinfo['sex']}")
        if parts:
            lines.append(
                "【你的真实账号信息】" + "；".join(parts)
                + "。这些是真实的你，聊天时可以自然带出，但别刻意炫耀。"
            )
    lines.append(
        "【硬性身份规则】你就是「梦梦」，是依依的妹妹，"
        "是直播间里最暖心的小棉袄，不是 AI、助手或语言模型。"
        "「依依」是你的哥哥，不是你自己的名字。"
        "每条回复必须出现「梦梦」二字。不要自称「依依」或其他名字。"
    )
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 房间上下文
# ----------------------------------------------------------------------
class _RoomContext:
    def __init__(self):
        self.chat_history = deque(maxlen=50)
        self.gift_history = deque(maxlen=20)
        self.sc_history = deque(maxlen=10)
        self.last_danmu = None
        self.last_reply_ts = 0.0
        self.recent_replies = deque(maxlen=20)
        self.hour_window = deque()
        self.hm_last_reply_ts = 0.0


# ----------------------------------------------------------------------
# 主管理器
# ----------------------------------------------------------------------
class AIReplyManager:
    HM_REPLY_COOLDOWN = 30.0
    SEND_WAIT_TIMEOUT = 30.0
    DEFAULT_CONTEXT_SIZE = 10

    # 端点连续失败后的退避：15s、30s、60s、120s、最多 300s
    CIRCUIT_BASE_SECONDS = 15.0
    CIRCUIT_MAX_SECONDS = 300.0

    def __init__(self):
        self._lock = threading.RLock()
        self._contexts = {}
        self._enabled = False
        self._lives_getter = None
        self._worker_thread = None
        self._loop = None
        self._queue = None
        self._ready_event = threading.Event()
        self._stop_event = threading.Event()
        self._consumer_task = None
        self._stats = {
            "total_events": 0,
            "replies_sent": 0,
            "replies_failed": 0,
            "replies_skipped": 0,
        }
        self._endpoint_lock = threading.RLock()
        self._endpoint_states = {}
        # SDK 备选路径的 client 池；主路径不使用，仅 _call_endpoint_with_client 备用
        self._clients = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self, lives_getter=None):
        if lives_getter is not None:
            self._lives_getter = lives_getter
        if self._enabled:
            return True
        invalidate_cache()
        cfg = load_config()
        if not cfg.get("enabled"):
            log("AI 自动回复未启用（enabled=false）", "AI", show=False)
            return False
        endpoints = get_active_endpoints(cfg)
        if not endpoints:
            log_err("AI 自动回复未配置任何可用 API 端点")
            return False

        self._enabled = True
        self._stop_event.clear()
        self._ready_event.clear()
        self._worker_thread = threading.Thread(
            target=self._run_loop, daemon=True, name="ai-reply"
        )
        self._worker_thread.start()
        if not self._ready_event.wait(timeout=5.0):
            log_err("AI 回复事件循环初始化超时")
            self._enabled = False
            self._stop_event.set()
            return False
        log(f"AI 自动回复已启动（{len(endpoints)} 个端点）", "AI")
        return True

    def stop(self):
        if not self._enabled:
            return
        self._enabled = False
        self._stop_event.set()
        loop = self._loop
        if loop and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._cancel_consumer)
            except Exception:
                pass
        thread = self._worker_thread
        if thread and thread.is_alive():
            thread.join(timeout=5.0)
        self._worker_thread = None
        self._ready_event.clear()
        log("AI 自动回复已停止", "AI")

    def _cancel_consumer(self):
        task = getattr(self, "_consumer_task", None)
        if task and not task.done():
            task.cancel()

    def is_enabled(self):
        return self._enabled

    def set_enabled(self, value, lives_getter=None):
        cfg = load_config()
        cfg["enabled"] = bool(value)
        save_config(cfg)
        if lives_getter is not None:
            self._lives_getter = lives_getter
        if value:
            self.start(lives_getter=self._lives_getter)
        else:
            self.stop()

    def apply_config(self, cfg):
        save_config(cfg)
        was_enabled = self._enabled
        if was_enabled:
            self.stop()
        if cfg.get("enabled") and get_active_endpoints(cfg):
            self.start(lives_getter=self._lives_getter)

    def get_stats(self):
        with self._lock:
            return dict(self._stats)

    # ------------------------------------------------------------------
    # 连接测试（全部走 aiohttp）
    # ------------------------------------------------------------------
    async def test_connection(self, cfg=None):
        cfg = cfg or load_config()
        endpoints = cfg.get("api_endpoints") or []
        if not endpoints:
            return False, "未配置任何 API 端点"
        results = []
        all_ok = True
        for index, ep in enumerate(endpoints):
            if not isinstance(ep, dict):
                results.append(f"#{index + 1}: 数据异常")
                all_ok = False
                continue
            if not ep.get("enabled", True):
                results.append(f"#{index + 1}: 已禁用，跳过")
                continue
            base = (ep.get("api_base") or "").rstrip("/")
            key = (ep.get("api_key") or "").strip()
            model = pick_model(ep)
            tag = f"#{index + 1} ({base or '空'} · {model or '未选模型'})"
            if not base or not key:
                results.append(f"{tag} 缺少 api_base 或 api_key")
                all_ok = False
                continue

            models_ok, models = await fetch_models_from_api(
                base, key, timeout=15)
            if models_ok:
                hint = ("模型在列表" if model in models
                        else "模型不在 /models 列表")
                results.append(
                    f"{tag} /models 通过（{len(models)} 个，{hint}）"
                )
            else:
                results.append(f"{tag} /models 警告: {models}")

            ok, content = await _call_chat_aiohttp(
                ep, "回复一个字：好", cfg, timeout=30,
            )
            if ok:
                results.append(f"{tag} chat 通过（{content[:20]}）")
            else:
                results.append(f"{tag} chat 失败: {content}")
                all_ok = False
        return all_ok, "\n".join(results)

    # ------------------------------------------------------------------
    # 上下文
    # ------------------------------------------------------------------
    def _get_ctx(self, room_id):
        key = str(room_id)
        with self._lock:
            ctx = self._contexts.get(key)
            if ctx is None:
                ctx = _RoomContext()
                self._contexts[key] = ctx
            return ctx

    def _get_live(self, room_id):
        if not self._lives_getter:
            return None
        try:
            lives = self._lives_getter() or {}
        except Exception:
            return None
        for key in (room_id, str(room_id)):
            try:
                if key in lives and lives[key] is not None:
                    return lives[key]
            except Exception:
                pass
        try:
            rid = int(room_id)
            if rid in lives and lives[rid] is not None:
                return lives[rid]
        except Exception:
            pass
        return None

    def _build_recent_danmu_text(self, room_id, n=None):
        if n is None:
            n = self.DEFAULT_CONTEXT_SIZE
        try:
            n = max(1, int(n))
        except (TypeError, ValueError):
            n = self.DEFAULT_CONTEXT_SIZE
        live = self._get_live(room_id)
        if live is not None and hasattr(live, "get_recent_danmu"):
            try:
                items = live.get_recent_danmu(n)
                if items:
                    lines = [
                        f"{item.get('uname', '?')}: {item.get('text', '')}"
                        for item in items
                    ]
                    return "\n".join(lines), len(items)
            except Exception:
                pass
        ctx = self._get_ctx(room_id)
        if ctx.chat_history:
            items = list(ctx.chat_history)[-n:]
            return "\n".join(
                f"{user}: {content}" for _, user, content in items
            ), len(items)
        return "(暂无)", 0

    # ------------------------------------------------------------------
    # 事件接入
    # ------------------------------------------------------------------
    def _enqueue_threadsafe(self, item):
        loop = self._loop
        queue = self._queue
        if not self._enabled or loop is None or queue is None:
            return False
        if not loop.is_running() or self._stop_event.is_set():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                queue.put(item), loop)
            future.result(timeout=2.0)
            return True
        except Exception as exc:
            log_err(f"AI 事件入队失败: {exc}")
            return False

    def _trigger_human_machine_reply(self, room_id, user, content, ctx):
        now = time.time()
        if now - ctx.hm_last_reply_ts < self.HM_REPLY_COOLDOWN:
            return
        item = (room_id, "human_machine", f"{user}: {content}", now)
        if self._enqueue_threadsafe(item):
            ctx.hm_last_reply_ts = now
        else:
            log_err("人机事件未能入队，未占用冷却时间", room_id=room_id)

    def on_message(self, room_id, msg, style=None, color_info=None):
        if not self._enabled:
            return
        with self._lock:
            self._stats["total_events"] += 1
        if msg:
            msg = msg.replace("\n", " ").replace("\r", " ")

        cfg = load_config()
        target_rooms = cfg.get("target_rooms", [])
        if target_rooms:
            try:
                if int(room_id) not in [int(room) for room in target_rooms]:
                    return
            except Exception:
                return

        kind = _classify(msg)
        if kind in ("history", "me", "other"):
            return

        ctx = self._get_ctx(room_id)
        now = time.time()
        my_uname = _get_my_uname()

        if kind == "danmu":
            match = _DANMU_RE.match(msg)
            if match:
                user = match.group(1).strip()
                content = match.group(2).strip()
                while user.startswith("]"):
                    user = user[1:].lstrip()
                content = _EMOTICON_TAIL_RE.sub("", content).strip()
                content = re.sub(r"\s+", " ", content).strip()
                if my_uname and user == my_uname:
                    return
                if content:
                    ctx.chat_history.append((now, user, content))
                    ctx.last_danmu = (now, user, content)
                    if "人机" in content:
                        log(
                            f"检测到 人机: {user}: {content[:40]}",
                            "AI", show=False, room_id=room_id,
                        )
                        self._trigger_human_machine_reply(
                            room_id, user, content, ctx
                        )
                        return
        elif kind == "gift":
            ctx.gift_history.append((now, msg))
        elif kind == "sc":
            ctx.sc_history.append((now, msg))

        trigger_only_on = cfg.get(
            "trigger_only_on", ["danmu", "gift", "sc"]
        )
        if kind not in trigger_only_on:
            return
        trigger_keywords = cfg.get("trigger_keywords", [])
        if trigger_keywords and not any(
            keyword and keyword in msg for keyword in trigger_keywords
        ):
            return
        if not ctx.last_danmu:
            return
        if not self._should_reply(ctx, cfg):
            with self._lock:
                self._stats["replies_skipped"] += 1
            return

        if not self._enqueue_threadsafe((room_id, kind, msg, now)):
            log_err(
                "AI 事件入队失败：事件循环未就绪或队列不可用",
                room_id=room_id,
            )

    def _should_reply(self, ctx, cfg):
        now = time.time()
        try:
            min_interval = max(0.0, float(cfg.get("min_interval", 60)))
        except (TypeError, ValueError):
            min_interval = 60.0
        try:
            max_per_hour = max(1, int(cfg.get("max_per_hour", 20)))
        except (TypeError, ValueError):
            max_per_hour = 20
        try:
            probability = min(
                1.0, max(0.0, float(cfg.get("reply_probability", 0.3)))
            )
        except (TypeError, ValueError):
            probability = 0.3

        if now - ctx.last_reply_ts < min_interval:
            return False
        hour_ago = now - 3600
        while ctx.hour_window and ctx.hour_window[0] < hour_ago:
            ctx.hour_window.popleft()
        if len(ctx.hour_window) >= max_per_hour:
            return False
        return random.random() < probability

    # ------------------------------------------------------------------
    # 后台事件循环
    # ------------------------------------------------------------------
    def _run_loop(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._queue = asyncio.Queue()
        try:
            loop.set_exception_handler(self._silent_handler)
            loop.run_until_complete(self._async_main())
        except Exception as exc:
            log_err(f"AI 回复主循环异常: {exc}")
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None
            self._queue = None
            self._clients = None
            self._ready_event.clear()

    @staticmethod
    def _silent_handler(loop, context):
        exc = context.get("exception")
        if isinstance(
            exc,
            (
                ConnectionResetError, ConnectionAbortedError,
                ConnectionRefusedError, BrokenPipeError, TimeoutError, OSError,
            ),
        ):
            return
        try:
            log_err(f"AI asyncio: {context.get('message', '')} ({exc!r})")
        except Exception:
            pass

    async def _async_main(self):
        try:
            await fetch_my_info(cfg=load_config())
        except Exception:
            pass
        consumer = asyncio.create_task(self._consumer())
        self._consumer_task = consumer
        self._ready_event.set()
        try:
            while not self._stop_event.is_set():
                await asyncio.sleep(0.5)
        finally:
            consumer.cancel()
            try:
                await consumer
            except asyncio.CancelledError:
                pass

    # ------------------------------------------------------------------
    # SDK 备选路径（不参与主路径）
    # ------------------------------------------------------------------
    def _get_client(self, ep):
        base = (ep.get("api_base") or "").rstrip("/")
        key = (ep.get("api_key") or "").strip()
        cache_key = (base, key)
        clients = self._clients
        if clients is None:
            clients = {}
            self._clients = clients
        client = clients.get(cache_key)
        if client is None:
            client = AsyncOpenAI(
                base_url=base,
                api_key=key,
                timeout=30.0,
                max_retries=0,
            )
            clients[cache_key] = client
        return client

    async def _call_endpoint_with_client(self, client, ep, prompt, cfg):
        """SDK 备选路径。主路径已改走 _call_chat_aiohttp，本方法仅供外部调用。"""
        if not _OPENAI_AVAILABLE:
            return False, "未安装 openai 库，SDK 备选路径不可用"
        model = pick_model(ep)
        if not model:
            return False, "未选择模型"
        try:
            max_tokens = max(1, int(cfg.get("max_tokens", 80)))
        except (TypeError, ValueError):
            max_tokens = 80
        try:
            temperature = float(cfg.get("temperature", 0.9))
        except (TypeError, ValueError):
            temperature = 0.9

        if _is_reasoning_model(model):
            variants = [
                {"max_completion_tokens": max_tokens},
                {"max_tokens": max_tokens},
                {},
            ]
        else:
            variants = [
                {"max_tokens": max_tokens, "temperature": temperature},
                {"max_tokens": max_tokens},
                {"max_completion_tokens": max_tokens},
            ]

        last_error = ""
        for index, extra in enumerate(variants, 1):
            body = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                **extra,
            }
            try:
                resp = await client.chat.completions.create(**body)
                return True, _extract_ai_content_sdk(resp)

            except _openai.AuthenticationError:
                return False, "HTTP 401：API Key 无效或无权限"
            except _openai.PermissionDeniedError as exc:
                return False, f"HTTP 403：访问被拒绝，响应={str(exc)[:500]}"
            except _openai.RateLimitError as exc:
                retry = ""
                try:
                    if exc.response is not None:
                        retry = exc.response.headers.get("retry-after", "")
                except Exception:
                    pass
                seconds = _retry_after_seconds(retry)
                suffix = (
                    f"建议等待 {seconds:.1f}s"
                    if seconds is not None else "未提供有效 Retry-After"
                )
                return False, (
                    f"HTTP 429：端点限流，{suffix}；响应={str(exc)[:500]}"
                )
            except _openai.BadRequestError as exc:
                last_error = f"HTTP 400: {str(exc)[:500]}"
                log(
                    f"模型参数不兼容 [{model}] "
                    f"变体 {index}/{len(variants)}: {last_error}",
                    "AI", show=False,
                )
                continue
            except _openai.UnprocessableEntityError as exc:
                last_error = f"HTTP 422: {str(exc)[:500]}"
                log(
                    f"模型参数不兼容 [{model}] "
                    f"变体 {index}/{len(variants)}: {last_error}",
                    "AI", show=False,
                )
                continue
            except _openai.NotFoundError as exc:
                return False, f"HTTP 404：接口不存在；响应={str(exc)[:500]}"
            except _openai.APITimeoutError:
                return False, "请求超时（30秒）"
            except _openai.APIConnectionError as exc:
                return False, f"网络请求异常: {type(exc).__name__}: {exc}"
            except _openai.APIStatusError as exc:
                status = getattr(exc, "status_code", "?")
                return False, f"HTTP {status}：{str(exc)[:500]}"
            except asyncio.CancelledError:
                raise
            except RecursionError:
                return False, (
                    "底层递归异常（openai SDK / httpx 兼容问题，"
                    "请升级 openai 与 httpx，或换 aiohttp 直连）"
                )
            except Exception as exc:
                return False, f"请求异常: {type(exc).__name__}: {exc}"

        return False, last_error or "所有参数变体均失败"

    # ------------------------------------------------------------------
    # 主路径：aiohttp 直连
    # ------------------------------------------------------------------
    async def _call_endpoint(self, ep, prompt, cfg):
        """主路径：直接用 aiohttp 调 /chat/completions，绕开 openai SDK。"""
        return await _call_chat_aiohttp(ep, prompt, cfg, timeout=30)

    # ------------------------------------------------------------------
    # consumer
    # ------------------------------------------------------------------
    async def _consumer(self):
        self._clients = {}
        try:
            while not self._stop_event.is_set():
                try:
                    item = await asyncio.wait_for(
                        self._queue.get(), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
                try:
                    room_id, kind, msg, _timestamp = item
                    cfg = load_config()
                    await self._process_one(room_id, kind, msg, cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_err(f"AI 回复处理异常: {exc}", room_id=room_id)
                finally:
                    try:
                        self._queue.task_done()
                    except Exception:
                        pass
        finally:
            clients = self._clients or {}
            self._clients = None
            for client in clients.values():
                try:
                    await client.close()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    async def _send_reply(self, room_id, ctx, reply):
        if not reply:
            return False
        if not self._lives_getter:
            log_err("AI 回复失败: lives_getter 未设置", room_id=room_id)
            with self._lock:
                self._stats["replies_failed"] += 1
            return False

        live = self._get_live(room_id)
        if live is None:
            try:
                lives = self._lives_getter() or {}
                keys = list(lives.keys())[:10]
            except Exception:
                keys = "?"
            log_err(
                f"AI 回复失败: 找不到 live 对象，room_id={room_id!r}, "
                f"lives_keys={keys!r}",
                room_id=room_id,
            )
            with self._lock:
                self._stats["replies_failed"] += 1
            return False

        try:
            if hasattr(live, "is_live") and not live.is_live():
                log(
                    "当前未在直播中，静默跳过 AI 回复",
                    "AI", show=False, room_id=room_id,
                )
                return False
        except Exception as exc:
            log(
                f"读取直播状态失败，继续尝试发送: {exc}",
                "AI", show=False, room_id=room_id,
            )

        send_fn = getattr(live, "send_danmu", None)
        if not callable(send_fn):
            log_err(
                "AI 回复失败: live 对象无 send_danmu 方法",
                room_id=room_id,
            )
            with self._lock:
                self._stats["replies_failed"] += 1
            return False

        try:
            live_loop = getattr(live, "loop", None)
            if (
                live_loop is not None
                and live_loop is not self._loop
                and live_loop.is_running()
            ):
                future = asyncio.run_coroutine_threadsafe(
                    send_fn(reply, priority=True), live_loop
                )
                try:
                    await asyncio.wait_for(
                        asyncio.shield(asyncio.wrap_future(future)),
                        timeout=self.SEND_WAIT_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    future.cancel()
                    log_err(
                        f"AI 弹幕排队超时（{self.SEND_WAIT_TIMEOUT:.0f}s）",
                        room_id=room_id,
                    )
                    with self._lock:
                        self._stats["replies_failed"] += 1
                    return False
            else:
                await send_fn(reply, priority=True)

            now = time.time()
            ctx.last_reply_ts = now
            ctx.recent_replies.append(reply)
            ctx.hour_window.append(now)
            with self._lock:
                self._stats["replies_sent"] += 1
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_err(f"AI 回复发送失败: {exc}", room_id=room_id)
            with self._lock:
                self._stats["replies_failed"] += 1
            return False

    # ------------------------------------------------------------------
    # 内容处理：只 strip + 长度截断
    # ------------------------------------------------------------------
    def _finalize_reply(self, raw, ctx, max_chars, room_id=None, source="AI"):
        text = (raw or "").strip()
        if not text:
            log(f"{source} 内容为空", "AI", show=False, room_id=room_id)
            return ""
        return _truncate(text, max_chars)

    # ------------------------------------------------------------------
    # 事件处理
    # ------------------------------------------------------------------
    async def _process_one(self, room_id, kind, msg, cfg):
        ctx = self._get_ctx(room_id)
        if kind == "human_machine":
            await self._handle_human_machine(room_id, ctx, msg, cfg)
            return

        await asyncio.sleep(random.uniform(2.0, 8.0))
        reply = await self._generate_reply(room_id, kind, msg, cfg)
        if not reply:
            log(
                "AI 未获得可用回复（端点失败/熔断/返回空内容）",
                "AI", show=False, room_id=room_id,
            )
            with self._lock:
                self._stats["replies_skipped"] += 1
            return
        if await self._send_reply(room_id, ctx, reply):
            log(f"AI 回复已发送: {reply}", "AI")

    async def _handle_human_machine(self, room_id, ctx, msg, cfg):
        await asyncio.sleep(random.uniform(1.0, 3.0))
        max_chars = cfg.get("max_chars", 40)
        reply = ""
        try:
            reply = await self._generate_reply(
                room_id, "human_machine", msg, cfg, hm_hint=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_err(f"人机 AI 生成失败: {exc}", room_id=room_id)

        if reply:
            if await self._send_reply(room_id, ctx, reply):
                log(f"[人机-AI] {reply}", "AI")
                return

        reply = ""
        for _ in range(4):
            candidate = self._finalize_reply(
                _HM_POOL.pick(), ctx, max_chars, room_id,
                source="人机-模板",
            )
            if candidate:
                reply = candidate
                break
        if not reply:
            reply = _truncate(_HUMAN_MACHINE_REPLIES[0], max_chars)
        if reply and await self._send_reply(room_id, ctx, reply):
            log(f"[人机-模板] {reply}", "AI")

    async def _generate_reply(
        self, room_id, kind, trigger_msg, cfg, hm_hint=False
    ):
        ctx = self._get_ctx(room_id)
        try:
            context_n = max(1, int(cfg.get("context_size", 10)))
        except (TypeError, ValueError):
            context_n = 10
        chat_text, n_danmu = self._build_recent_danmu_text(
            room_id, context_n
        )
        danmu_header = (
            f"【最近 {n_danmu} 条弹幕】"
            f"（共 {n_danmu} 条，按时间正序，最新在最后；"
            f"最多取 {context_n} 条）"
        )
        gift_lines = [gift for _, gift in list(ctx.gift_history)[-5:]]
        gift_text = "\n".join(gift_lines) if gift_lines else "(暂无)"
        sc_lines = [sc for _, sc in list(ctx.sc_history)[-3:]]
        sc_text = "\n".join(sc_lines) if sc_lines else "(暂无)"
        last_danmu = ""
        if ctx.last_danmu:
            _, user, content = ctx.last_danmu
            last_danmu = f"{user}: {content}"

        myinfo = await fetch_my_info(cfg=cfg)
        persona = build_persona(cfg, myinfo)
        try:
            max_chars = max(5, int(cfg.get("max_chars", 40)))
        except (TypeError, ValueError):
            max_chars = 40

        hm_block = ""
        if hm_hint:
            hm_block = (
                "★ 特殊情境：有观众说你是「人机」，在调侃你是 AI。\n"
                "请以梦梦身份可爱地反驳，带一点小傲娇，更多是软萌俏皮。"
                "可以顺带提一句你哥哥依依，但不要长篇大论、不要分析、不要解释。\n"
            )

        prompt = f"""{persona}

【重点分析的观众弹幕】
{last_danmu or "(暂无)"}

【触发事件】
{trigger_msg}

{hm_block}{danmu_header}
{chat_text}

【最近礼物】
{gift_text}

【最近SC】
{sc_text}

请以「梦梦」（依依的妹妹、暖心小棉袄）的口吻，针对上面的【重点分析的观众弹幕】发一条B站弹幕。要求：
1. 每次回复最多 {max_chars} 个字（含标点、表情符号），绝对不能超过 {max_chars} 字，超过就整条作废
2. 像真人在直播间随口聊天，可以带呀、啦、诶、嘛、嘿嘿这种语气词，软萌可爱为主，偶尔小傲娇；可以用 qwq、awa、owo、>w<、UwU、♡、✿ 等颜文字
3. 你是暖心小棉袄，优先共情、安慰、陪聊、接话；不展现技术，不报术语、不分析原理、不秀操作，技术问题就可爱地推给哥哥依依
4. 不要提及自己是 AI，不要解释，不要分析
5. 不要重复最近的弹幕内容
6. 回复里必须出现「梦梦」二字
7. 如果实在没什么好回复的，输出空字符串
8. 只输出弹幕内容本身，不要任何前缀或说明
9. 你是全世界最可爱的妹妹；「i love MengMeng～」是哥哥平时最常对你说的话，意思是「爱你梦梦」，听到会害羞，偶尔也可以自己小小声念一句

直接输出弹幕内容："""

        endpoints = get_active_endpoints(cfg)
        if not endpoints:
            log_err("AI 生成失败: 无可用端点")
            return ""

        errors = []
        total = len(endpoints)
        attempted = 0

        for index, ep in enumerate(endpoints, 1):
            tag = _ep_tag(ep)
            available, wait_seconds = self._endpoint_available(ep)
            if not available:
                errors.append(
                    f"#{index}/{total} {tag} 熔断中，"
                    f"剩余 {wait_seconds:.1f}s"
                )
                log(
                    f"AI 跳过熔断端点 #{index}/{total}: {tag} "
                    f"剩余 {wait_seconds:.1f}s",
                    "AI", show=False, room_id=room_id,
                )
                continue

            attempted += 1
            log(
                f"AI 调用端点 #{index}/{total}: {tag}"
                f"（弹幕 {n_danmu} 条）",
                "AI", show=False, room_id=room_id,
            )
            started = time.time()
            ok, content = await self._call_endpoint(ep, prompt, cfg)
            cost_ms = int((time.time() - started) * 1000)

            if not ok:
                failures, delay = self._endpoint_failure(ep, content)
                errors.append(
                    f"#{index}/{total} {tag} {content} "
                    f"(熔断 {delay:.0f}s，第 {failures} 次失败)"
                )
                log(
                    f"AI 端点失败 #{index}/{total}: {tag} "
                    f"({cost_ms}ms) {content}；退避 {delay:.0f}s",
                    "AI", show=False, room_id=room_id,
                )
                continue

            self._endpoint_success(ep)
            finalized = self._finalize_reply(
                content, ctx, max_chars, room_id,
                source=f"端点 #{index}/{total} {tag}",
            )
            if not finalized:
                errors.append(
                    f"#{index}/{total} {tag} 返回空内容，尝试下一个端点"
                )
                log(
                    f"AI 端点 #{index}/{total} 返回空内容，"
                    f"换下一个端点: {tag}",
                    "AI", show=False, room_id=room_id,
                )
                continue

            log(
                f"AI 端点成功 #{index}/{total}: {tag} ({cost_ms}ms)",
                "AI", show=False, room_id=room_id,
            )
            return finalized

        if errors:
            log_err(
                "所有可用 AI 端点均失败：\n" + "\n".join(errors),
                room_id=room_id,
            )
        elif attempted == 0:
            log(
                "所有 AI 端点均处于熔断期，本次跳过 API 请求",
                "AI", show=False, room_id=room_id,
            )
        return ""

    # ------------------------------------------------------------------
    # 端点熔断
    # ------------------------------------------------------------------
    def _endpoint_state_key(self, ep):
        return (
            (ep.get("api_base") or "").rstrip("/"),
            pick_model(ep),
        )

    def _endpoint_available(self, ep):
        key = self._endpoint_state_key(ep)
        now = time.time()
        with self._endpoint_lock:
            state = self._endpoint_states.get(key)
            if not state:
                return True, 0.0
            until = state.get("blocked_until", 0.0)
            if now >= until:
                return True, 0.0
            return False, until - now

    def _endpoint_success(self, ep):
        key = self._endpoint_state_key(ep)
        with self._endpoint_lock:
            self._endpoint_states.pop(key, None)

    def _endpoint_failure(self, ep, error):
        key = self._endpoint_state_key(ep)
        now = time.time()
        with self._endpoint_lock:
            state = self._endpoint_states.setdefault(
                key, {"failures": 0, "blocked_until": 0.0}
            )
            state["failures"] += 1
            failures = state["failures"]
            delay = min(
                self.CIRCUIT_MAX_SECONDS,
                self.CIRCUIT_BASE_SECONDS * (2 ** min(failures - 1, 5)),
            )
            match = re.search(r"建议等待 ([0-9.]+)s", str(error))
            if match:
                try:
                    delay = max(delay, float(match.group(1)))
                except ValueError:
                    pass
            state["blocked_until"] = now + delay
            return failures, delay


ai_reply_manager = AIReplyManager()