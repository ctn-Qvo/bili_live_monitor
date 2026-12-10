# -*- coding: utf-8 -*-
"""用户详情对话框

修复：
- 新增 _safe_int，避免 API 字段异常时 int() 崩溃导致整个面板空白。
- 所有渲染层的 int() 转换替换为 _safe_int，字段异常只跳过该字段，不中断渲染。
- _on_data 里状态判断加固：ro 为空但 room_info/room_init 有数据时不会误显示"无直播间"。
- _render_room 里 has_room 判断加固。
- _load_avatar_async 增加去重，同一 url 加载成功后不重复加载。
"""
import threading
import time
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

import avatar_cache
from logger import log_err

from .constants import (
    BG_ROOT, BG_PANEL, BG_HOVER, BORDER,
    FG_MAIN, FG_SUB, FG_DIM, ACCENT,
    WARN, DANGER, INFO, PURPLE,
    FONT_BODY, FONT_SMALL, FONT_TINY,
)
from .helpers import _http_get_json, _wbi_sign, safe_after, widget_alive


class UserDetailDialog:
    def __init__(self, parent, uid=0, room_id=0,
                 initial_name="", initial_face=""):
        self.parent = parent
        self.uid = int(uid or 0)
        self.room_id = int(room_id or 0)
        self.destroyed = False
        self._loaded_avatar_url = ""

        self.win = tk.Toplevel(parent)
        self.win.title(
            f"用户详情 · {initial_name or uid or room_id}")
        self.win.configure(bg=BG_ROOT)
        self.win.geometry("720x760")
        self.win.minsize(580, 520)
        try:
            self.win.transient(parent)
        except Exception:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self._close)

        head = tk.Frame(self.win, bg=BG_PANEL)
        head.pack(fill=tk.X)

        self.avatar_lbl = tk.Label(
            head, bg=BG_PANEL, width=72, height=72,
            text="", relief=tk.FLAT, bd=0)
        self.avatar_lbl.pack(side=tk.LEFT, padx=(16, 12), pady=12)

        info_col = tk.Frame(head, bg=BG_PANEL)
        info_col.pack(side=tk.LEFT, fill=tk.X, expand=True, pady=12)

        self.name_lbl = tk.Label(
            info_col, text=initial_name or "加载中...",
            fg=FG_MAIN, bg=BG_PANEL,
            font=("Microsoft YaHei UI", 14, "bold"), anchor=tk.W)
        self.name_lbl.pack(fill=tk.X, anchor=tk.W)

        self.uid_lbl = tk.Label(
            info_col,
            text=(f"UID {self.uid}" if self.uid else ""),
            fg=FG_SUB, bg=BG_PANEL, font=FONT_SMALL, anchor=tk.W)
        self.uid_lbl.pack(fill=tk.X, anchor=tk.W, pady=(2, 0))

        self.sign_lbl = tk.Label(
            info_col, text="", fg=FG_DIM, bg=BG_PANEL,
            font=FONT_TINY, anchor=tk.W, wraplength=460,
            justify=tk.LEFT)
        self.sign_lbl.pack(fill=tk.X, anchor=tk.W, pady=(4, 0))

        self.status_lbl = tk.Label(
            self.win, text="正在加载...",
            fg=ACCENT, bg=BG_ROOT, font=FONT_SMALL, anchor=tk.W)
        self.status_lbl.pack(fill=tk.X, padx=16, pady=(4, 4))

        self.nb = ttk.Notebook(self.win)
        self.nb.pack(fill=tk.BOTH, expand=True,
                     padx=12, pady=(0, 12))

        self.tab_overview = tk.Frame(self.nb, bg=BG_PANEL)
        self.nb.add(self.tab_overview, text="  概览  ")
        self.overview_text = self._make_text(self.tab_overview)

        self.tab_room = tk.Frame(self.nb, bg=BG_PANEL)
        self.nb.add(self.tab_room, text="  直播间  ")
        self.room_text = self._make_text(self.tab_room)

        if initial_face:
            self._load_avatar_async(initial_face)

        threading.Thread(target=self._fetch_worker, daemon=True,
                         name="user-detail-fetch").start()

    @staticmethod
    def _safe_int(v, default=0):
        """把任意值安全转为 int，失败返回 default。"""
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    def _make_text(self, parent):
        wrap = tk.Frame(parent, bg=BG_PANEL)
        wrap.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)
        t = tk.Text(wrap, bg=BG_PANEL, fg=FG_MAIN, font=FONT_BODY,
                    relief=tk.FLAT, bd=0, wrap=tk.WORD,
                    padx=12, pady=10, state=tk.DISABLED)
        t.grid(row=0, column=0, sticky="nsew")
        sb = tk.Scrollbar(
            wrap, orient=tk.VERTICAL, command=t.yview,
            bg=BG_PANEL, troughcolor=BG_PANEL,
            activebackground=BG_HOVER, bd=0,
            highlightthickness=0, width=8, relief=tk.FLAT)
        sb.grid(row=0, column=1, sticky="ns")
        t.configure(yscrollcommand=sb.set)
        t.tag_config("k", foreground=FG_SUB,
                     font=("Microsoft YaHei UI", 10, "bold"))
        t.tag_config("v", foreground=FG_MAIN)
        t.tag_config("v_hi", foreground=ACCENT,
                     font=("Microsoft YaHei UI", 10, "bold"))
        t.tag_config("v_warn", foreground=WARN)
        t.tag_config("v_danger", foreground=DANGER)
        t.tag_config("v_info", foreground=INFO)
        t.tag_config("sec", foreground=PURPLE,
                     font=("Microsoft YaHei UI", 10, "bold"))
        t.tag_config("dim", foreground=FG_DIM)
        return t

    def _safe_exists(self):
        try:
            return (not self.destroyed) and bool(
                self.win.winfo_exists())
        except Exception:
            return False

    def _set_status(self, text, color=FG_SUB):
        if not self._safe_exists():
            return
        try:
            self.status_lbl.config(text=text, fg=color)
        except Exception:
            pass

    def _close(self):
        self.destroyed = True
        try:
            self.win.destroy()
        except Exception:
            pass

    def _clear(self, widget):
        if not widget or not widget.winfo_exists():
            return False
        try:
            widget.configure(state=tk.NORMAL)
            widget.delete("1.0", tk.END)
            return True
        except Exception:
            return False

    def _finish(self, widget):
        if not widget or not widget.winfo_exists():
            return
        try:
            widget.configure(state=tk.DISABLED)
        except Exception:
            pass

    def _put(self, widget, key, value, tag="v"):
        try:
            widget.insert(tk.END, f"{key}: ", "k")
            widget.insert(tk.END, f"{value}\n", tag)
        except Exception:
            pass

    def _put_line(self, widget, text, tag="v"):
        try:
            widget.insert(tk.END, text + "\n", tag)
        except Exception:
            pass

    def _section(self, widget, title):
        try:
            widget.insert(tk.END,
                          f"\n──── {title} ────\n", "sec")
        except Exception:
            pass

    @staticmethod
    def _fmt_num(v):
        try:
            n = int(v or 0)
        except Exception:
            return str(v)
        if n >= 100000000:
            return f"{n/100000000:.2f}亿"
        if n >= 10000:
            return f"{n/10000:.2f}万"
        return str(n)

    def _fetch_worker(self):
        raw = {}
        err = None
        try:
            if self.uid <= 0 and self.room_id > 0:
                try:
                    d = _http_get_json(
                        "https://api.live.bilibili.com/room/v1/Room/"
                        "room_init",
                        params={"id": self.room_id})
                    if d.get("code") == 0:
                        init = d.get("data") or {}
                        raw["room_init"] = init
                        rr = self._safe_int(init.get("room_id"))
                        iu = self._safe_int(init.get("uid"))
                        if rr > 0:
                            self.room_id = rr
                        if iu > 0:
                            self.uid = iu
                except Exception:
                    pass

            if self.uid > 0:
                try:
                    d = _http_get_json(
                        "https://api.live.bilibili.com/room/v1/Room/"
                        "getRoomInfoOld", params={"mid": self.uid})
                    if d.get("code") == 0:
                        ro = d.get("data") or {}
                        raw["room_old"] = ro
                        if self._safe_int(
                                ro.get("roomStatus")) == 1:
                            rid = self._safe_int(ro.get("roomid"))
                            if rid > 0:
                                self.room_id = rid
                except Exception:
                    pass

            if self.room_id > 0:
                try:
                    d = _http_get_json(
                        "https://api.live.bilibili.com/xlive/web-room/"
                        "v1/index/getInfoByRoom",
                        params={"room_id": self.room_id})
                    if d.get("code") == 0:
                        raw["getInfoByRoom"] = d.get("data") or {}
                        anchor = (raw["getInfoByRoom"]
                                  .get("anchor_info") or {})
                        base = anchor.get("base_info") or {}
                        if self.uid <= 0 and base.get("uid"):
                            self.uid = self._safe_int(
                                base.get("uid"))
                except Exception:
                    pass

            if self.uid > 0:
                try:
                    signed = _wbi_sign({"mid": self.uid})
                    d = _http_get_json(
                        "https://api.bilibili.com/x/space/wbi/acc/info",
                        with_cookie=True,
                        referer=(f"https://space.bilibili.com/"
                                 f"{self.uid}"),
                        params=signed)
                    if d.get("code") == 0:
                        raw["acc_info"] = d.get("data") or {}
                except Exception:
                    pass

                try:
                    d = _http_get_json(
                        "https://api.bilibili.com/x/web-interface/card",
                        with_cookie=True,
                        referer=(f"https://space.bilibili.com/"
                                 f"{self.uid}"),
                        params={"mid": self.uid, "photo": "true"})
                    if d.get("code") == 0:
                        raw["card"] = d.get("data") or {}
                except Exception:
                    pass

                try:
                    d = _http_get_json(
                        "https://api.bilibili.com/x/relation/stat",
                        with_cookie=True,
                        params={"vmid": self.uid})
                    if d.get("code") == 0:
                        raw["relation"] = d.get("data") or {}
                except Exception:
                    pass

                try:
                    d = _http_get_json(
                        "https://api.bilibili.com/x/space/upstat",
                        with_cookie=True,
                        referer=(f"https://space.bilibili.com/"
                                 f"{self.uid}"),
                        params={"mid": self.uid})
                    if d.get("code") == 0:
                        raw["upstat"] = d.get("data") or {}
                except Exception:
                    pass
        except Exception as e:
            err = e

        if self.uid > 0:
            def _fix_uid():
                try:
                    self.uid_lbl.config(text=f"UID {self.uid}")
                except Exception:
                    pass
            safe_after(self.win, 0, _fix_uid)

        safe_after(self.win, 0, self._on_data, raw, err)

    def _on_data(self, raw, err):
        if not self._safe_exists():
            return
        if err:
            self._set_status(f"加载失败: {err}", DANGER)
            return
        if not raw:
            self._set_status("未获取到数据", WARN)
            return

        acc = raw.get("acc_info") or {}
        card = raw.get("card") or {}
        cc = card.get("card") or {}
        ro = raw.get("room_old") or {}

        name = (acc.get("name") or cc.get("name")
                or ((raw.get("getInfoByRoom") or {})
                    .get("anchor_info") or {})
                .get("base_info", {}).get("uname", ""))
        face = (acc.get("face") or cc.get("face")
                or ((raw.get("getInfoByRoom") or {})
                    .get("anchor_info") or {})
                .get("base_info", {}).get("face", ""))
        sign = acc.get("sign") or cc.get("sign", "")

        if name:
            try:
                self.name_lbl.config(text=name)
                self.win.title(f"用户详情 · {name}")
            except Exception:
                pass
        if face:
            self._load_avatar_async(face)
        if sign:
            try:
                self.sign_lbl.config(text=sign)
            except Exception:
                pass
        if self.uid:
            try:
                self.uid_lbl.config(text=f"UID {self.uid}")
            except Exception:
                pass

        self._render_overview(raw)
        self._render_room(raw)

        # 状态：ro 为空但 room_info/room_init 有数据也视为有直播间
        room_info_raw = (raw.get("getInfoByRoom") or {}).get(
            "room_info") or {}
        has_room = (
            self._safe_int(ro.get("roomStatus")) == 1
            or bool(raw.get("room_init"))
            or bool(room_info_raw)
        )
        ls_val = ro.get("liveStatus")
        if ls_val is None:
            ls_val = room_info_raw.get("live_status")
        rs = "有直播间" if has_room else "无直播间"
        ls = "直播中" if self._safe_int(ls_val) == 1 else "未开播"
        self._set_status(f"加载完成 · {rs} · {ls}", ACCENT)

    def _render_overview(self, raw):
        t = self.overview_text
        if not self._clear(t):
            return
        try:
            acc = raw.get("acc_info") or {}
            card = raw.get("card") or {}
            cc = card.get("card") or {}
            relation = raw.get("relation") or {}
            upstat = raw.get("upstat") or {}
            ro = raw.get("room_old") or {}

            self._section(t, "基础信息")
            name = acc.get("name") or cc.get("name", "")
            if name:
                self._put(t, "昵称", name, "v_hi")
            uid = acc.get("mid") or cc.get("mid") or self.uid
            if uid:
                self._put(t, "UID", str(uid))
            sex = acc.get("sex") or cc.get("sex", "")
            if sex:
                self._put(t, "性别", sex)
            level = acc.get("level")
            if level is None and cc.get("level_info"):
                level = (cc.get("level_info") or {}).get(
                    "current_level", 0)
            level_n = self._safe_int(level)
            if level_n > 0:
                self._put(t, "等级", f"Lv{level_n}")
            sign = acc.get("sign") or cc.get("sign", "")
            if sign:
                self._put(t, "签名", sign)
            birthday = acc.get("birthday", "")
            if birthday:
                self._put(t, "生日", birthday)
            school = acc.get("school") or {}
            if school.get("name"):
                self._put(t, "就读学校", school.get("name"))

            official = acc.get("official") or cc.get("Official") or {}
            ov = self._safe_int(official.get("type", -1), -1)
            if ov in (0, 1):
                title = official.get("title") or official.get(
                    "desc") or ""
                role = "机构认证" if ov == 1 else "UP主认证"
                self._put(t, "认证", f"[{role}] {title}", "v_hi")

            vip = acc.get("vip") or cc.get("vip") or {}
            vs = self._safe_int(
                vip.get("status", vip.get("vipStatus", 0)))
            if vs:
                label = vip.get("label") or {}
                vt = label.get("text")
                if not vt:
                    v = self._safe_int(
                        vip.get("type", vip.get("vipType", 0)))
                    vt = {1: "月度大会员",
                          2: "年度大会员"}.get(v, "大会员")
                due = self._safe_int(vip.get("due_date", 0))
                if due > 0:
                    try:
                        ds = time.strftime(
                            "%Y-%m-%d",
                            time.localtime(due / 1000.0))
                        self._put(t, "会员",
                                  f"{vt}（到期 {ds}）", "v_warn")
                    except Exception:
                        self._put(t, "会员", vt, "v_warn")
                else:
                    self._put(t, "会员", vt, "v_warn")

            if self._safe_int(acc.get("is_senior_member", 0)):
                self._put(t, "硬核会员", "是", "v_hi")
            if self._safe_int(acc.get("silence", 0)):
                self._put(t, "账号状态", "已被封禁", "v_danger")

            sysn = acc.get("sys_notice") or {}
            if sysn.get("content"):
                self._put(t, "系统通知",
                          sysn.get("content"), "v_danger")

            self._section(t, "粉丝与关注")
            fans = (relation.get("follower")
                    or card.get("follower")
                    or cc.get("fans") or 0)
            if fans:
                self._put(t, "粉丝数", self._fmt_num(fans),
                          "v_hi")
            following = (relation.get("following")
                         or cc.get("attention") or 0)
            if following:
                self._put(t, "关注数", self._fmt_num(following))

            av = (upstat.get("archive") or {}).get("view", 0)
            likes = upstat.get("likes", 0)
            ac = card.get("archive_count", 0)
            if av or likes or ac:
                self._section(t, "视频数据")
                if av:
                    self._put(t, "视频总播放",
                              self._fmt_num(av))
                if likes:
                    self._put(t, "获赞总数",
                              self._fmt_num(likes))
                if ac:
                    self._put(t, "投稿数", str(ac))

            coins = acc.get("coins")
            if coins is None:
                coins = cc.get("coins")
            coins_n = self._safe_int(coins)
            if coins_n > 0:
                self._put(t, "硬币", str(coins_n))

            fm = acc.get("fans_medal") or {}
            medal = fm.get("medal") or {}
            if medal.get("medal_name"):
                self._section(t, "佩戴勋章")
                self._put(
                    t, "勋章",
                    f"{medal.get('medal_name')} "
                    f"Lv{self._safe_int(medal.get('level'))}",
                    "v_hi")
                im = self._safe_int(medal.get("intimacy", 0))
                nxt = self._safe_int(
                    medal.get("next_intimacy", 0))
                if nxt:
                    self._put(t, "亲密度", f"{im} / {nxt}")
                else:
                    self._put(t, "亲密度", str(im))

            if ro and self._safe_int(
                    ro.get("roomStatus")) == 1:
                self._section(t, "直播间摘要")
                self._put(
                    t, "直播间",
                    f"有房间（{ro.get('roomid', '')}）", "v_hi")
                ls = self._safe_int(ro.get("liveStatus"))
                self._put(
                    t, "当前状态",
                    "直播中" if ls == 1 else "未开播",
                    "v_warn" if ls == 1 else "v")
                if ro.get("title"):
                    self._put(t, "标题", ro.get("title"))

            if t.index("end-1c") == "1.0":
                t.insert(tk.END, "无用户信息", "dim")
            self._finish(t)
        except Exception as e:
            log_err(f"渲染概览失败: {e}")
            self._finish(t)

    def _render_room(self, raw):
        t = self.room_text
        if not self._clear(t):
            return
        try:
            ro = raw.get("room_old") or {}
            ri = raw.get("room_init") or {}
            detail = raw.get("getInfoByRoom") or {}
            room_info = detail.get("room_info") or {}
            anchor = detail.get("anchor_info") or {}
            base_info = anchor.get("base_info") or {}
            live_info = anchor.get("live_info") or {}
            rel_info = anchor.get("relation_info") or {}
            medal_info = anchor.get("medal_info") or {}

            # 三个来源任一有数据都视为有直播间
            has_room = (
                self._safe_int(ro.get("roomStatus")) == 1
                or bool(room_info)
                or bool(ri)
            )
            if not has_room:
                self._put_line(t, "该用户没有直播间", "dim")
                self._finish(t)
                return

            tags = []
            if ri.get("encrypted"):
                tags.append("[密码保护]")
            if ri.get("is_locked"):
                tags.append("[房间已锁定]")
            if ri.get("is_hidden"):
                tags.append("[房间已隐藏]")
            sp = self._safe_int(ri.get("special_type", 0))
            if sp == 1:
                tags.append("[付费直播]")
            elif sp == 2:
                tags.append("[拜年纪]")
            if tags:
                self._put_line(t, "  ".join(tags), "v_warn")

            self._section(t, "直播间信息")
            rid = (room_info.get("room_id")
                   or ri.get("room_id")
                   or ro.get("roomid") or self.room_id)
            if rid:
                self._put(t, "房间号", str(rid))
            if room_info.get("short_id"):
                self._put(t, "短号",
                          str(room_info.get("short_id")))
            title = (room_info.get("title")
                     or ro.get("title", ""))
            if title:
                self._put(t, "标题", title, "v_hi")
            pa = room_info.get("parent_area_name", "")
            area = room_info.get("area_name", "")
            if pa or area:
                self._put(t, "分区", f"{pa} / {area}")
            ls = (ro.get("liveStatus") if ro
                  else room_info.get("live_status"))
            if ls is not None:
                ls_n = self._safe_int(ls)
                self._put(
                    t, "直播状态",
                    "直播中" if ls_n == 1 else "未开播",
                    "v_warn" if ls_n == 1 else "v")
            online = (room_info.get("online")
                      or ro.get("online") or 0)
            if online:
                self._put(t, "在线人数",
                          self._fmt_num(online), "v_hi")
            if room_info.get("tags"):
                self._put(t, "标签", room_info.get("tags"))

            if base_info or anchor:
                self._section(t, "主播信息")
                uname = base_info.get("uname", "")
                if uname:
                    self._put(t, "主播", uname, "v_hi")
                auid = (base_info.get("uid", 0)
                        or ri.get("uid", 0))
                if auid:
                    self._put(t, "主播 UID", str(auid))
                gender = {0: "保密", 1: "男", 2: "女"}.get(
                    self._safe_int(base_info.get("gender", 0)),
                    "未知")
                self._put(t, "性别", gender)
                if base_info.get("sign"):
                    self._put(t, "主播签名",
                              base_info.get("sign"))

            if rel_info:
                if rel_info.get("attention") is not None:
                    self._put(
                        t, "主播关注数",
                        self._fmt_num(
                            rel_info.get("attention", 0)))
                if rel_info.get("fans") is not None:
                    self._put(
                        t, "主播粉丝数",
                        self._fmt_num(rel_info.get("fans", 0)),
                        "v_hi")

            if live_info:
                lv = self._safe_int(
                    live_info.get("live_status", 0))
                if lv == 1:
                    st = self._safe_int(
                        live_info.get("live_start_time", 0))
                    if st > 0:
                        try:
                            self._put(
                                t, "开播时间",
                                time.strftime(
                                    "%Y-%m-%d %H:%M:%S",
                                    time.localtime(st)))
                        except Exception:
                            pass

            if medal_info:
                if medal_info.get("medal_name"):
                    self._put(t, "粉丝牌",
                              medal_info.get("medal_name", ""))
                if medal_info.get("guard_num") is not None:
                    self._put(
                        t, "舰长数",
                        self._fmt_num(
                            medal_info.get("guard_num", 0)),
                        "v_hi")

            url = ro.get("url", "")
            if url:
                self._section(t, "链接")
                self._put_line(t, url, "v_info")
            self._finish(t)
        except Exception as e:
            log_err(f"渲染直播间失败: {e}")
            self._finish(t)

    def _load_avatar_async(self, url):
        if not url:
            return
        if url.startswith("http://"):
            url = "https://" + url[7:]
        if self._loaded_avatar_url == url:
            return

        def _do():
            try:
                img = avatar_cache.load_image(url)
                if img is None:
                    return
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
                resized = img.resize((72, 72), Image.LANCZOS)

                def _apply():
                    if not self._safe_exists():
                        return
                    try:
                        photo = ImageTk.PhotoImage(
                            resized, master=self.win)
                        self.avatar_lbl.config(
                            image=photo, text="")
                        self.avatar_lbl.image = photo
                        self._loaded_avatar_url = url
                    except Exception:
                        pass
                safe_after(self.win, 0, _apply)
            except Exception:
                pass

        threading.Thread(target=_do, daemon=True).start()