# -*- coding: utf-8 -*-
"""登录对话框（含风控二次验证）

2026-11-26 修复：
    - 风控短信通过后，不再用 tmp_token 去 exchange_cookie；
      现在 auth.risk_submit_sms 内部会自动用 tel/verify 返回的 data.code
      调 exchange_cookie 拿到 SESSDATA，并只返回「本次下发的」cookie。
    - 弹窗兜底逻辑改为调用 exchange_cookie_sync()（内部复用 state 里的 verify code），
      避免因旧 SESSDATA 误判成功。
"""
import asyncio
import json
import re
import threading
import urllib.parse
import webbrowser

import tkinter as tk
from tkinter import ttk

import qrcode
from PIL import Image, ImageTk

import account
import auth
from logger import log, log_err

from .constants import (
    BG_MAIN, BG_PANEL, BG_INPUT, BG_BORDER,
    FG_MAIN, FG_SUB, ACCENT,
    BTN_PRIMARY, BTN_PRIMARY_HOVER,
    BTN_DANGER, BTN_NEUTRAL, BTN_NEUTRAL_HOVER,
    BTN_INFO, BTN_INFO_HOVER, BTN_WARN,
    RISK_WARN, RISK_OK, RISK_ERR,
    FONT_TITLE, FONT_HEAD, FONT_BODY, FONT_SMALL,
    FONT_BTN, FONT_MONO,
    _LAST_COOKIE_READ_ERROR,
)
from .ttk_style import (
    _center, _ensure_dialog_style,
    _install_combobox_listbox_style,
)
from .safe_mixin import _SafeToplevelMixin
from .country import _build_cid_values
from .cookie_reader import _read_browser_cookies_for_bilibili

try:
    from auth import (
        login_bridge, do_password_login,
        api_sms_send, api_sms_login,
    )
except Exception:
    login_bridge = None
    do_password_login = None
    api_sms_send = None
    api_sms_login = None


