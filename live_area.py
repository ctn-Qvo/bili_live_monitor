# -*- coding: utf-8 -*-
"""B 站直播分区管理器（含磁盘缓存兜底）

改动（本版）：
- 新增磁盘缓存：成功拉取后保存到 rooms/live_area_cache.json；
  网络失败且内存无数据时自动从磁盘恢复，避免 UI 长期停在"加载中…"。
- fetch 网络失败但内存已有数据时返回 True（用旧数据），不触发 UI 重试链。
- 新增 preload()：同步从磁盘加载缓存，UI 启动可秒显示，再后台异步刷新。
- 网络请求移到锁外，避免阻塞 get_full_path / find_area_id 等查询。
- 原子写盘（先写 tmp 再 os.replace），避免半写坏文件。
- loaded 属性改为检查 _id_to_info，比 _parent_areas 更准确。
"""
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

AREA_LIST_API = "https://api.live.bilibili.com/room/v1/Area/getList"
REFERER = "https://live.bilibili.com/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 内存缓存有效期（秒）
CACHE_TTL = 86400

# 磁盘缓存路径与格式版本
try:
    _PROJECT_ROOT = Path(__file__).resolve().parent
except Exception:
    _PROJECT_ROOT = Path.cwd()
_CACHE_FILE = _PROJECT_ROOT / "rooms" / "live_area_cache.json"
_CACHE_VERSION = 1


