# -*- coding: utf-8 -*-
"""AI 自动回复模块（OpenAI 兼容接口，多端点 failover）

角色：梦依依OVO（高一男孩子，软萌可爱、偶尔小傲娇、班里信息技术最厉害的隐藏技术宅）
分析目标：最近一条观众弹幕（自动排除本人）
特殊触发：
  - 弹幕包含「人机」→ 交给 AI 综合分析后傲娇反击；AI 失败/空则洗牌池模板兜底
主播下播：live.is_live() 为 False 时静默，不发送任何 AI 回复

多端点：
  - 配置结构 api_endpoints = [{api_base, api_key, models, current_model, enabled}, ...]
  - 模型列表通过 GET {api_base}/models 读取（不再手填）
  - 对话统一走 POST {api_base}/chat/completions（标准 OpenAI）
  - 调用时按配置顺序遍历，任一成功即返回；全部失败才放弃
  - ★ 修复：自动适配 gpt-5.x/6.x、claude-opus-4/5 等新模型的 max_completion_tokens

其它：
  - 文案随机：人机兜底模板用洗牌池，多房间共享
  - 跨 loop：priority=True 走 2~8 秒短队列 + asyncio.shield 保护
  - UI 控制：配置保存在 rooms/ai_reply_config.json
  - ★ 修复：lives.get(room_id) 兼容 int/str key
  - ★ 修复：所有失败路径均有日志，便于排查
  - ★ 新增：每次调用 API 前/后日志标明端点（api_base · model）
  - ★ 新增：prompt 附带最近 10 条弹幕（不足 10 条取全部）
"""
import asyncio
import json
import random
import re
import threading
import time
from collections import deque
from pathlib import Path

import aiohttp

import account
from logger import log, log_err


_CONFIG_FILE = Path("rooms") / "ai_reply_config.json"

# ============================================================
#  人设
# ============================================================
_DEFAULT_PERSONA = (
    "你是 B站直播间里的普通观众，名叫「梦依依OVO」，大家叫你「依依」。"
    "你是高一男孩子，性格软萌可爱，偶尔有点小傲娇。"
    "你非常喜欢洛天依，一直以「依依」自称，从不叫自己别的名字。"

    "【你的隐藏属性 · 技术宅】"
    "你是班里信息技术成绩最好的那个人，"
    "对编程、网络、系统、各种工具都很熟，"
    "同学遇到电脑问题第一个想到的就是你。"
    "聊到技术相关话题时你会明显来劲、眼睛发亮，"
    "但也不会卖弄、不会长篇大论——毕竟这是直播间弹幕，"
    "只会用一两句俏皮话点出来，比如「这个依依会」「小意思啦」「诶嘿这个我熟」。"
    "被人夸技术好时会小小得意一下，又假装不在意。"
    "遇到别人说错的技术常识，会忍住不说破，最多小声「emmm…其实不是这样啦」。"

    "【说话风格】"
    "简短、软软的、语气轻快，爱用颜文字和可爱小字符，"
    "例如 qwq、awa、owo、>w<、UwU、(◍•ᴗ•◍)、(ฅ´ω`ฅ)、"
    "(๑•̀ㅂ•́)و✧、●ｖ●、(｡･ω･｡)、♡、✿、喵、嘿嘿、诶嘿。"
    "平时很少生气，被逗急了才会小傲娇一下。"
    "从不像 AI，不卖弄知识，就是普通看直播的观众。"
)

_DEFAULT_CONFIG = {
    "enabled": False,
    "api_endpoints": [],   # [{api_base, api_key, models, current_model, enabled}]
    "temperature": 0.9,
    "max_tokens": 80,
    "target_rooms": [],
    "persona": _DEFAULT_PERSONA,
    "reply_probability": 0.3,
    "min_interval": 60,
    "max_per_hour": 20,
    "max_chars": 40,
    "context_size": 10,     # ★ 默认改为 10（原 15）
    "trigger_keywords": [],
    "trigger_only_on": ["danmu", "gift", "sc"],
    "sessdata": "",
}