class LoginDialog(_SafeToplevelMixin):
    def __init__(self, parent, on_saved):
        self.on_saved = on_saved
        self.destroyed = False
        self.qr_polling = False
        self.qr_photo = None

        self._sms_captcha_key = ""
        self._sms_phone = ""
        self._sms_cid_value = "86"
        self._sms_cd_timer = None
        self._sms_cd_left = 0

        # 风控流程 ID：每次开始新流程 / 用户取消都自增。
        # 旧流程里挂起的回调（浏览器极验完成、等待超时）发现 ID
        # 不一致就直接丢弃，避免“取消了又冒出一个新弹窗”。
        self._risk_flow_id = 0

        self._cid_values = None
        self._cid_map = None
        self._cid_default = None

        self.win = tk.Toplevel(parent)
        self.win.title("登录 Bilibili")
        self.win.configure(bg=BG_MAIN)
        self.win.transient(parent)
        try:
            sh = self.win.winfo_screenheight()
            wh = min(720, max(520, sh - 120))
        except Exception:
            wh = 640
        _center(self.win, 700, wh)

        self._bottom_holder = tk.Frame(self.win, bg=BG_MAIN)
        self._bottom_holder.pack(side=tk.BOTTOM, fill=tk.X)

        header = tk.Frame(self.win, bg=BG_MAIN)
        header.pack(fill=tk.X, padx=24, pady=(20, 6))
        tk.Label(header, text="登录 Bilibili", fg=ACCENT, bg=BG_MAIN,
                 font=FONT_TITLE).pack(anchor=tk.W)
        tk.Label(header, text="四种登录方式任选其一",
                 fg=FG_SUB, bg=BG_MAIN, font=FONT_SMALL).pack(
            anchor=tk.W, pady=(2, 0))

        _ensure_dialog_style()
        _install_combobox_listbox_style(self.win)

        self.nb = ttk.Notebook(self.win, style="Dialog.TNotebook")
        self.nb.pack(fill=tk.BOTH, expand=True, padx=20, pady=8)

        self._build_qr_tab()
        self._build_password_tab()
        self._build_sms_tab()
        self._build_cookie_tab()

        bottom = tk.Frame(self._bottom_holder, bg=BG_MAIN)
        bottom.pack(fill=tk.X, padx=20, pady=(4, 18))
        tk.Button(bottom, text="关闭", command=self._close,
                  bg=BTN_NEUTRAL, fg="#ffffff",
                  activebackground=BTN_NEUTRAL_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, padx=24, pady=6,
                  cursor="hand2", bd=0).pack(side=tk.RIGHT)

        self.win.protocol("WM_DELETE_WINDOW", self._close)
        self._safe_after(300, self._qr_refresh)

    # ---------- 工具 ----------
    def _safe_config(self, widget, **kwargs):
        if self.destroyed:
            return
        try:
            if widget.winfo_exists():
                widget.config(**kwargs)
        except Exception:
            pass

    def _set_status(self, widget, text, color):
        if self.destroyed:
            return

        def _apply():
            self._safe_config(widget, text=text, fg=color)
        self._safe_after(0, _apply)

    def _set_url_label(self, label, url):
        if self.destroyed:
            return

        def _apply():
            try:
                if not label.winfo_exists():
                    return
                label.config(text=f"{url}   （点击复制）")

                def _copy(_e=None):
                    if self.destroyed:
                        return
                    try:
                        self.win.clipboard_clear()
                        self.win.clipboard_append(url)
                        self._set_status(
                            label, "已复制到剪贴板", ACCENT)
                    except Exception:
                        pass
                label.bind("<Button-1>", _copy)
            except Exception:
                pass
        self._safe_after(0, _apply)

    def _ensure_cid_values(self):
        if self._cid_values is not None:
            return
        try:
            values, default_text, code_map = _build_cid_values("86")
            self._cid_values = values
            self._cid_map = code_map
            self._cid_default = default_text
        except Exception as e:
            log(f"加载区号列表失败: {e}", "AUTH", show=False)
            self._cid_values = ["+86  中国大陆"]
            self._cid_map = {"+86  中国大陆": "86"}
            self._cid_default = "+86  中国大陆"

    def _get_cid_value(self):
        try:
            txt = self.sms_cid.get().strip()
        except Exception:
            return "86"
        if self._cid_map and txt in self._cid_map:
            return self._cid_map[txt]
        m = re.match(r"^\+?(\d+)", txt)
        return m.group(1) if m else "86"

    def _close(self):
        self.destroyed = True
        self.qr_polling = False
        self._risk_flow_id += 1
        try:
            # 兜底：万一还有弹窗攥着 grab，主窗口会整体点不动
            g = self.win.grab_current()
            if g is not None:
                g.grab_release()
        except Exception:
            pass
        if self._sms_cd_timer:
            try:
                self.win.after_cancel(self._sms_cd_timer)
            except Exception:
                pass
            self._sms_cd_timer = None
        try:
            self.win.destroy()
        except Exception:
            pass

    # ---------- 扫码 ----------
    def _build_qr_tab(self):
        tab = tk.Frame(self.nb, bg=BG_PANEL)
        self.nb.add(tab, text=" 扫码登录 ")

        tk.Label(tab, text="使用 B 站手机 APP 扫描二维码",
                 fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_HEAD).pack(pady=(18, 10))

        qr_frame = tk.Frame(tab, bg="#ffffff",
                            width=260, height=260)
        qr_frame.pack(pady=6)
        qr_frame.pack_propagate(False)
        self.qr_label = tk.Label(qr_frame, bg="#ffffff",
                                 text="二维码加载中...",
                                 fg="#7f8c8d", font=FONT_BODY)
        self.qr_label.pack(fill=tk.BOTH, expand=True)

        self.qr_status = tk.Label(tab, text="正在获取二维码...",
                                  fg=ACCENT, bg=BG_PANEL,
                                  font=FONT_BODY)
        self.qr_status.pack(pady=8)

        tk.Button(tab, text="刷新二维码",
                  command=self._qr_refresh,
                  bg=BTN_INFO, fg="#ffffff",
                  activebackground=BTN_INFO_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT, padx=20, pady=6,
                  cursor="hand2", bd=0).pack(pady=6)

    def _qr_refresh(self):
        if self.destroyed:
            return
        self.qr_polling = False
        self._safe_config(self.qr_status,
                          text="正在获取二维码...", fg=ACCENT)
        threading.Thread(target=self._qr_worker,
                         daemon=True).start()

    def _qr_worker(self):
        loop = asyncio.new_event_loop()
        try:
            data = loop.run_until_complete(
                auth.api_qrcode_generate())
            if self.destroyed:
                return
            if data.get("code") != 0:
                self._set_status(
                    self.qr_status,
                    f"获取失败: {data.get('message')}",
                    BTN_DANGER)
                return
            url = data["data"]["url"]
            key = data["data"]["qrcode_key"]
            log("已获取登录二维码", "AUTH")
            img = qrcode.make(url).resize((240, 240))
            self._safe_after(0, self._qr_show, img)
            self.qr_polling = True
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._qr_poll(key))
        except Exception:
            pass
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def _qr_show(self, img):
        if self.destroyed:
            return
        try:
            if not self.qr_label.winfo_exists():
                return
            photo = ImageTk.PhotoImage(img, master=self.win)
            self.qr_photo = photo
            self.qr_label.config(image=photo, text="")
            self._set_status(self.qr_status,
                             "请使用手机 APP 扫码", ACCENT)
        except Exception as e:
            self._set_status(self.qr_status,
                             f"渲染失败: {e}", BTN_DANGER)

    async def _qr_poll(self, key):
        last = ""
        while self.qr_polling and not self.destroyed:
            try:
                data, ck = await auth.api_qrcode_poll(key)
                code = (data.get("data") or {}).get("code")
                if code == 0:
                    final = self._parse_qr_url(
                        data["data"].get("url", "")) or ck
                    self.qr_polling = False
                    log("扫码确认成功", "AUTH")
                    self._safe_after(0, self._login_success,
                                     final, "扫码登录")
                    return
                elif code == 86038:
                    self._set_status(self.qr_status,
                                     "二维码已失效，请刷新",
                                     BTN_DANGER)
                    self.qr_polling = False
                    return
                elif code == 86090:
                    if last != "scanned":
                        self._set_status(self.qr_status,
                                         "已扫码，请在手机确认",
                                         BTN_WARN)
                        log("用户已扫码，等待手机确认", "AUTH")
                        last = "scanned"
            except Exception:
                pass
            await asyncio.sleep(2)

    def _parse_qr_url(self, url):
        if not url:
            return {}
        try:
            q = urllib.parse.urlparse(url).query
            p = urllib.parse.parse_qs(q)
            return {k: p[k][0] for k in
                    ("DedeUserID", "DedeUserID__ckMd5",
                     "SESSDATA", "bili_jct")
                    if k in p and p[k]}
        except Exception:
            return {}

    # ---------- 密码 ----------
    def _build_password_tab(self):
        tab = tk.Frame(self.nb, bg=BG_PANEL)
        self.nb.add(tab, text=" 密码登录 ")

        tk.Label(tab, text="输入 B 站账号密码，浏览器完成人机验证",
                 fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_HEAD).pack(pady=(18, 4))
        tk.Label(tab, text="账号支持：用户名 / 手机号 / 邮箱",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL).pack()

        tk.Label(tab, text="用户名或手机号",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=40, pady=(20, 4))
        user_wrap = tk.Frame(tab, bg=BG_INPUT,
                             highlightthickness=1,
                             highlightbackground=BG_BORDER)
        user_wrap.pack(fill=tk.X, padx=40)
        self.pwd_user = tk.Entry(user_wrap, bg=BG_INPUT,
                                  fg=FG_MAIN,
                                  insertbackground=ACCENT,
                                  font=FONT_BODY,
                                  relief=tk.FLAT, bd=0)
        self.pwd_user.pack(fill=tk.X, padx=12, pady=8)

        tk.Label(tab, text="密码", fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=40, pady=(12, 4))
        pwd_wrap = tk.Frame(tab, bg=BG_INPUT,
                            highlightthickness=1,
                            highlightbackground=BG_BORDER)
        pwd_wrap.pack(fill=tk.X, padx=40)
        self.pwd_pass = tk.Entry(pwd_wrap, bg=BG_INPUT,
                                  fg=FG_MAIN,
                                  insertbackground=ACCENT,
                                  font=FONT_BODY,
                                  relief=tk.FLAT, bd=0, show="●")
        self.pwd_pass.pack(fill=tk.X, padx=12, pady=8)

        self.pwd_status = tk.Label(
            tab, text="", fg=FG_SUB, bg=BG_PANEL,
            font=FONT_SMALL, wraplength=580, justify=tk.LEFT)
        self.pwd_status.pack(fill=tk.X, padx=40, pady=(12, 0))

        self.pwd_url = tk.Label(
            tab, text="", fg=ACCENT, bg=BG_PANEL,
            font=FONT_SMALL, cursor="hand2",
            wraplength=580, justify=tk.LEFT)
        self.pwd_url.pack(fill=tk.X, padx=40, pady=(4, 0))

        self.pwd_btn = tk.Button(
            tab, text="开始登录", command=self._pwd_start,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT,
            padx=32, pady=8, cursor="hand2", bd=0)
        self.pwd_btn.pack(pady=18)

        self.pwd_user.bind("<Return>",
                           lambda e: self.pwd_pass.focus())
        self.pwd_pass.bind("<Return>",
                           lambda e: self._pwd_start())

    def _pwd_start(self):
        if self.destroyed:
            return
        if not login_bridge or not do_password_login:
            self._safe_msgbox("showerror", "错误",
                              "auth 模块未加载极验登录功能")
            return

        username = self.pwd_user.get().strip()
        password = self.pwd_pass.get()
        if not username:
            self._set_status(self.pwd_status,
                             "请输入账号", BTN_DANGER)
            return
        if not password:
            self._set_status(self.pwd_status,
                             "请输入密码", BTN_DANGER)
            return

        self.pwd_btn.config(state=tk.DISABLED)
        self.pwd_url.config(text="")

        if not login_bridge.start():
            self._set_status(self.pwd_status,
                             "验证服务启动失败", BTN_DANGER)
            self._restore_pwd_inputs()
            return

        login_bridge.reset_geetest()

        url = login_bridge.get_login_url()
        self._set_url_label(self.pwd_url, url)
        self._set_status(
            self.pwd_status,
            "请在浏览器打开上方地址完成人机验证...",
            BTN_WARN)
        try:
            login_bridge.open_in_browser()
        except Exception:
            pass

        u, p = username, password

        def _on_gt(g):
            if self.destroyed:
                return
            self._set_status(self.pwd_status,
                             "人机验证通过，正在登录...",
                             BTN_WARN)
            self._run_async(
                do_password_login(u, p, g),
                self._pwd_done, self._pwd_error)

        self._run_geetest_wait(_on_gt, self._pwd_error)

    def _pwd_done(self, res):
        """密码登录结果处理（含风控 status=2 / -2100）"""
        if self.destroyed:
            return

        cookies = dict(res.get("cookies") or {})

        # ---- 正常登录成功 ----
        if cookies.get("SESSDATA"):
            self._set_status(self.pwd_status,
                             "登录成功", ACCENT)
            self._save_cookies_and_close(
                cookies, res.get("info", {}), "密码登录")
            return

        # ---- 风控短信验证：status=2 / -2100 / need_risk_sms ----
        if (res.get("status") == 2
                or res.get("need_risk_sms")
                or res.get("risk_url")):
            tmp_token = res.get("tmp_token", "") or ""
            risk_url = res.get("risk_url", "") or ""
            request_id = (res.get("request_id", "")
                          or self._parse_request_id(risk_url))
            http_cookies = res.get("http_cookies") or {}

            log(f"触发风控短信验证: tmp_token={tmp_token[:20]}... "
                f"request_id={request_id[:12]}...", "AUTH")
            self._set_status(
                self.pwd_status,
                "检测到账号安全风险，正在进入短信验证流程...",
                RISK_WARN)
            self._start_risk_verify(
                tmp_token, risk_url, http_cookies, request_id)
            return

        # ---- 其他失败 ----
        msg = res.get("msg", "") or "未获取到有效 Cookie"
        self._set_status(
            self.pwd_status,
            f"登录失败: {msg}\n"
            f"若浏览器里已验证成功，请重新点击「开始登录」；"
            f"或切换到「Cookie 登录」标签手动粘贴。",
            BTN_DANGER)
        self._restore_pwd_inputs()

    def _pwd_error(self, e):
        if self.destroyed:
            return
        self._set_status(self.pwd_status,
                         f"错误: {e}", BTN_DANGER)
        self._restore_pwd_inputs()

    def _restore_pwd_inputs(self):
        try:
            if self.pwd_btn.winfo_exists():
                self.pwd_btn.config(state=tk.NORMAL)
        except Exception:
            pass

    # ==========================================================
    #  ★ 风控短信验证：浏览器极验4 → 弹窗输入验证码 → exchange_cookie
    # ==========================================================
    def _parse_request_id(self, url):
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            return (q.get("request_id") or [""])[0]
        except Exception:
            return ""

    def _start_risk_verify(self, tmp_token, risk_url="",
                           http_cookies=None, request_id=""):
        """风控短信验证：初始化风控会话 → 浏览器极验4 → 弹窗输入验证码。"""
        if self.destroyed:
            return
        if not hasattr(auth, "start_risk_flow") or \
                not hasattr(auth, "risk_send_sms") or \
                not hasattr(auth, "risk_submit_sms"):
            self._set_status(
                self.pwd_status,
                "风控验证接口不可用，请检查 auth.py",
                BTN_DANGER)
            self._restore_pwd_inputs()
            return

        if not request_id:
            request_id = self._parse_request_id(risk_url)

        http_cookies = http_cookies or {}
        # ★ 关键：把登录返回的 cookie 持久化进风控 state，
        #        否则重建会话时会变成匿名 → -101
        try:
            auth.set_risk_base_cookies(http_cookies)
        except Exception:
            pass

        self._set_status(self.pwd_status,
                         "正在初始化安全验证...", BTN_WARN)

        self._risk_flow_id += 1
        flow_id = self._risk_flow_id

        def _worker():
            err = ""
            try:
                auth.start_risk_flow(
                    tmp_token, request_id, http_cookies)
            except Exception as e:
                err = str(e)

            def _apply():
                if self.destroyed or flow_id != self._risk_flow_id:
                    return
                if err:
                    self._set_status(
                        self.pwd_status,
                        f"初始化安全验证失败: {err}",
                        BTN_DANGER)
                    self._restore_pwd_inputs()
                    return
                if not login_bridge.start():
                    self._set_status(self.pwd_status,
                                     "验证服务启动失败", BTN_DANGER)
                    self._restore_pwd_inputs()
                    return

                login_bridge.reset_risk()

                risk_page_url = login_bridge.get_risk_url(
                    tmp_token, request_id)
                self._set_url_label(self.pwd_url, risk_page_url)
                self._set_status(
                    self.pwd_status,
                    "检测到登录风险，请在浏览器完成安全验证...",
                    BTN_WARN)
                try:
                    login_bridge.open_risk_in_browser(
                        tmp_token, request_id)
                except Exception:
                    pass

                def _on_risk_ok(_result=None):
                    if self.destroyed or flow_id != self._risk_flow_id:
                        return
                    self._set_status(
                        self.pwd_status,
                        "安全验证通过，请输入短信验证码",
                        ACCENT)
                    self._risk_confirm_popup(
                        tmp_token, request_id, http_cookies)

                def _on_risk_err(e):
                    if self.destroyed or flow_id != self._risk_flow_id:
                        return
                    self._pwd_error(e)

                self._run_risk_wait(_on_risk_ok, _on_risk_err)

            self._safe_after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _risk_confirm_popup(self, tmp_token, request_id, http_cookies=None):
        """安全验证弹窗：验证码输入框 → 发送按钮 → 提交验证（内部自动换 Cookie）。

        - 右上角 X = 取消本次安全验证（关闭弹窗，流程作废）；
        - 底部「重新验证」= 刷新极验（lot_number 有时效）；
        - 成功后自动关闭并保存 Cookie。
        """
        if self.destroyed:
            return
        http_cookies = http_cookies or {}
        try:
            auth.set_risk_base_cookies(http_cookies)
        except Exception:
            pass

        dlg = tk.Toplevel(self.win)
        dlg.title("安全验证")
        dlg.configure(bg=BG_PANEL)
        dlg.resizable(False, False)
        dlg.transient(self.win)
        try:
            dlg.grab_set()
        except Exception:
            pass
        try:
            _center(dlg, 540, 430)
        except Exception:
            dlg.geometry("540x430")

        tk.Label(dlg, text="已完成人机验证",
                 fg=RISK_OK, bg=BG_PANEL,
                 font=FONT_HEAD).pack(pady=(20, 4))
        tk.Label(dlg,
                 text="检测到账号安全风险，需短信二次验证\n"
                      "有效期约 5 分钟；可点右上角 X 取消，"
                      "超时请点最下方「重新验证」",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, wraplength=460,
                 justify=tk.CENTER).pack(pady=(0, 8))

        status_lbl = tk.Label(dlg, text="", fg=FG_SUB,
                              bg=BG_PANEL, font=FONT_SMALL,
                              wraplength=460, justify=tk.CENTER)
        status_lbl.pack(pady=(0, 8))

        # ---- 验证码输入框（放在发送按钮之前）----
        tk.Label(dlg, text="短信验证码",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=64)

        code_wrap = tk.Frame(dlg, bg=BG_INPUT,
                             highlightthickness=1,
                             highlightbackground=BG_BORDER)
        code_wrap.pack(fill=tk.X, padx=64, pady=(4, 10))

        code_entry = tk.Entry(code_wrap, bg=BG_INPUT, fg=FG_MAIN,
                              insertbackground=ACCENT, font=FONT_BODY,
                              relief=tk.FLAT, bd=0)
        code_entry.pack(fill=tk.X, padx=12, pady=8)

        # ---- 发送 / 提交 ----
        btn_row = tk.Frame(dlg, bg=BG_PANEL)
        btn_row.pack(pady=(0, 8))

        send_btn = tk.Button(
            btn_row, text="发送验证码",
            bg=BTN_INFO, fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=22, pady=9, cursor="hand2")
        send_btn.pack(side=tk.LEFT, padx=(0, 10))

        submit_btn = tk.Button(
            btn_row, text="提交验证",
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=22, pady=9, cursor="hand2")
        submit_btn.pack(side=tk.LEFT)

        # ---- 底部：仅「重新验证」----
        bottom = tk.Frame(dlg, bg=BG_PANEL)
        bottom.pack(side=tk.BOTTOM, pady=(8, 16))

        retry_btn = tk.Button(
            bottom, text="重新验证",
            bg=BTN_WARN, fg="#1a1a1a",
            activebackground=BTN_WARN,
            activeforeground="#1a1a1a",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=18, pady=6, cursor="hand2")
        retry_btn.pack()

        state = {"captcha_key": "", "closing": False}

        def _close_dlg():
            state["closing"] = True
            try:
                dlg.grab_release()
            except Exception:
                pass
            try:
                dlg.destroy()
            except Exception:
                pass

        def _on_x():
            """点右上角 X = 真正取消本次安全验证（关闭弹窗）。"""
            if state["closing"]:
                return
            log("风控弹窗：用户点击 X，取消安全验证", "AUTH")
            state["closing"] = True
            # 让本次风控流程作废：之后浏览器里即使完成极验，
            # 挂起的等待线程也不会再弹出一个新弹窗。
            try:
                self._risk_flow_id += 1
            except Exception:
                pass
            _close_dlg()
            self._set_status(
                self.pwd_status,
                "已取消安全验证。如需继续登录，请重新点「开始登录」。",
                RISK_WARN)
            self._restore_pwd_inputs()

        dlg.protocol("WM_DELETE_WINDOW", _on_x)

        def _start_cd(sec=60):
            left = {"n": sec}

            def _tick():
                if state["closing"] or not dlg.winfo_exists():
                    return
                if left["n"] <= 0:
                    try:
                        send_btn.config(state=tk.NORMAL,
                                        text="重新发送")
                    except Exception:
                        pass
                    return
                try:
                    send_btn.config(
                        state=tk.DISABLED,
                        text=f"{left['n']} 秒后可重发")
                except Exception:
                    pass
                left["n"] -= 1
                try:
                    dlg.after(1000, _tick)
                except Exception:
                    pass

            _tick()

        def _on_send():
            if state["closing"]:
                return
            send_btn.config(state=tk.DISABLED, text="发送中...")
            status_lbl.config(text="正在发送短信验证码...", fg=RISK_WARN)
            log("风控弹窗：开始发送短信验证码", "AUTH")

            def _worker():
                try:
                    auth.set_risk_base_cookies(http_cookies)
                    res = auth.risk_send_sms("")
                except Exception as e:
                    res = {"code": -1, "message": str(e)}

                def _apply():
                    if state["closing"] or not dlg.winfo_exists():
                        return
                    code = res.get("code")
                    log(f"风控弹窗：发送短信结果 {code} "
                        f"{res.get('message', '')}", "AUTH")
                    if code == 0:
                        state["captcha_key"] = (
                            (res.get("data") or {}).get("captcha_key") or "")
                        status_lbl.config(
                            text="✅ 短信已发送，请输入收到的验证码，"
                                 "再点「提交验证」",
                            fg=RISK_OK)
                        _start_cd(60)
                        try:
                            code_entry.focus_set()
                        except Exception:
                            pass
                    elif code == 86200:
                        status_lbl.config(
                            text="⏳ 发送过于频繁，请 60 秒后重试",
                            fg=RISK_WARN)
                        _start_cd(60)
                    elif code == -400:
                        status_lbl.config(
                            text="❌ 请求参数被拒绝(-400)，程序已按官方字段重试；"
                                 "若仍失败请点下方「重新验证」",
                            fg=RISK_ERR)
                        send_btn.config(state=tk.NORMAL,
                                        text="重新发送")
                    elif code == -111:
                        status_lbl.config(
                            text="❌ CSRF 校验失败(-111)，安全会话已自动刷新，"
                                 "请再点一次「重新发送」",
                            fg=RISK_ERR)
                        send_btn.config(state=tk.NORMAL,
                                        text="重新发送")
                    elif code == -101:
                        status_lbl.config(
                            text="❌ 会话已失效(-101)，"
                                 "请点下方「重新验证」后重试",
                            fg=RISK_ERR)
                        send_btn.config(state=tk.NORMAL,
                                        text="重新发送")
                    else:
                        status_lbl.config(
                            text=f"❌ 发送失败: [{code}] "
                                 f"{res.get('message', '')}",
                            fg=RISK_ERR)
                        send_btn.config(state=tk.NORMAL,
                                        text="重新发送")

                self._safe_after(0, _apply)

            threading.Thread(target=_worker, daemon=True).start()

        send_btn.config(command=_on_send)

        def _reset_submit_btn():
            try:
                submit_btn.config(state=tk.NORMAL, text="提交验证")
            except Exception:
                pass

        def _win_alive():
            try:
                return (not state["closing"]) and dlg.winfo_exists()
            except Exception:
                return False

        def _on_submit():
            if not _win_alive():
                return
            code = re.sub(r"\D", "", code_entry.get().strip())
            if not code:
                status_lbl.config(text="请先输入手机收到的验证码",
                                  fg=RISK_ERR)
                try:
                    code_entry.focus_set()
                except Exception:
                    pass
                return

            submit_btn.config(state=tk.DISABLED, text="验证中...")
            status_lbl.config(text="正在验证...", fg=RISK_WARN)
            log("风控弹窗：开始提交短信验证码", "AUTH")

            def _worker():
                # ★ auth.risk_submit_sms 内部：
                #     tel/verify → 拿 data.code → exchange_cookie → SESSDATA
                #   返回的 ck 只包含「本次 exchange 下发的 cookie」
                try:
                    res, ck = auth.risk_submit_sms(
                        code, state["captcha_key"])
                except Exception as e:
                    res, ck = {"code": -1, "message": str(e)}, {}

                rc = res.get("code")
                log(f"风控弹窗：提交短信结果 {rc} "
                    f"{res.get('message', '')} "
                    f"SESSDATA={'Y' if ck.get('SESSDATA') else 'N'}",
                    "AUTH")

                # ---------- 失败：留在弹窗，按码给不同提示 ----------
                if rc != 0:
                    def _apply_fail():
                        if not _win_alive():
                            return
                        _reset_submit_btn()
                        if rc == 86202:
                            # 验证码错误 = 正常业务失败：清空重输，不关闭
                            try:
                                code_entry.delete(0, "end")
                                code_entry.focus_set()
                            except Exception:
                                pass
                            status_lbl.config(
                                text="❌ 验证码错误，请核对短信后重新输入",
                                fg=RISK_ERR)
                        elif rc == -400:
                            status_lbl.config(
                                text="❌ 请求参数被拒绝(-400)，"
                                     "请点最下方「重新验证」后重试",
                                fg=RISK_ERR)
                        elif rc == -111:
                            status_lbl.config(
                                text="❌ CSRF 校验失败(-111)，"
                                     "请点最下方「重新验证」后重试",
                                fg=RISK_ERR)
                        elif rc == -101:
                            status_lbl.config(
                                text="❌ 会话已失效(-101)，"
                                     "请点最下方「重新验证」后重试",
                                fg=RISK_ERR)
                        else:
                            status_lbl.config(
                                text=f"❌ 验证失败: [{rc}] "
                                     f"{res.get('message', '')}",
                                fg=RISK_ERR)
                    self._safe_after(0, _apply_fail)
                    return

                # ---------- 成功但没换到 SESSDATA：再兜底一次 exchange ----------
                if not ck.get("SESSDATA"):
                    try:
                        _ex, ck2 = auth.exchange_cookie_sync()
                    except Exception as e:
                        ck2 = {}
                        log_err(f"exchange_cookie_sync 异常: {e}")
                    if ck2:
                        merged = dict(ck or {})
                        merged.update(ck2)
                        ck = merged

                def _apply_ok():
                    if not _win_alive():
                        return
                    if not ck.get("SESSDATA"):
                        # 关键：没换到 cookie 时不要销毁弹窗
                        _reset_submit_btn()
                        status_lbl.config(
                            text="⚠️ 验证已通过，但 exchange_cookie 未换到"
                                 "登录 Cookie。\n"
                                 "请点最下方「重新验证」再试一次；"
                                 "或改用「Cookie 登录」标签手动粘贴。",
                            fg=RISK_ERR)
                        log("风控验证通过但未取得 SESSDATA，"
                            "已保留弹窗等待重试", "AUTH")
                        return
                    status_lbl.config(text="✅ 验证成功，正在登录...",
                                      fg=RISK_OK)
                    self._risk_success(ck, dlg)

                self._safe_after(0, _apply_ok)

            threading.Thread(target=_worker, daemon=True).start()

        submit_btn.config(command=_on_submit)
        code_entry.bind("<Return>", lambda e: _on_submit())

        def _retry():
            my_flow = self._risk_flow_id
            _close_dlg()
            self._set_status(self.pwd_status,
                             "正在刷新安全验证...", BTN_WARN)
            log("风控弹窗：用户点击「重新验证」", "AUTH")

            def _w():
                try:
                    auth.fetch_risk_captcha()
                except Exception as e:
                    log_err(f"刷新安全验证失败: {e}")

                def _a():
                    if self.destroyed or my_flow != self._risk_flow_id:
                        return
                    if not login_bridge.start():
                        self._set_status(self.pwd_status,
                                         "验证服务启动失败",
                                         BTN_DANGER)
                        self._restore_pwd_inputs()
                        return
                    login_bridge.reset_risk()
                    try:
                        login_bridge.open_risk_in_browser(
                            tmp_token, request_id)
                    except Exception:
                        pass
                    self._set_status(
                        self.pwd_status,
                        "请在浏览器中重新完成安全验证...",
                        BTN_WARN)

                    def _ok():
                        if self.destroyed or my_flow != self._risk_flow_id:
                            return
                        self._set_status(
                            self.pwd_status,
                            "安全验证通过，请输入短信验证码",
                            ACCENT)
                        self._risk_confirm_popup(
                            tmp_token, request_id, http_cookies)

                    def _err(e):
                        if self.destroyed or my_flow != self._risk_flow_id:
                            return
                        self._pwd_error(e)

                    self._run_risk_wait(_ok, _err)

                self._safe_after(0, _a)

            threading.Thread(target=_w, daemon=True).start()

        retry_btn.config(command=_retry)
        try:
            code_entry.focus_set()
        except Exception:
            pass

    def _risk_success(self, ck, dlg):
        """风控验证通过后保存 Cookie。"""
        try:
            dlg.grab_release()
        except Exception:
            pass
        try:
            dlg.destroy()
        except Exception:
            pass

        if not ck or not ck.get("SESSDATA"):
            log("风控验证通过但 Cookie 无效，已中止保存", "AUTH")
            self._set_status(
                self.pwd_status,
                "验证已通过，但未获取到有效 Cookie，请重新触发登录",
                BTN_DANGER)
            self._restore_pwd_inputs()
            return

        log(f"风控验证通过，保存 Cookie: {sorted(ck.keys())}", "AUTH")
        cd = ""
        try:
            cd = auth.get_risk_cross_domain_url()
        except Exception:
            cd = ""
        if cd:
            log(f"crossDomain 地址（可交给浏览器完成全域登录）: {cd}", "AUTH")

        self._set_status(self.pwd_status,
                         "安全验证通过，登录成功", ACCENT)
        self._save_cookies_and_close(
            ck, {}, "密码登录（风控验证）")

    # ---------- 短信 ----------
    def _build_sms_tab(self):
        tab = tk.Frame(self.nb, bg=BG_PANEL)
        self.nb.add(tab, text=" 短信登录 ")

        tk.Label(tab, text="手机号登录，浏览器完成人机验证",
                 fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_HEAD).pack(pady=(18, 4))
        tk.Label(tab,
                 text="选择国际区号，填写手机号；"
                      "验证完成后弹窗确认发送",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL).pack()

        tk.Label(tab, text="手机号", fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=40, pady=(20, 4))

        phone_row = tk.Frame(tab, bg=BG_PANEL)
        phone_row.pack(fill=tk.X, padx=40)

        cid_wrap = tk.Frame(phone_row, bg=BG_BORDER, bd=0)
        cid_wrap.pack(side=tk.LEFT, padx=(0, 8))

        cid_inner = tk.Frame(cid_wrap, bg=BG_INPUT, bd=0)
        cid_inner.pack(padx=1, pady=1)

        self.sms_cid = ttk.Combobox(
            cid_inner, values=[], width=14, state="normal",
            font=FONT_BODY, style="Dialog.TCombobox",
            cursor="hand2")
        self.sms_cid.pack(fill=tk.BOTH, expand=True)
        self._safe_after(100, self._lazy_load_cid_sms)

        tel_wrap = tk.Frame(phone_row, bg=BG_INPUT,
                            highlightthickness=1,
                            highlightbackground=BG_BORDER)
        tel_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True,
                      padx=(0, 8))
        self.sms_tel = tk.Entry(tel_wrap, bg=BG_INPUT,
                                 fg=FG_MAIN,
                                 insertbackground=ACCENT,
                                 font=FONT_BODY,
                                 relief=tk.FLAT, bd=0)
        self.sms_tel.pack(fill=tk.X, padx=12, pady=8)

        self.sms_send_btn = tk.Button(
            phone_row, text="发送验证码",
            command=self._sms_send,
            bg=BTN_INFO, fg="#ffffff",
            activebackground=BTN_INFO_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT,
            padx=14, pady=8, cursor="hand2", bd=0)
        self.sms_send_btn.pack(side=tk.LEFT)

        tk.Label(tab,
                 text="提示：区号可从下拉选择，也可以直接输入数字"
                      "（如 86、1、852）",
                 fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=40, pady=(2, 0))

        tk.Label(tab, text="验证码", fg=FG_SUB, bg=BG_PANEL,
                 font=FONT_SMALL, anchor=tk.W).pack(
            fill=tk.X, padx=40, pady=(14, 4))
        code_row = tk.Frame(tab, bg=BG_PANEL)
        code_row.pack(fill=tk.X, padx=40)

        code_wrap = tk.Frame(code_row, bg=BG_INPUT,
                             highlightthickness=1,
                             highlightbackground=BG_BORDER)
        code_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.sms_code = tk.Entry(code_wrap, bg=BG_INPUT,
                                  fg=FG_MAIN,
                                  insertbackground=ACCENT,
                                  font=FONT_BODY,
                                  relief=tk.FLAT, bd=0)
        self.sms_code.pack(fill=tk.X, padx=12, pady=8)

        self.sms_login_btn = tk.Button(
            code_row, text="登录",
            command=self._sms_login,
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT,
            padx=24, pady=8, cursor="hand2", bd=0,
            state=tk.DISABLED)
        self.sms_login_btn.pack(side=tk.LEFT, padx=(8, 0))

        self.sms_status = tk.Label(
            tab, text="", fg=FG_SUB, bg=BG_PANEL,
            font=FONT_SMALL, wraplength=580,
            justify=tk.LEFT)
        self.sms_status.pack(fill=tk.X, padx=40, pady=(14, 0))

        self.sms_url = tk.Label(
            tab, text="", fg=ACCENT, bg=BG_PANEL,
            font=FONT_SMALL, cursor="hand2",
            wraplength=580, justify=tk.LEFT)
        self.sms_url.pack(fill=tk.X, padx=40, pady=(4, 0))

        self.sms_tel.bind("<Return>",
                          lambda e: self.sms_code.focus())
        self.sms_code.bind("<Return>",
                           lambda e: self._sms_login())

    def _lazy_load_cid_sms(self):
        if self.destroyed:
            return
        try:
            self._ensure_cid_values()
            if self.sms_cid.winfo_exists():
                self.sms_cid["values"] = self._cid_values
                if not self.sms_cid.get():
                    self.sms_cid.set(self._cid_default)
        except Exception as e:
            log(f"短信区号加载失败: {e}", "AUTH", show=False)

    def _sms_send(self):
        if self.destroyed:
            return
        if not login_bridge or not api_sms_send:
            self._safe_msgbox("showerror", "错误",
                              "auth 模块未加载极验登录功能")
            return
        tel = self.sms_tel.get().strip()
        tel = re.sub(r"^0+", "", tel)
        tel = re.sub(r"\D", "", tel)
        cid = self._get_cid_value()

        if not tel or not tel.isdigit() or \
                not (6 <= len(tel) <= 15):
            self._set_status(
                self.sms_status,
                "手机号格式错误（去掉前导 0，只保留数字）",
                BTN_DANGER)
            return

        if not login_bridge.start():
            self._set_status(self.sms_status,
                             "验证服务启动失败", BTN_DANGER)
            return

        self.sms_send_btn.config(state=tk.DISABLED,
                                 text="等待验证...")
        self.sms_url.config(text="")
        self._sms_captcha_key = ""
        self.sms_login_btn.config(state=tk.DISABLED)

        login_bridge.reset_geetest()

        url = login_bridge.get_login_url()
        self._set_url_label(self.sms_url, url)
        self._set_status(
            self.sms_status,
            "请在浏览器打开上方地址完成人机验证...",
            BTN_WARN)
        try:
            login_bridge.open_in_browser()
        except Exception:
            pass

        self._sms_phone = tel
        self._sms_cid_value = cid

        def _on_gt(g):
            if self.destroyed:
                return
            self._set_status(self.sms_status,
                             "人机验证通过，请确认发送短信",
                             ACCENT)
            self._sms_confirm_popup(cid, tel, g)

        self._run_geetest_wait(_on_gt, self._sms_send_error)

    def _restore_sms_send_btn(self):
        try:
            if self.sms_send_btn.winfo_exists():
                self.sms_send_btn.config(
                    state=tk.NORMAL, text="发送验证码")
        except Exception:
            pass

    def _sms_confirm_popup(self, cid, tel, g):
        """短信登录：单独弹窗手动确认发送"""
        if self.destroyed:
            return

        dlg = tk.Toplevel(self.win)
        dlg.title("确认发送短信验证码")
        dlg.configure(bg=BG_PANEL)
        dlg.geometry("500x300")
        dlg.resizable(False, False)
        dlg.transient(self.win)
        try:
            dlg.grab_set()
        except Exception:
            pass

        tk.Label(dlg, text="已完成人机验证",
                 fg=RISK_OK, bg=BG_PANEL,
                 font=FONT_HEAD).pack(pady=(24, 6))
        tk.Label(dlg,
                 text=f"确认向 +{cid} {tel} 发送短信验证码？",
                 fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_BODY, wraplength=440).pack(pady=(0, 10))

        status_lbl = tk.Label(dlg, text="", fg=FG_SUB,
                               bg=BG_PANEL, font=FONT_SMALL,
                               wraplength=440)
        status_lbl.pack(pady=(0, 8))

        btn_row = tk.Frame(dlg, bg=BG_PANEL)
        btn_row.pack(pady=(4, 16))

        confirm_btn = tk.Button(
            btn_row, text="确认发送",
            bg=BTN_PRIMARY, fg="#0f1a20",
            activebackground=BTN_PRIMARY_HOVER,
            activeforeground="#ffffff",
            font=FONT_BTN, relief=tk.FLAT, bd=0,
            padx=24, pady=8, cursor="hand2")
        confirm_btn.pack(side=tk.LEFT, padx=6)

        cancel_btn = tk.Button(
            btn_row, text="取消",
            bg=BTN_NEUTRAL, fg="#ffffff",
            activebackground=BTN_NEUTRAL_HOVER,
            activeforeground="#ffffff",
            font=FONT_SMALL, relief=tk.FLAT, bd=0,
            padx=18, pady=8, cursor="hand2")
        cancel_btn.pack(side=tk.LEFT, padx=6)

        def _close_dlg():
            try:
                dlg.grab_release()
            except Exception:
                pass
            try:
                dlg.destroy()
            except Exception:
                pass

        def _cancel():
            _close_dlg()
            self._restore_sms_send_btn()
            self._set_status(self.sms_status,
                             "已取消发送短信验证码", RISK_WARN)

        cancel_btn.config(command=_cancel)
        dlg.protocol("WM_DELETE_WINDOW", _cancel)

        def _confirm():
            confirm_btn.config(state=tk.DISABLED, text="发送中...")
            status_lbl.config(text="正在发送短信...", fg=RISK_WARN)

            def _worker():
                try:
                    res = self._run_coro_blocking(
                        api_sms_send(
                            cid, tel, g["token"], g["challenge"],
                            g["validate"], g["seccode"]))
                except Exception as e:
                    res = {"code": -1, "message": str(e)}

                def _apply():
                    if not dlg.winfo_exists():
                        return
                    if res.get("code") == 0:
                        _close_dlg()
                        self._sms_send_done(res)
                    else:
                        confirm_btn.config(
                            state=tk.NORMAL, text="确认发送")
                        status_lbl.config(
                            text=f"❌ 发送失败: [{res.get('code')}] "
                                 f"{res.get('message', '')}",
                            fg=RISK_ERR)
                        self._restore_sms_send_btn()

                self._safe_after(0, _apply)

            threading.Thread(target=_worker, daemon=True).start()

        confirm_btn.config(command=_confirm)

    def _sms_send_done(self, res):
        if self.destroyed:
            return
        self._restore_sms_send_btn()
        if res.get("code") == 0:
            self._sms_captcha_key = (
                res.get("data") or {}).get("captcha_key", "")
            self._set_status(self.sms_status,
                             "短信已发送，请查看手机", ACCENT)
            self.sms_login_btn.config(state=tk.NORMAL)
            try:
                self.sms_code.focus_set()
            except Exception:
                pass
            self._start_sms_cd(60)
        else:
            self._set_status(
                self.sms_status,
                f"发送失败: [{res.get('code')}] "
                f"{res.get('message', '')}",
                BTN_DANGER)

    def _sms_send_error(self, e):
        if self.destroyed:
            return
        self._restore_sms_send_btn()
        self._set_status(self.sms_status,
                         f"错误: {e}", BTN_DANGER)

    def _start_sms_cd(self, seconds):
        self._sms_cd_left = seconds
        self._update_sms_cd()

    def _update_sms_cd(self):
        if self.destroyed:
            return
        if self._sms_cd_left <= 0:
            try:
                if self.sms_send_btn.winfo_exists():
                    self.sms_send_btn.config(
                        state=tk.NORMAL, text="发送验证码")
            except Exception:
                pass
            self._sms_cd_timer = None
            return
        try:
            if self.sms_send_btn.winfo_exists():
                self.sms_send_btn.config(
                    state=tk.DISABLED,
                    text=f"{self._sms_cd_left}s 后重发")
        except Exception:
            pass
        self._sms_cd_left -= 1
        self._sms_cd_timer = self._safe_after(
            1000, self._update_sms_cd)

    def _sms_login(self):
        if self.destroyed:
            return
        if not self._sms_captcha_key:
            self._set_status(self.sms_status,
                             "请先发送验证码", BTN_DANGER)
            return
        code = self.sms_code.get().strip()
        code = re.sub(r"\D", "", code)
        if not code:
            self._set_status(self.sms_status,
                             "请输入验证码", BTN_DANGER)
            return

        self.sms_login_btn.config(state=tk.DISABLED,
                                  text="登录中...")

        def _on_done(res_tuple):
            if self.destroyed:
                return
            try:
                if self.sms_login_btn.winfo_exists():
                    self.sms_login_btn.config(
                        state=tk.NORMAL, text="登录")
            except Exception:
                pass
            res, ck = res_tuple
            if res.get("code") == 0 and ck:
                self._set_status(self.sms_status,
                                 "登录成功", ACCENT)
                self._save_cookies_and_close(ck, {}, "短信登录")
            else:
                self._set_status(
                    self.sms_status,
                    f"登录失败: [{res.get('code')}] "
                    f"{res.get('message', '')}",
                    BTN_DANGER)

        def _on_error(e):
            if self.destroyed:
                return
            try:
                if self.sms_login_btn.winfo_exists():
                    self.sms_login_btn.config(
                        state=tk.NORMAL, text="登录")
            except Exception:
                pass
            self._set_status(self.sms_status,
                             f"错误: {e}", BTN_DANGER)

        self._run_async(
            auth.api_sms_login(self._sms_cid_value,
                                self._sms_phone, code,
                                self._sms_captcha_key),
            _on_done, _on_error)

    # ---------- Cookie ----------
    def _build_cookie_tab(self):
        tab = tk.Frame(self.nb, bg=BG_PANEL)
        self.nb.add(tab, text=" Cookie 登录 ")

        tk.Label(tab, text="从浏览器复制 Cookie 粘贴到下方",
                 fg=FG_MAIN, bg=BG_PANEL,
                 font=FONT_HEAD).pack(pady=(18, 4))
        tk.Label(
            tab,
            text="必填：SESSDATA、bili_jct、DedeUserID、"
                 "DedeUserID__ckMd5",
            fg=FG_SUB, bg=BG_PANEL,
            font=FONT_SMALL).pack(pady=(0, 2))
        tk.Label(
            tab,
            text='格式：SESSDATA=xxx; bili_jct=xxx; '
                 'DedeUserID=xxx; ...',
            fg=FG_SUB, bg=BG_PANEL,
            font=FONT_SMALL).pack(pady=(0, 10))

        wrap = tk.Frame(tab, bg=BG_INPUT, highlightthickness=0)
        wrap.pack(fill=tk.BOTH, expand=True, padx=24, pady=6)
        self.cookie_text = tk.Text(
            wrap, height=12, bg=BG_INPUT, fg=FG_MAIN,
            insertbackground=ACCENT, font=FONT_MONO,
            relief=tk.FLAT, bd=0, wrap=tk.WORD,
            padx=12, pady=10)
        self.cookie_text.pack(fill=tk.BOTH, expand=True)

        self.cookie_status = tk.Label(
            tab, text="", fg=ACCENT, bg=BG_PANEL,
            font=FONT_BODY, wraplength=580, justify=tk.LEFT)
        self.cookie_status.pack(pady=6)

        btns = tk.Frame(tab, bg=BG_PANEL)
        btns.pack(pady=10)

        tk.Button(btns, text="从浏览器读取",
                  command=self._cookie_read_from_browser,
                  bg=BTN_INFO, fg="#ffffff",
                  activebackground=BTN_INFO_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT,
                  padx=20, pady=8, cursor="hand2",
                  bd=0).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(btns, text="登 录", command=self._cookie_login,
                  bg=BTN_PRIMARY, fg="#0f1a20",
                  activebackground=BTN_PRIMARY_HOVER,
                  activeforeground="#ffffff",
                  font=FONT_BTN, relief=tk.FLAT,
                  padx=40, pady=8, cursor="hand2",
                  bd=0).pack(side=tk.LEFT)

    def _parse_cookie_text(self, text):
        d = {}
        text = text.strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                for k, v in obj.items():
                    if isinstance(v, str):
                        d[k] = v
                return d
            except Exception:
                pass
        for chunk in re.split(r"[;\n]+", text):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "=" in chunk:
                k, v = chunk.split("=", 1)
                d[k.strip()] = v.strip()
        return d

    def _cookie_read_from_browser(self):
        if self.destroyed:
            return
        self._safe_config(
            self.cookie_status,
            text="正在从浏览器读取 Cookie...",
            fg=BTN_WARN)

        def _worker():
            try:
                ck = _read_browser_cookies_for_bilibili()
            except Exception as e:
                log_err(f"读取浏览器 Cookie 异常: {e}")
                ck = {}

            err_msg = _LAST_COOKIE_READ_ERROR.get("msg", "")
            app_bound = _LAST_COOKIE_READ_ERROR.get(
                "app_bound", False)

            def _apply():
                if self.destroyed:
                    return
                if not ck.get("SESSDATA"):
                    if app_bound:
                        msg = ("❌ Chrome/Edge 使用 App-Bound 加密"
                               "(v20)，手动解密不可行。\n"
                               "→ 请安装 rookie-cookies 后重试：\n"
                               "    pip install rookie-cookies\n"
                               "→ 或使用「扫码登录」")
                        color = BTN_DANGER
                    elif err_msg:
                        msg = f"❌ 读取失败: {err_msg}"
                        color = BTN_DANGER
                    else:
                        msg = ("❌ 未找到 B站登录信息\n"
                               "→ 请确认已在浏览器里登录 "
                               "bilibili.com\n"
                               "→ 或手动复制 Cookie 到下方文本框")
                        color = BTN_DANGER
                    self._safe_config(
                        self.cookie_status, text=msg, fg=color)
                    return

                try:
                    if self.cookie_text.winfo_exists():
                        self.cookie_text.delete("1.0", tk.END)
                        self.cookie_text.insert(
                            "1.0", "; ".join(
                                f"{k}={v}" for k, v in ck.items()))
                except Exception:
                    pass
                self._safe_config(
                    self.cookie_status,
                    text=f"✅ 已读取 {len(ck)} 个字段，"
                         f"点击「登 录」保存",
                    fg=ACCENT)

            self._safe_after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _cookie_login(self):
        if self.destroyed:
            return
        text = self.cookie_text.get("1.0", tk.END).strip()
        if not text:
            self._safe_msgbox("showwarning", "提示",
                              "请粘贴 Cookie")
            return
        ck = self._parse_cookie_text(text)
        required = ["SESSDATA", "bili_jct",
                    "DedeUserID", "DedeUserID__ckMd5"]
        missing = [k for k in required if not ck.get(k)]
        if missing:
            self._safe_msgbox(
                "showerror", "缺少字段",
                "缺少必要字段：\n" + ", ".join(missing))
            return
        self._safe_config(self.cookie_status,
                          text="验证中...", fg=BTN_WARN)
        log(f"Cookie 登录请求: UID={ck.get('DedeUserID')}",
            "AUTH")

        def _do():
            old = account.get_cookie_dict().copy()
            merged = dict(old)
            merged.update(ck)
            if not account.save_cookies(merged):
                self._set_status(self.cookie_status,
                                 "保存失败", BTN_DANGER)
                return
            account.reload_headers()
            loop = asyncio.new_event_loop()
            info = {}
            try:
                info = loop.run_until_complete(
                    auth.fetch_account_info())
            except Exception as e:
                log_err(f"Cookie 验证异常: {e}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
            if not info or not info.get("is_login"):
                account.save_cookies(old)
                account.reload_headers()
                self._set_status(self.cookie_status,
                                 "Cookie 无效或已过期",
                                 BTN_DANGER)
                return
            account.add_or_update_account(merged, info)
            log(f"Cookie 登录成功: {info.get('uname')} "
                f"(UID={info.get('mid')})", "AUTH")
            self._set_status(self.cookie_status,
                             "登录成功", ACCENT)
            try:
                self.on_saved()
            except Exception:
                pass

            def _ui_done():
                if self.destroyed:
                    return
                self._safe_msgbox("showinfo", "成功",
                                  f"登录成功："
                                  f"{info.get('uname')}")
                self._safe_after(500, self._close)
            self._safe_after(0, _ui_done)

        threading.Thread(target=_do, daemon=True).start()

    def _login_success(self, ck, method):
        if self.destroyed:
            return
        if not ck or not ck.get("SESSDATA"):
            self._safe_msgbox("showerror", "登录失败",
                              "未获取到 SESSDATA")
            return
        self._save_cookies_and_close(ck, {}, method)

    def _save_cookies_and_close(self, ck, info, method):
        if not ck or not ck.get("SESSDATA"):
            log_err(f"{method} 未拿到有效 cookie")
            return
        merged = dict(account.get_cookie_dict())
        merged.update(ck)
        if not account.save_cookies(merged):
            self._safe_msgbox("showerror", "错误", "保存失败")
            return
        account.reload_headers()
        log(f"登录成功: {method}", "AUTH")

        def _post():
            loop = asyncio.new_event_loop()
            try:
                if not info or not info.get("is_login"):
                    info2 = loop.run_until_complete(
                        auth.fetch_account_info())
                else:
                    info2 = info
                if info2.get("is_login"):
                    account.add_or_update_account(merged, info2)
                    log(f"账号已保存: {info2.get('uname')} "
                        f"(UID={info2.get('mid')})", "AUTH")
            except Exception as e:
                log_err(f"获取账号信息失败: {e}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

            def _ui():
                if self.destroyed:
                    return
                try:
                    self.on_saved()
                except Exception:
                    pass
                self._safe_msgbox("showinfo", "成功",
                                  f"{method}成功")
                self._close()

            self._safe_after(0, _ui)

        threading.Thread(target=_post, daemon=True).start()

    # ---------- 异步/等待工具 ----------
    @staticmethod
    def _run_coro_blocking(coro):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def _run_geetest_wait(self, on_ok, on_error=None):
        def _worker():
            try:
                g = login_bridge.wait_geetest(timeout=300)
            except Exception as e:
                if on_error:
                    self._safe_after(
                        0, lambda e=e: on_error(e))
                return
            if not g:
                if on_error:
                    self._safe_after(
                        0,
                        lambda: on_error(
                            Exception("人机验证超时，请重试")))
                return
            self._safe_after(0, lambda: on_ok(g))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_risk_wait(self, on_ok, on_error=None):
        def _worker():
            try:
                g = login_bridge.wait_risk_geetest(timeout=300)
            except Exception as e:
                if on_error:
                    self._safe_after(
                        0, lambda e=e: on_error(e))
                return
            if not g:
                if on_error:
                    self._safe_after(
                        0,
                        lambda: on_error(
                            Exception("安全验证超时，请重试")))
                return
            self._safe_after(0, lambda: on_ok(g))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_async(self, coro, on_done, on_error=None):
        def _worker():
            loop = asyncio.new_event_loop()
            try:
                result = loop.run_until_complete(coro)
                self._safe_after(0, lambda: on_done(result))
            except Exception as e:
                if on_error:
                    self._safe_after(0, lambda e=e: on_error(e))
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()