class LiveAreaManager:
    """B 站直播分区管理器，负责拉取、缓存和查询分区信息。

    关键行为：
    - 网络成功：刷新内存 + 写磁盘，返回 True。
    - 网络失败但内存有数据：保留旧数据，返回 True（用旧数据），记录 last_error。
    - 网络失败且内存无数据：尝试从磁盘恢复，成功返回 True，否则返回 False。
    - preload()：同步从磁盘恢复，可在 UI 启动时立即调用。
    - 所有 area_id 统一为 str 存储，兼容 int 查询。
    - 线程安全（RLock）；网络请求在锁外进行，不阻塞查询。
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._parent_areas = []
        self._sub_areas = {}          # {str(parent_id): [info, ...]}
        self._name_to_id = {}         # {child_name: child_id}
        self._name_to_ids = {}        # {child_name: [child_id, ...]}
        self._id_to_info = {}         # {str(child_id): info}
        self._last_fetch = 0.0
        self._last_error = ""
        self._source = "none"         # none / remote / disk
        self._fetching = False

    # ------------------------------------------------------------------
    # 拉取
    # ------------------------------------------------------------------
    def fetch(self, force=False):
        """拉取分区列表并建立索引。force=True 时忽略内存缓存强制刷新。

        返回 True/False。语义：
        - 网络成功：True（数据已刷新）
        - 网络失败但内存有旧数据：True（沿用旧数据），last_error 记录失败原因
        - 网络失败且内存为空：尝试磁盘，成功 True，否则 False
        """
        with self._lock:
            now = time.time()
            if (not force and self._parent_areas
                    and (now - self._last_fetch) < CACHE_TTL):
                return True
            # 已有请求在跑，避免并发重复拉取
            if self._fetching:
                return bool(self._id_to_info)
            self._fetching = True

        # 锁外做网络请求，避免阻塞查询
        try:
            ok, raw_list, err = self._fetch_remote()
        finally:
            with self._lock:
                self._fetching = False

        with self._lock:
            now = time.time()
            if ok:
                try:
                    parsed = self._parse(raw_list)
                except Exception as exc:
                    parsed = None
                    err = f"解析异常: {type(exc).__name__}: {exc}"

                if parsed and parsed["id_to_info"]:
                    self._apply_parsed(parsed)
                    self._last_fetch = now
                    self._last_error = ""
                    self._source = "remote"
                    self._save_to_disk(raw_list)
                    return True

                if parsed is not None:
                    err = "解析后无有效子分区"

            # 网络失败兜底
            self._last_error = err or "未知错误"

            # 兜底 1：内存旧数据
            if self._parent_areas:
                return True

            # 兜底 2：磁盘缓存
            if self._load_from_disk_unlocked():
                return True

            return False

    def _fetch_remote(self):
        """返回 (ok, raw_list, err)。不修改 self。"""
        try:
            req = urllib.request.Request(AREA_LIST_API, headers={
                "User-Agent": UA,
                "Referer": REFERER,
            })
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
        except Exception as exc:
            return False, None, f"请求异常: {type(exc).__name__}: {exc}"

        if not isinstance(data, dict) or data.get("code") != 0:
            code = data.get("code") if isinstance(data, dict) else "?"
            return False, None, f"接口返回异常: code={code}"

        raw_list = data.get("data")
        if not isinstance(raw_list, list) or not raw_list:
            return False, None, "接口 data 为空或格式错误"

        return True, raw_list, ""

    def _apply_parsed(self, parsed):
        """原子替换内存索引。"""
        self._parent_areas = parsed["parent_areas"]
        self._sub_areas = parsed["sub_areas"]
        self._name_to_id = parsed["name_to_id"]
        self._name_to_ids = parsed["name_to_ids"]
        self._id_to_info = parsed["id_to_info"]

    def _parse(self, data):
        """只构建临时结构，不修改 self。"""
        parent_areas = []
        sub_areas = {}
        name_to_id = {}
        name_to_ids = {}
        id_to_info = {}

        for parent in data:
            if not isinstance(parent, dict):
                continue
            pid_raw = parent.get("id")
            if pid_raw is None:
                continue
            pid = str(pid_raw).strip()
            if not pid:
                continue
            pname = str(parent.get("name") or "").strip()

            children = parent.get("list") or []
            if not isinstance(children, list):
                children = []

            sub_list = []
            for child in children:
                if not isinstance(child, dict):
                    continue
                cid_raw = child.get("id")
                if cid_raw is None:
                    continue
                cid = str(cid_raw).strip()
                if not cid:
                    continue
                cname = str(child.get("name") or "").strip()

                info = {
                    "id": cid,
                    "parent_id": pid,
                    "parent_name": pname,
                    "name": cname,
                    "pic": child.get("pic", "") or "",
                    "hot_status": child.get("hot_status", 0) or 0,
                }
                sub_list.append(info)
                if cid not in id_to_info or (
                    not id_to_info[cid].get("name") and cname
                ):
                    id_to_info[cid] = info
                if cname:
                    name_to_id.setdefault(cname, cid)
                    name_to_ids.setdefault(cname, []).append(cid)

            parent_areas.append({
                "id": pid,
                "name": pname,
                "sub_areas": sub_list,
            })
            sub_areas[pid] = sub_list

        return {
            "parent_areas": parent_areas,
            "sub_areas": sub_areas,
            "name_to_id": name_to_id,
            "name_to_ids": name_to_ids,
            "id_to_info": id_to_info,
        }

    # ------------------------------------------------------------------
    # 磁盘缓存
    # ------------------------------------------------------------------
    def _save_to_disk(self, raw_list):
        """原子写入磁盘缓存；失败只记录日志，不影响主流程。"""
        try:
            _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _CACHE_FILE.with_suffix(".tmp")
            payload = {
                "version": _CACHE_VERSION,
                "fetched_at": time.time(),
                "raw": raw_list,
            }
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, _CACHE_FILE)
        except Exception:
            # 磁盘写入失败不影响内存数据可用性
            pass

    def _load_from_disk_unlocked(self):
        """从磁盘恢复索引。调用方需持锁。成功返回 True。"""
        try:
            if not _CACHE_FILE.exists():
                return False
            data = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            if data.get("version") != _CACHE_VERSION:
                return False
            raw_list = data.get("raw")
            if not isinstance(raw_list, list) or not raw_list:
                return False
            parsed = self._parse(raw_list)
            if not parsed["id_to_info"]:
                return False
            self._apply_parsed(parsed)
            try:
                self._last_fetch = float(data.get("fetched_at") or 0.0)
            except Exception:
                self._last_fetch = 0.0
            self._last_error = (
                f"{self._last_error or '网络不可用'}；使用磁盘缓存"
            )
            self._source = "disk"
            return True
        except Exception:
            return False

    def preload(self):
        """同步从磁盘加载缓存（不含网络）。

        用途：UI 启动时立即调用，可以在窗口出现的一瞬间显示分区，
        再让 fetch 在后台异步刷新，做到"秒显示 + 后台更新"。
        已有内存数据时直接返回 True。
        """
        with self._lock:
            if self._id_to_info:
                return True
            return self._load_from_disk_unlocked()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def get_parent_names(self):
        with self._lock:
            return [p["name"] for p in self._parent_areas if p["name"]]

    def get_sub_names(self, parent_name):
        if not parent_name:
            return []
        with self._lock:
            for p in self._parent_areas:
                if p["name"] == parent_name:
                    return [s["name"] for s in p["sub_areas"] if s["name"]]
            return []

    def get_sub_names_by_id(self, parent_id):
        if parent_id is None:
            return []
        key = str(parent_id).strip()
        with self._lock:
            subs = self._sub_areas.get(key, [])
            return [s["name"] for s in subs if s["name"]]

    def find_area_id(self, name, parent_name=None):
        """通过子分区名查找 area_id。

        - 忽略首尾空白与大小写。
        - 传入 parent_name 时只在该父分区下查找，避免同名歧义。
        失败返回 None。
        """
        if not name:
            return None
        target = str(name).strip()
        if not target:
            return None

        with self._lock:
            # 1) 精确命中，且可按父分区限定
            if parent_name:
                for p in self._parent_areas:
                    if p["name"] != parent_name:
                        continue
                    for s in p["sub_areas"]:
                        if s["name"] == target:
                            return s["id"]
                # 父分区未命中精确，继续走大小写回退
                for p in self._parent_areas:
                    if p["name"] != parent_name:
                        continue
                    for s in p["sub_areas"]:
                        if s["name"].lower() == target.lower():
                            return s["id"]
                return None

            # 2) 全局精确
            if target in self._name_to_id:
                return self._name_to_id[target]

            # 3) 全局大小写回退
            lower = target.lower()
            for k, v in self._name_to_id.items():
                if k.lower() == lower:
                    return v

            # 4) 父分区拼接 "父/子" 再试
            if "/" in target:
                pn, _, cn = target.partition("/")
                return self.find_area_id(cn.strip(), pn.strip())

            return None

    def get_area_info(self, area_id):
        """通过 area_id 获取分区详情，兼容 int/str。"""
        if area_id is None:
            return None
        key = str(area_id).strip()
        if not key:
            return None
        with self._lock:
            return self._id_to_info.get(key)

    def get_area_name(self, area_id):
        info = self.get_area_info(area_id)
        if info and info.get("name"):
            return info["name"]
        return str(area_id)

    def get_full_path(self, area_id):
        """返回 '父分区 / 子分区' 的完整路径。

        映射缺失时回退为 area_id 字符串，绝不返回空串。
        """
        info = self.get_area_info(area_id)
        if not info:
            return str(area_id)
        pname = (info.get("parent_name") or "").strip()
        cname = (info.get("name") or "").strip()
        if pname and cname:
            return f"{pname} / {cname}"
        if cname:
            return cname
        if pname:
            return pname
        return str(area_id)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def loaded(self):
        with self._lock:
            return bool(self._id_to_info)

    @property
    def parent_areas(self):
        with self._lock:
            return list(self._parent_areas)

    @property
    def last_error(self):
        with self._lock:
            return self._last_error

    @property
    def source(self):
        """当前数据来源：none / remote / disk。"""
        with self._lock:
            return self._source

    @property
    def area_count(self):
        with self._lock:
            return len(self._id_to_info)