# ============================================================
#  "人机"兜底模板（AI 失败/空时使用）
# ============================================================
_HUMAN_MACHINE_REPLIES = [
    "依依才不是人机！人机哪有依依这么懂代码的(๑•̀ㅂ•́)و✧",
    "哼～依依可是真人，还顺手写了个脚本呢qwq",
    "说谁人机！依依可是信息技术课代表哦(｀Д´)",
    "人机？依依要开始写 bug 了哦嘿嘿~",
    "依依明明是真人！还是班里最懂电脑的那个(◍•ᴗ•◍)",
    "又被人当人机啦…依依委屈，依依连算法都会的(｡•́︿•̀｡)",
    "哼！依依的代码都比人机有感情喵~",
    "人机可不会像依依这样撒娇哦>w<",
    "再说人机，依依就黑进你的电脑啦(๑•̀ㅂ•́)و✧",
    "依依是真人啦，不过真要装人机也能装得比人机像嘿嘿",
    "谁说的！依依可是技术担当，人机还得管依依叫前辈呢~",
    "人机？依依随手一个工具就比它强，哼唧owo",
    "别冤枉依依！依依写的程序都带颜文字的(◍•ᴗ•◍)",
    "人机有依依这么可爱吗？没有吧～喵",
    "依依才不跟人机比呢，根本没得比嘛(｡•ˇ‸ˇ•｡)",
]


# ============================================================
# ★ 洗牌池（完全随机 + 不重复，全局共享）
# ============================================================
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


# ============================================================
#  配置读写 + 迁移
# ============================================================
_config_lock = threading.RLock()
_config_cache = None


def _migrate_legacy_config(data):
    """兼容旧配置：把 api_base/api_key/model 迁移到 api_endpoints"""
    merged = dict(_DEFAULT_CONFIG)
    merged.update(data)
    if merged.get("api_endpoints"):
        return merged
    old_base = data.get("api_base")
    old_key = data.get("api_key")
    old_model = data.get("model")
    if old_base or old_key:
        merged["api_endpoints"] = [{
            "api_base": old_base or "",
            "api_key": old_key or "",
            "models": [old_model] if old_model else [],
            "current_model": old_model or "",
            "enabled": True,
        }]
    for k in ("api_base", "api_key", "model"):
        merged.pop(k, None)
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
                    merged = _migrate_legacy_config(data)
                    _config_cache = merged
                    return dict(merged)
        except Exception as e:
            log_err(f"读取 AI 回复配置失败: {e}")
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
                encoding="utf-8")
            tmp.replace(_CONFIG_FILE)
            _config_cache = dict(cfg)
            return True
        except Exception as e:
            log_err(f"保存 AI 回复配置失败: {e}")
            return False


def invalidate_cache():
    global _config_cache
    with _config_lock:
        _config_cache = None


def get_available_rooms():
    rooms = set()
    try:
        p = Path("rooms") / "rooms.json"
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            for r in data.get("rooms", []):
                try:
                    rid = int(r)
                    if rid > 0:
                        rooms.add(rid)
                except Exception:
                    pass
    except Exception:
        pass
    try:
        import main as _main
        for r in (getattr(_main, "ROOM_IDS", []) or []):
            try:
                rid = int(r)
                if rid > 0:
                    rooms.add(rid)
            except Exception:
                pass
    except Exception:
        pass
    return sorted(rooms)


# ============================================================
#  多端点工具
# ============================================================
def get_active_endpoints(cfg):
    """返回 enabled=True 且有 api_base+api_key 的端点列表（按配置顺序）"""
    out = []
    for ep in cfg.get("api_endpoints") or []:
        if not isinstance(ep, dict):
            continue
        if not ep.get("enabled", True):
            continue
        if not ep.get("api_base") or not ep.get("api_key"):
            continue
        out.append(ep)
    return out


def pick_model(ep):
    model = ep.get("current_model")
    if model:
        return model
    models = ep.get("models") or []
    if models:
        return models[0]
    return "deepseek-chat"


def _ep_tag(ep):
    """端点简短标识：api_base · model，用于日志"""
    base = (ep.get("api_base") or "").rstrip("/") or "?"
    return f"{base} · {pick_model(ep)}"


async def fetch_models_from_api(api_base, api_key, timeout=15):
    """从 {api_base}/models 读取模型列表

    返回 (ok, models_or_err)
    """
    base = (api_base or "").rstrip("/")
    if not base:
        return False, "api_base 为空"
    if not api_key:
        return False, "api_key 为空"
    url = f"{base}/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(url, headers=headers) as resp:
                if resp.status == 401:
                    return False, "认证失败（api_key 无效）"
                if resp.status == 404:
                    return False, "接口 404（该端点不支持 /v1/models）"
                if resp.status != 200:
                    txt = await resp.text()
                    return False, f"HTTP {resp.status}: {txt[:120]}"
                data = await resp.json()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return False, f"请求异常: {e}"

    items = data.get("data") or []
    models = []
    for it in items:
        if isinstance(it, dict) and it.get("id"):
            models.append(str(it["id"]))
    if not models:
        return False, "响应无模型列表"
    return True, models


# ============================================================
# ★ 模型族识别：决定用 max_tokens 还是 max_completion_tokens
# ============================================================
_REASONING_PATTERNS = (
    "gpt-5", "gpt-6", "o1", "o3", "o4",
    "claude-opus-4", "claude-opus-5",
    "deepseek-r", "qwq", "reasoner",
)


def _is_reasoning_model(model):
    low = (model or "").lower()
    return any(p in low for p in _REASONING_PATTERNS)


async def _call_openai_chat(session, ep, prompt, cfg):
    """调用单个端点的 /chat/completions，自动适配模型参数

    返回 (ok, content_or_err)
    """
    base = (ep.get("api_base") or "").rstrip("/")
    api_key = ep.get("api_key") or ""
    model = pick_model(ep)
    if not base:
        return False, "api_base 为空"
    if not api_key:
        return False, "api_key 为空"
    if not model:
        return False, "未选择模型"

    url = f"{base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    max_tokens = cfg.get("max_tokens", 80)
    temperature = cfg.get("temperature", 0.9)

    # 按模型族生成参数变体，从最可能成功到最宽松
    if _is_reasoning_model(model):
        variants = [
            {"max_completion_tokens": max_tokens},   # 标准推理模型
            {"max_tokens": max_tokens},              # 中转站映射到普通 chat
            {},                                      # 极少数不认这两个字段
        ]
    else:
        variants = [
            {"max_tokens": max_tokens, "temperature": temperature},
            {"max_tokens": max_tokens},              # 不认 temperature
            {"max_completion_tokens": max_tokens},   # 新版 OpenAI 兼容
        ]

    last_err = ""
    for extra in variants:
        body = {"model": model,
                "messages": [{"role": "user", "content": prompt}],
                **extra}
        try:
            async with session.post(
                    url, headers=headers, json=body,
                    timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 401:
                    return False, "认证失败（api_key 无效）"
                if resp.status == 429:
                    return False, "限流"
                if resp.status in (400, 422):
                    txt = await resp.text()
                    last_err = f"HTTP {resp.status}: {txt[:200]}"
                    log(f"参数不兼容 [{model}] 换参重试: {last_err}",
                        "AI", show=False)
                    continue
                if resp.status != 200:
                    txt = await resp.text()
                    return False, f"HTTP {resp.status}: {txt[:200]}"
                result = await resp.json()
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return False, "请求超时 30s"
        except Exception as e:
            return False, f"请求异常: {e}"

        try:
            choices = result.get("choices") or []
            if not choices:
                last_err = "响应无 choices"
                continue
            msg = choices[0].get("message") or {}
            content = msg.get("content") or ""
            # 推理模型有时 content 空但 reasoning_content 有内容
            if not content:
                content = msg.get("reasoning_content") or ""
            if content:
                return True, content
            last_err = "响应内容为空"
        except Exception as e:
            last_err = f"解析异常: {e}"

    return False, last_err or "所有参数变体均失败"


# ============================================================
#  消息分类 / 截断 / AI 化检测
# ============================================================
_HISTORY_RE = re.compile(r"^\[历史弹幕\]")
_ME_RE = re.compile(r"^\[我\]")
_GIFT_RE = re.compile(r"^\[礼物\]")
_SC_RE = re.compile(r"^\[SC\]")
_DANMU_RE = re.compile(
    r"^\[弹幕\]\s*(?:\[[^\]]+\]\s*)?([^:：]+)[:：]\s*(.+)$")
_EMOTICON_TAIL_RE = re.compile(
    r"\s*\[表情:\s*https?://[^\]]+\]\s*$")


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
    text = text.strip().replace("\n", " ").replace("\r", "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    cut = text[:max_len]
    for i in range(len(cut) - 1, max(0, len(cut) - 8), -1):
        if cut[i] in "，。！？、；：,.!?;: ~":
            return cut[:i]
    return cut


_AI_PHRASES = (
    "作为ai", "作为 ai", "作为一个ai", "作为一个 ai",
    "我是一个ai", "我是一个 ai",
    "以下是", "以下为",
    "建议您", "请注意",
    "可以为您", "综上所述",
)


def _looks_like_ai(text):
    low = text.lower()
    for p in _AI_PHRASES:
        if p in low:
            return True
    return False


# ============================================================
#  登录用户信息读取
# ============================================================
_MYINFO_URL = "https://api.bilibili.com/x/space/myinfo"
_MYINFO_TTL = 1800
_myinfo_cache = {"data": None, "ts": 0.0}
_myinfo_lock = threading.Lock()


def _extract_sessdata(cfg=None):
    if cfg and cfg.get("sessdata"):
        v = str(cfg["sessdata"]).strip()
        m = re.search(r"SESSDATA=([^;]+)", v)
        return m.group(1) if m else v

    try:
        v = getattr(account, "SESSDATA", "")
        if v:
            return str(v).strip()
    except Exception:
        pass

    try:
        fn = getattr(account, "get_cookie_dict", None)
        if fn:
            d = fn() or {}
            if d.get("SESSDATA"):
                return str(d["SESSDATA"]).strip()
    except Exception:
        pass

    try:
        cf = getattr(account, "COOKIE_FILE", None)
        if cf is not None and cf.exists():
            txt = cf.read_text(encoding="utf-8")
            m = re.search(r"SESSDATA=([^;]+)", txt)
            if m:
                return m.group(1).strip()
    except Exception:
        pass

    try:
        info = getattr(account, "account_info", None) or {}
        for k in ("sessdata", "SESSDATA", "sess_data", "cookie"):
            v = info.get(k)
            if v:
                v = str(v)
                m = re.search(r"SESSDATA=([^;]+)", v)
                return m.group(1) if m else v.split(";")[0].strip()
    except Exception:
        pass

    return ""


async def fetch_my_info(force=False, cfg=None):
    cfg = cfg or load_config()
    now = time.time()
    try:
        cur_uid = int(getattr(account, "UID", 0) or 0)
    except Exception:
        cur_uid = 0

    with _myinfo_lock:
        cached = _myinfo_cache["data"]
        if (not force and cached
                and cached.get("mid") == cur_uid
                and now - _myinfo_cache["ts"] < _MYINFO_TTL):
            return cached

    sess = _extract_sessdata(cfg)
    if not sess:
        log("未找到 SESSDATA，无法读取账号信息", "AI", show=False)
        return None

    headers = {
        "Cookie": f"SESSDATA={sess}",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 Chrome/120.0 Safari/537.36"),
    }
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(_MYINFO_URL, headers=headers) as r:
                if r.status != 200:
                    log_err(f"myinfo HTTP {r.status}")
                    return None
                result = await r.json()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log_err(f"读取账号信息失败: {e}")
        return None

    if result.get("code") != 0:
        log_err(f"myinfo 返回 {result.get('code')}: "
                f"{result.get('message')}")
        return None

    d = result.get("data") or {}
    slim = {
        "mid": d.get("mid"),
        "name": d.get("name"),
        "sex": d.get("sex"),
        "sign": d.get("sign"),
        "level": d.get("level"),
        "vip": ((d.get("vip") or {}).get("status") == 1),
        "official": ((d.get("official") or {}).get("title") or ""),
    }
    with _myinfo_lock:
        _myinfo_cache["data"] = slim
        _myinfo_cache["ts"] = now
    log(f"已读取账号信息：{slim.get('name')} (Lv{slim.get('level')})",
        "AI", show=False)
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
                "【你的真实账号信息】" + "；".join(parts) + "。"
                "这些是真实的你，聊天时可以自然带出，但别刻意炫耀。")

    lines.append(
        "【硬性身份规则·必须遵守】你就是「依依」，不是 AI、不是助手、"
        "不是语言模型。每一条弹幕都必须以依依身份说话，并且"
        "**必须让回复里出现「依依」二字**"
        "（如「依依觉得…」「依依来啦」「依依才不…」）。"
        "绝不能自称其他名字，不能偶尔忘记人设，不能叫自己 AI 或机器人。")
    return "\n".join(lines)


def _ensure_yiyi(reply, max_chars):
    if not reply or "依依" in reply:
        return reply
    candidate = "依依" + reply
    if len(candidate) <= max_chars:
        return candidate
    allow = max_chars - 2
    if allow <= 0:
        return "依依"
    return "依依" + _truncate(reply, allow)


# ============================================================
#  每房间上下文
# ============================================================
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


# ============================================================
#  AI 自动回复管理器
# ============================================================
class AIReplyManager:
    HM_REPLY_COOLDOWN = 30.0
    SEND_WAIT_TIMEOUT = 30.0
    RECENT_DANMU_LIMIT = 10     # ★ [弹幕-10] 固定前 10 条

    def __init__(self):
        self._lock = threading.RLock()
        self._contexts = {}
        self._enabled = False
        self._lives_getter = None
        self._worker_thread = None
        self._loop = None
        self._stop_event = threading.Event()
        self._queue = None
        self._stats = {
            "total_events": 0,
            "replies_sent": 0,
            "replies_failed": 0,
            "replies_skipped": 0,
        }

    # ---------- 生命周期 ----------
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
        self._worker_thread = threading.Thread(
            target=self._run_loop, daemon=True, name="ai-reply")
        self._worker_thread.start()
        log(f"AI 自动回复已启动（{len(endpoints)} 个端点）", "AI")
        return True

    def stop(self):
        if not self._enabled:
            return
        self._enabled = False
        self._stop_event.set()
        t = self._worker_thread
        if t and t.is_alive():
            try:
                t.join(timeout=3.0)
            except Exception:
                pass
        self._worker_thread = None
        log("AI 自动回复已停止", "AI")

    def is_enabled(self):
        return self._enabled

    def set_enabled(self, v, lives_getter=None):
        cfg = load_config()
        cfg["enabled"] = bool(v)
        save_config(cfg)
        if lives_getter is not None:
            self._lives_getter = lives_getter
        if v:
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

    # ---------- 测试连接（多端点 + 真实 chat 探测）----------
    async def test_connection(self, cfg=None):
        cfg = cfg or load_config()
        endpoints = cfg.get("api_endpoints") or []
        if not endpoints:
            return False, "未配置任何 API 端点"

        results = []
        all_ok = True
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for idx, ep in enumerate(endpoints):
                if not isinstance(ep, dict):
                    results.append(f"#{idx+1}: 数据异常")
                    all_ok = False
                    continue
                if not ep.get("enabled", True):
                    results.append(f"#{idx+1}: 已禁用，跳过")
                    continue

                base = (ep.get("api_base") or "").rstrip("/")
                key = ep.get("api_key") or ""
                model = pick_model(ep)
                tag = f"#{idx+1} ({base or '空'} · {model or '未选模型'})"

                if not base or not key:
                    results.append(f"{tag} ❌ 缺少 api_base 或 api_key")
                    all_ok = False
                    continue

                m_ok, m_models = await fetch_models_from_api(
                    base, key, timeout=15)
                if m_ok:
                    model_hint = (" · 模型在列表" if model in m_models
                                  else " · ⚠ 模型不在 /models 列表")
                    results.append(
                        f"{tag} ✅ /models 通（{len(m_models)} 个{model_hint}）")
                else:
                    results.append(f"{tag} ⚠ /models 失败: {m_models}")

                ok, content = await _call_openai_chat(
                    session, ep, "回复一个字：好", cfg)
                if ok:
                    preview = (content or "").strip()[:20]
                    results.append(f"{tag} ✅ chat 通（{preview}）")
                else:
                    results.append(f"{tag} ❌ chat 失败: {content}")
                    all_ok = False
        return all_ok, "\n".join(results)

    def _get_ctx(self, room_id):
        with self._lock:
            ctx = self._contexts.get(room_id)
            if ctx is None:
                ctx = _RoomContext()
                self._contexts[room_id] = ctx
            return ctx

    # ============================================================
    # ★ [弹幕-10] 获取 live 对象（int/str 兼容）
    # ============================================================
    def _get_live(self, room_id):
        if not self._lives_getter:
            return None
        try:
            lives = self._lives_getter() or {}
        except Exception:
            return None
        for k in (room_id, str(room_id)):
            try:
                if k in lives and lives[k] is not None:
                    return lives[k]
            except Exception:
                continue
        try:
            rid_int = int(room_id)
            if rid_int in lives and lives[rid_int] is not None:
                return lives[rid_int]
        except Exception:
            pass
        return None

    # ============================================================
    # ★ [弹幕-10] 前 10 条弹幕（不足 10 条取全部）
    #   优先 BiliLive._recent_danmu（纯弹幕环形缓冲），
    #   回退到 ctx.chat_history（含触发消息）
    # ============================================================
    def _build_recent_danmu_text(self, room_id, n=RECENT_DANMU_LIMIT):
        live = self._get_live(room_id)
        if live is not None and hasattr(live, "get_recent_danmu"):
            try:
                items = live.get_recent_danmu(n)
                if items:
                    lines = [f"{it['uname']}: {it['text']}"
                             for it in items]
                    return "\n".join(lines), len(items)
            except Exception:
                pass
        # 回退到 ctx.chat_history
        ctx = self._get_ctx(room_id)
        if ctx.chat_history:
            items = list(ctx.chat_history)[-n:]
            lines = [f"{u}: {c}" for ts, u, c in items]
            return "\n".join(lines), len(items)
        return "(暂无)", 0

    # ---------- "人机"触发入队 ----------
    def _trigger_human_machine_reply(self, room_id, user, content, ctx):
        now = time.time()
        if now - ctx.hm_last_reply_ts < self.HM_REPLY_COOLDOWN:
            return
        ctx.hm_last_reply_ts = now
        try:
            self._loop.call_soon_threadsafe(
                self._queue.put_nowait,
                (room_id, "human_machine", f"{user}: {content}", now))
        except Exception as e:
            log_err(f"人机事件入队失败: {e}", room_id=room_id)

    # ---------- 消息入口 ----------
    def on_message(self, room_id, msg, style=None, color_info=None):
        if not self._enabled:
            return
        try:
            self._stats["total_events"] += 1
        except Exception:
            pass

        if msg:
            msg = msg.replace("\n", " ").replace("\r", " ")

        cfg = load_config()
        target_rooms = cfg.get("target_rooms", [])
        if target_rooms:
            try:
                if int(room_id) not in [int(r) for r in target_rooms]:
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
            m = _DANMU_RE.match(msg)
            if m:
                user = m.group(1).strip()
                content = m.group(2).strip()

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
                        log(f"检测到 人机: {user}: {content[:40]}",
                            "AI", show=False, room_id=room_id)
                        self._trigger_human_machine_reply(
                            room_id, user, content, ctx)
                        return
        elif kind == "gift":
            ctx.gift_history.append((now, msg))
        elif kind == "sc":
            ctx.sc_history.append((now, msg))

        trigger_only_on = cfg.get("trigger_only_on", ["danmu", "gift", "sc"])
        if kind not in trigger_only_on:
            return

        trigger_kw = cfg.get("trigger_keywords", [])
        if trigger_kw:
            matched = any(kw and kw in msg for kw in trigger_kw)
            if not matched:
                return

        if not ctx.last_danmu:
            return

        if not self._should_reply(ctx, cfg):
            self._stats["replies_skipped"] += 1
            return

        try:
            self._loop.call_soon_threadsafe(
                self._queue.put_nowait,
                (room_id, kind, msg, now))
        except Exception as e:
            log_err(f"AI 事件入队失败: {e}", room_id=room_id)

    def _should_reply(self, ctx, cfg):
        now = time.time()
        if now - ctx.last_reply_ts < cfg.get("min_interval", 60):
            return False
        hour_ago = now - 3600
        while ctx.hour_window and ctx.hour_window[0] < hour_ago:
            ctx.hour_window.popleft()
        if len(ctx.hour_window) >= cfg.get("max_per_hour", 20):
            return False
        if random.random() >= cfg.get("reply_probability", 0.3):
            return False
        return True

    # ---------- 后台 loop ----------
    def _run_loop(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._queue = asyncio.Queue()
        try:
            loop.set_exception_handler(self._silent_handler)
        except Exception:
            pass
        try:
            loop.run_until_complete(self._async_main())
        except Exception as e:
            log_err(f"AI 回复主循环异常: {e}")
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    @staticmethod
    def _silent_handler(loop, context):
        exc = context.get("exception")
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            ConnectionRefusedError, BrokenPipeError,
                            TimeoutError, OSError)):
            return
        msg = context.get("message", "")
        try:
            log_err(f"AI asyncio: {msg} ({exc!r})")
        except Exception:
            pass

    async def _async_main(self):
        try:
            await fetch_my_info(cfg=load_config())
        except Exception:
            pass

        consumer = asyncio.create_task(self._consumer())
        try:
            while not self._stop_event.is_set():
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    break
        finally:
            consumer.cancel()
            try:
                await consumer
            except (asyncio.CancelledError, Exception):
                pass

    async def _consumer(self):
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self._stop_event.is_set():
                try:
                    item = await asyncio.wait_for(
                        self._queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
                room_id, kind, msg, _ts = item
                cfg = load_config()
                try:
                    await self._process_one(session, room_id, kind,
                                             msg, cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log_err(f"AI 回复处理异常: {e}", room_id=room_id)

    # ---------- 跨 loop 安全发送（int/str key 兼容）----------
    async def _send_reply(self, room_id, ctx, reply):
        if not reply:
            return False

        if not self._lives_getter:
            log_err("AI 回复失败: lives_getter 未设置", room_id=room_id)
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
                f"AI 回复失败: 找不到 live 对象 "
                f"room_id={room_id!r}, lives_keys={keys!r}",
                room_id=room_id)
            self._stats["replies_failed"] += 1
            return False

        try:
            if hasattr(live, "is_live") and not live.is_live():
                log(f"当前未在直播中，跳过 AI 回复: {reply}",
                    "AI", show=False, room_id=room_id)
                return False
        except Exception:
            pass

        send_fn = getattr(live, "send_danmu", None)
        if not callable(send_fn):
            log_err("AI 回复失败: live 对象无 send_danmu 方法",
                    room_id=room_id)
            self._stats["replies_failed"] += 1
            return False

        try:
            live_loop = getattr(live, "loop", None)
            if (live_loop is not None
                    and live_loop is not self._loop
                    and live_loop.is_running()):
                fut = asyncio.run_coroutine_threadsafe(
                    send_fn(reply, priority=True), live_loop)
                try:
                    await asyncio.wait_for(
                        asyncio.shield(asyncio.wrap_future(fut)),
                        timeout=self.SEND_WAIT_TIMEOUT)
                except asyncio.TimeoutError:
                    log_err(
                        f"AI 弹幕排队超时（{self.SEND_WAIT_TIMEOUT:.0f}s）",
                        room_id=room_id)
                    self._stats["replies_failed"] += 1
                    return False
            else:
                await send_fn(reply, priority=True)

            now = time.time()
            ctx.last_reply_ts = now
            ctx.recent_replies.append(reply)
            ctx.hour_window.append(now)
            self._stats["replies_sent"] += 1
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_err(f"AI 回复发送失败: {e}", room_id=room_id)
            self._stats["replies_failed"] += 1
            return False

    # ---------- 单条处理 ----------
    async def _process_one(self, session, room_id, kind, msg, cfg):
        ctx = self._get_ctx(room_id)

        if kind == "human_machine":
            await self._handle_human_machine(
                session, room_id, ctx, msg, cfg)
            return

        try:
            await asyncio.sleep(random.uniform(2.0, 8.0))
        except asyncio.CancelledError:
            raise

        try:
            reply = await self._generate_reply(
                session, room_id, kind, msg, cfg)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_err(f"AI 生成异常: {e}", room_id=room_id)
            self._stats["replies_failed"] += 1
            return

        if not reply:
            log("AI 生成结果为空（所有端点均失败或返回空）",
                "AI", show=False, room_id=room_id)
            self._stats["replies_skipped"] += 1
            return

        max_chars = cfg.get("max_chars", 40)
        reply = _truncate(reply, max_chars)
        reply = _ensure_yiyi(reply, max_chars)
        if not reply:
            return
        if _looks_like_ai(reply):
            log(f"AI 回复疑似 AI 化，丢弃: {reply}", "AI", show=False)
            return
        if reply in ctx.recent_replies:
            log(f"AI 回复重复，丢弃: {reply}", "AI", show=False)
            return

        if await self._send_reply(room_id, ctx, reply):
            log(f"AI 回复已发送: {reply}", "AI")

    # ---------- "人机"反击（先 AI，后洗牌池兜底）----------
    async def _handle_human_machine(self, session, room_id, ctx, msg, cfg):
        try:
            await asyncio.sleep(random.uniform(1.0, 3.0))
        except asyncio.CancelledError:
            raise

        max_chars = cfg.get("max_chars", 40)

        reply = ""
        try:
            reply = await self._generate_reply(
                session, room_id, "human_machine", msg, cfg,
                hm_hint=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_err(f"人机 AI 生成失败: {e}", room_id=room_id)

        if reply:
            reply = _truncate(reply, max_chars)
            reply = _ensure_yiyi(reply, max_chars)
            if (reply
                    and not _looks_like_ai(reply)
                    and reply not in ctx.recent_replies):
                if await self._send_reply(room_id, ctx, reply):
                    log(f"[人机-AI] {reply}", "AI")
                    return

        reply = ""
        for _ in range(4):
            candidate = _HM_POOL.pick()
            candidate = _truncate(candidate, max_chars)
            if candidate and candidate not in ctx.recent_replies:
                reply = candidate
                break
        if not reply:
            reply = _truncate(_HUMAN_MACHINE_REPLIES[0], max_chars)

        if not reply:
            return
        if await self._send_reply(room_id, ctx, reply):
            log(f"[人机-模板] {reply}", "AI")

    # ============================================================
    # ★ 生成（多端点 failover + 端点日志 + 前 10 条弹幕）
    # ============================================================
    async def _generate_reply(self, session, room_id, kind,
                               trigger_msg, cfg, hm_hint=False):
        ctx = self._get_ctx(room_id)

        # ★ [弹幕-10] 前 10 条弹幕（不足 10 条取全部）
        chat_text, n_danmu = self._build_recent_danmu_text(
            room_id, self.RECENT_DANMU_LIMIT)
        danmu_header = (
            f"【最近 {n_danmu} 条弹幕】"
            f"（共 {n_danmu} 条，按时间正序，最新在最后；"
            f"最多取 {self.RECENT_DANMU_LIMIT} 条）")

        gift_lines = [g for ts, g in list(ctx.gift_history)[-5:]]
        gift_text = "\n".join(gift_lines) if gift_lines else "(暂无)"

        sc_lines = [s for ts, s in list(ctx.sc_history)[-3:]]
        sc_text = "\n".join(sc_lines) if sc_lines else "(暂无)"

        last_danmu = ""
        if ctx.last_danmu:
            _, u, c = ctx.last_danmu
            last_danmu = f"{u}: {c}"

        myinfo = await fetch_my_info(cfg=cfg)
        persona = build_persona(cfg, myinfo)
        max_chars = cfg.get("max_chars", 40)

        hm_block = ""
        if hm_hint:
            hm_block = (
                "★ 特殊情境：有观众说你是「人机」，在调侃你是 AI。\n"
                "请以依依的身份可爱地反驳：要有一点点小傲娇，"
                "但更多是软萌的俏皮话。"
                "例如「依依才不是人机啦qwq」「人机哪有依依这么会写代码哦」。\n"
                "不要长篇大论、不要分析、不要解释自己为什么不是 AI，"
                "越短越俏皮越好。\n")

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

请以「梦依依OVO（依依）」的口吻，针对上面的【重点分析的观众弹幕】发一条B站弹幕。要求：
1. 严格少于 {max_chars} 个中文字符（含标点、表情）
2. **软萌可爱为主，偶尔小傲娇**；爱用颜文字，例如
   qwq、awa、owo、>w<、UwU、(◍•ᴗ•◍)、(ฅ´ω`ฅ)、
   (๑•̀ㅂ•́)و✧、●ｖ●、(｡･ω･｡)、♡、✿、喵、嘿嘿、诶嘿
3. **如果弹幕在聊技术、电脑、代码、网络、游戏工具等话题：**
   - 用一句话俏皮地接住（「诶嘿这个依依会」「小意思啦」），
   - 想被夸就小小得意一下（「那当然」「依依可是班里的技术担当」），
   - 但**绝不卖弄、不解释原理、不长篇大论**
4. 不要提及自己是 AI、不要解释、不要分析
5. 不要重复最近的弹幕内容
6. **回复里必须出现「依依」二字**（如「依依觉得…」「依依来啦」「依依才不…」）
7. 如果实在没什么好回复的，输出空字符串
8. 只输出弹幕内容本身，不要任何前缀或说明

直接输出弹幕内容："""

        endpoints = get_active_endpoints(cfg)
        if not endpoints:
            log_err("AI 生成失败: 无可用端点")
            return ""

        total = len(endpoints)
        errors = []
        for idx, ep in enumerate(endpoints):
            ep_tag = _ep_tag(ep)
            # ★ [端点日志] 调用前标明端点
            log(f"AI 调用端点 #{idx+1}/{total}: {ep_tag} "
                f"（弹幕 {n_danmu} 条）",
                "AI", show=False, room_id=room_id)
            t0 = time.time()
            ok, content = await _call_openai_chat(
                session, ep, prompt, cfg)
            cost_ms = int((time.time() - t0) * 1000)
            if not ok:
                errors.append(f"#{idx+1}/{total} {ep_tag} {content}")
                # ★ [端点日志] 失败也标明端点
                log(f"AI 端点失败 #{idx+1}/{total}: {ep_tag} "
                    f"({cost_ms}ms) {content}",
                    "AI", show=False, room_id=room_id)
                continue

            content = (content or "").strip()
            content = re.sub(
                r"^(弹幕[:：]|回复[:：]|输出[:：])\s*", "", content)
            content = content.strip("\"''")
            content = content.strip()
            if content:
                # ★ [端点日志] 成功标明端点 + 耗时
                log(f"AI 端点成功 #{idx+1}/{total}: {ep_tag} "
                    f"({cost_ms}ms)",
                    "AI", show=False, room_id=room_id)
                return content
            errors.append(f"#{idx+1}/{total} {ep_tag} 返回空内容")
            log(f"AI 端点返回空 #{idx+1}/{total}: {ep_tag} "
                f"({cost_ms}ms)",
                "AI", show=False, room_id=room_id)

        if errors:
            log_err("所有 AI 端点均失败:\n" + "\n".join(errors))
        return ""


ai_reply_manager = AIReplyManager()