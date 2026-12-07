# -*- coding: utf-8 -*-
"""R2 / M2 (F3 & F4) 引擎与账号绑定单元测试及并发验证。

覆盖范围：
1. F3: find_wechat_windows / find_wechat_window 多窗口枚举、最小化恢复、排序与过滤；
2. F3: bind_wechat_instances 密码学 per-PID 绑定（cfg 主密钥 + Config.Cipher 回退 +
   equal/inverted mtime + rogue PID + 冲突消解）、list_local_accounts 多账号在线标记、
   get_db 防静默切账号保护、get_contacts/validate_contacts 双账号及 hwnd 透传；
3. F4: clipboard.py INTERACTION_LOCK 与 OpenClipboard 重试；
4. F4: SendEngine(hwnd, account, db_dir, should_stop, interaction_lock, db) 与
   SendEngine.__new__ 兼容、account 绑定 DB 回读、2 线程并发互斥零重叠、以及
   在 retry sleep 与 DB 回读轮询期间显式释放 INTERACTION_LOCK；
5. doctor.run 多实例健康检查。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
E2E_DIR = os.path.join(ROOT, "tests", "e2e")
for p in (BACKEND, ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import wechatauto.db as _wxdb  # noqa: E402
import clipboard as clipboard_mod  # noqa: E402
import contacts as contacts_mod  # noqa: E402
import doctor as doctor_mod  # noqa: E402
import sender as sender_mod  # noqa: E402
from tests.e2e import wx_fixtures  # noqa: E402


# ---------------------------------------------------------------------------
# 假 Win32 / UIA / 剪贴板环境（带并发临界区重叠监控）
# ---------------------------------------------------------------------------
class _CriticalMonitor:
    def __init__(self):
        self._lock = threading.Lock()
        self._active: dict[int, list[str]] = {}
        self.violations: list[tuple] = []

    @contextmanager
    def section(self, name: str, delay_s: float = 0.01):
        tid = threading.get_ident()
        with self._lock:
            for other_tid, secs in self._active.items():
                if other_tid != tid and secs:
                    self.violations.append((name, tid, other_tid, secs[-1]))
                    break
            self._active.setdefault(tid, []).append(name)
        try:
            if delay_s > 0:
                time.sleep(delay_s)
            yield
        finally:
            with self._lock:
                secs = self._active.get(tid)
                if secs:
                    secs.pop()
                    if not secs:
                        self._active.pop(tid, None)


class _SimValuePattern:
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor):
        self._win = win
        self._mon = mon

    @property
    def Value(self):
        return self._win.input_text

    def SetValue(self, val: str):
        with self._mon.section("uia_input", 0.01):
            self._win.input_text = str(val or "")


class _SimCtrl:
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor, aid: str = "", name: str = "", cls: str = ""):
        self._win = win
        self._mon = mon
        self.AutomationId = aid
        if not isinstance(getattr(type(self), "Name", None), property):
            self.Name = name
        self.ClassName = cls
        self.ControlTypeName = "Control"

    def Exists(self, _t=0.2):
        return True

    def SetFocus(self):
        with self._mon.section("uia_input", 0.005):
            self._win.state["focused"] = self._win.hwnd

    def Click(self):
        with self._mon.section("uia_input", 0.01):
            self._win.state["focused"] = self._win.hwnd

    def SendKeys(self, keys: str, waitTime: float = 0.05):
        with self._mon.section("sendkeys", 0.01):
            if "{Delete}" in keys:
                self._win.input_text = ""
                self._win.staged_media = False
            elif "{Ctrl}v" in keys:
                if self._win.state.get("clipboard"):
                    self._win.staged_media = True
            elif "{Enter}" in keys:
                self._win.commit_send()

    def GetChildren(self):
        return []

    def GetValuePattern(self):
        return _SimValuePattern(self._win, self._mon)

    def GetInvokePattern(self):
        ctrl = self

        class _Inv:
            def Invoke(self):
                ctrl.Click()

        return _Inv()


class _SimSendBtn(_SimCtrl):
    def Exists(self, _t=0.2):
        return bool(self._win.input_text.strip() or self._win.staged_media)

    def Click(self):
        with self._mon.section("uia_input", 0.01):
            self._win.state["focused"] = self._win.hwnd
            self._win.commit_send()


class _SimSessionItem(_SimCtrl):
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor, username: str, name: str):
        super().__init__(win, mon, aid=f"session_item_{username}", name=name, cls="mmui::SessionCell")
        self.username = username

    def Click(self):
        with self._mon.section("uia_input", 0.01):
            self._win.current_chat_name = self.Name
            self._win.current_chat_username = self.username
            self._win.open_clicks.append((self._win.hwnd, self.username))


class _SimSessionList(_SimCtrl):
    def Exists(self, _t=0.2):
        return self._win.gate_active

    def GetChildren(self):
        return [
            _SimSessionItem(self._win, self._mon, u, n)
            for u, n in self._win.sessions
        ]


class _SimSearchValuePattern:
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor):
        self._win = win
        self._mon = mon

    @property
    def Value(self):
        return self._win.search_query

    def SetValue(self, val: str):
        with self._mon.section("uia_input", 0.01):
            self._win.search_query = str(val or "")
            self._win.search_open = bool(self._win.search_query)


class _SimSearchBox(_SimCtrl):
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor):
        cls = "Edit" if win.client_type == "3x" else "mmui::XValidatorTextEdit"
        super().__init__(win, mon, aid="search_input", name="搜索", cls=cls)
        self.ControlTypeName = "EditControl"
        self.BoundingRectangle = types.SimpleNamespace(left=60, top=20, right=240, bottom=48)

    def Exists(self, _t=0.2):
        return self._win.client_type == "3x" or self._win.gate_active

    def Click(self):
        with self._mon.section("uia_input", 0.01):
            self._win.state["focused"] = self._win.hwnd
            self._win.search_focused = True

    def GetValuePattern(self):
        return _SimSearchValuePattern(self._win, self._mon)


class _SimSearchItem(_SimCtrl):
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor, username: str, name: str):
        super().__init__(win, mon, aid=f"search_item_{username}", name=name, cls="mmui::SearchItemCell")
        self.username = username

    def Click(self):
        with self._mon.section("uia_input", 0.01):
            self._win.current_chat_name = self.Name
            self._win.current_chat_username = self.username
            self._win.search_open = False
            self._win.search_focused = False
            self._win.search_query = ""
            self._win.open_clicks.append((self._win.hwnd, self.username))


class _SimSearchNetworkItem(_SimCtrl):
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor):
        super().__init__(win, mon, aid="search_network_item", name=f"搜索网络结果 {win.search_query}")

    def Click(self):
        with self._mon.section("uia_input", 0.01):
            self._win.current_chat_name = "搜一搜"
            self._win.current_chat_username = ""


class _SimSearchList(_SimCtrl):
    def Exists(self, _t=0.2):
        ready = self._win.client_type == "3x" or self._win.gate_active
        return ready and self._win.search_open and bool(self._win.search_query)

    def GetChildren(self):
        if not self.Exists():
            return []
        q = (self._win.search_query or "").strip()
        items = [
            _SimSearchItem(self._win, self._mon, u, n)
            for u, n in self._win.sessions
            if not q or q in n
        ]
        items.append(_SimSearchNetworkItem(self._win, self._mon))
        return items


class _SimChatInputView(_SimCtrl):
    def ButtonControl(self, **_kw):
        return _SimSendBtn(self._win, self._mon, name="发送", cls="mmui::XOutlineButton")


class _SimInputField(_SimCtrl):
    def __init__(self, win: "_SimWin", mon: _CriticalMonitor):
        cls = "Edit" if win.client_type == "3x" else "mmui::ChatInputField"
        super().__init__(win, mon, cls=cls)
        self.ControlTypeName = "EditControl"
        self.BoundingRectangle = types.SimpleNamespace(left=320, top=460, right=780, bottom=580)

    @property
    def Name(self):
        if self._win.client_type == "3x":
            return self._win.current_chat_name or "输入"
        return self._win.current_chat_name


class _SimRoot(_SimCtrl):
    def GetChildren(self):
        if self._win.client_type == "3x":
            return [
                _SimSearchBox(self._win, self._mon),
                _SimSearchList(self._win, self._mon, aid="search_list"),
                _SimInputField(self._win, self._mon),
                _SimSendBtn(self._win, self._mon, name="发送(S)", cls="Button"),
            ]
        if not self._win.gate_active:
            return []
        return [
            _SimCtrl(self._win, self._mon, aid="MainView", cls="mmui::MainView"),
            _SimSearchBox(self._win, self._mon),
            _SimSearchList(self._win, self._mon, aid="search_list"),
            _SimCtrl(self._win, self._mon, cls="mmui::ChatInputView"),
            _SimCtrl(self._win, self._mon, cls="mmui::ChatInputField"),
        ]

    def GroupControl(self, AutomationId="", ClassName="", **_kw):
        if self._win.client_type == "3x":
            null = _SimCtrl(self._win, self._mon)
            null.Exists = lambda _t=0.2: False
            return null
        if AutomationId == "MainView":
            return _SimCtrl(self._win, self._mon, aid="MainView", cls="mmui::MainView")
        if ClassName == "mmui::ChatInputView":
            return _SimChatInputView(self._win, self._mon, cls="mmui::ChatInputView")
        null = _SimCtrl(self._win, self._mon)
        null.Exists = lambda _t=0.2: False
        return null

    def ListControl(self, AutomationId="", Name="", **_kw):
        if AutomationId == "search_list" or (self._win.client_type == "3x" and Name in ("搜索结果", "Search Results")):
            return _SimSearchList(self._win, self._mon, aid="search_list")
        if AutomationId == "session_list":
            return _SimSessionList(self._win, self._mon, aid="session_list")
        null = _SimCtrl(self._win, self._mon)
        null.Exists = lambda _t=0.2: False
        return null

    def EditControl(self, AutomationId="", ClassName="", Name="", **_kw):
        if (
            AutomationId in ("search_input", "search_field", "search_edit")
            or ClassName == "mmui::XValidatorTextEdit"
            or Name in ("搜索", "Search")
        ):
            return _SimSearchBox(self._win, self._mon)
        if ClassName == "mmui::ChatInputField" or (self._win.client_type == "3x" and Name in ("输入", "Input")):
            return _SimInputField(self._win, self._mon)
        null = _SimCtrl(self._win, self._mon)
        null.Exists = lambda _t=0.2: False
        return null

    def ButtonControl(self, Name="", **_kw):
        if self._win.client_type == "3x" and Name in ("发送(S)", "发送"):
            return _SimSendBtn(self._win, self._mon, name=Name, cls="Button")
        null = _SimCtrl(self._win, self._mon)
        null.Exists = lambda _t=0.2: False
        return null


class _SimWin:
    def __init__(self, hwnd: int, pid: int, account: str, sessions: list[tuple[str, str]],
                 state: dict, mon: _CriticalMonitor, on_commit=None, client_type: str = "4x"):
        self.hwnd = hwnd
        self.pid = pid
        self.account = account
        self.sessions = sessions
        self.state = state
        self.mon = mon
        self.on_commit = on_commit
        self.client_type = client_type
        self.gate_active = (client_type == "3x")
        self.iconic = False
        self.visible = True
        self.search_focused = False
        self.search_query = ""
        self.search_open = False
        self.current_chat_name = ""
        self.current_chat_username = ""
        self.input_text = ""
        self.staged_media = False
        self.open_clicks: list[tuple[int, str]] = []
        self.sent: list[tuple[str, str, bool]] = []

    def commit_send(self):
        txt = self.input_text
        has_media = self.staged_media
        uname = self.current_chat_username
        self.input_text = ""
        self.staged_media = False
        if uname:
            self.sent.append((uname, txt, has_media))
            if self.on_commit:
                self.on_commit(self, uname, txt, has_media)


# ---------------------------------------------------------------------------
# 1. F3: 多窗口枚举
# ---------------------------------------------------------------------------
class TestFindWeChatWindows(unittest.TestCase):
    def test_zero_one_and_multiple_windows_sorting_and_iconic_restore(self):
        # 0 个窗口
        fake_w32 = types.SimpleNamespace(
            EnumWindows=lambda cb, _: None,
            GetClassName=lambda h: "",
            GetWindowText=lambda h: "",
            GetWindowRect=lambda h: (0, 0, 0, 0),
            IsIconic=lambda h: False,
            ShowWindow=lambda h, cmd: True,
        )
        with mock.patch.object(sender_mod, "win32gui", fake_w32):
            self.assertEqual(sender_mod.find_wechat_windows(), [])
            self.assertIsNone(sender_mod.find_wechat_window())

        # 多窗口 + 工具窗 + 非微信 + 小窗 + 最小化窗 + 等面积按 hwnd 升序
        windows_data = {
            101: ("Qt51514QWindowIcon", "微信", (0, 0, 800, 600), False),        # 480000
            105: ("Qt624QWindowIcon", "WeChat", (0, 0, 800, 600), False),      # 480000 (hwnd > 101)
            102: ("Qt51514QWindowIcon", "Weixin", (0, 0, 1000, 700), True),    # iconic 160x28 -> restore后 700000
            103: ("Qt51514QWindowTool", "微信", (0, 0, 900, 900), False),      # QWindowTool 必须过滤
            104: ("Chrome_WidgetWin_1", "微信网页版", (0, 0, 900, 900), False), # 非 QWindowIcon 过滤
            106: ("Qt51514QWindowIcon", "记事本", (0, 0, 900, 900), False),    # 标题不含微信过滤
            107: ("Qt51514QWindowIcon", "微信", (0, 0, 150, 150), False),      # 过小且非 iconic 过滤
        }
        pids = {101: 4001, 105: 4005, 102: 4002}
        restored = []

        def enum_windows(cb, extra):
            for h in windows_data:
                cb(h, extra)

        def get_rect(h):
            _, _, rect, iconic = windows_data[h]
            if iconic:
                return (0, 0, 160, 28)
            return rect

        def show_window(h, cmd):
            cls, title, rect, _ = windows_data[h]
            windows_data[h] = (cls, title, rect, False)
            restored.append((h, cmd))
            return True

        fake_w32_multi = types.SimpleNamespace(
            EnumWindows=enum_windows,
            GetClassName=lambda h: windows_data[h][0],
            GetWindowText=lambda h: windows_data[h][1],
            GetWindowRect=get_rect,
            IsIconic=lambda h: windows_data[h][3],
            ShowWindow=show_window,
        )
        fake_w32con = types.SimpleNamespace(SW_RESTORE=9)
        fake_proc = types.SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, pids.get(h, 0)))

        with mock.patch.object(sender_mod, "win32gui", fake_w32_multi), \
                mock.patch.object(sender_mod, "win32con", fake_w32con), \
                mock.patch.object(sender_mod, "win32process", fake_proc), \
                mock.patch.object(sender_mod.time, "sleep"):
            # restore=False, include_iconic=False -> 跳过 102
            res_no_restore = sender_mod.find_wechat_windows(restore=False, include_iconic=False)
            self.assertEqual([w["hwnd"] for w in res_no_restore], [101, 105])
            self.assertEqual(restored, [])

            # restore=False, include_iconic=True -> 保留 102 但不弹窗
            res_inc_iconic = sender_mod.find_wechat_windows(restore=False, include_iconic=True)
            self.assertEqual([w["hwnd"] for w in res_inc_iconic], [101, 105, 102])
            self.assertEqual(restored, [])

            # restore=True -> 恢复 102（面积最大 700000），排序为 [102, 101, 105]
            res_restore = sender_mod.find_wechat_windows(restore=True)
            self.assertEqual([w["hwnd"] for w in res_restore], [102, 101, 105])
            self.assertEqual([w["pid"] for w in res_restore], [4002, 4001, 4005])
            self.assertEqual(res_restore[0]["area"], 700000)
            self.assertEqual(res_restore[0]["rect"], (0, 0, 1000, 700))
            self.assertEqual(restored, [(102, 9)])
            # find_wechat_window 向后兼容返回最大窗 hwnd
            self.assertEqual(sender_mod.find_wechat_window(restore=True), 102)

    def test_find_wechat_windows_supports_3x_and_4x_with_client_type(self):
        windows_data = {
            201: ("WeChatMainWndForPC", "微信", (0, 0, 900, 650), False),     # 585000 (3x)
            202: ("Qt51514QWindowIcon", "Weixin", (0, 0, 800, 600), False),    # 480000 (4x)
            203: ("Qt51514QWindowIcon", "微信", (0, 0, 400, 400), False),      # same pid as 202 -> deduped
            204: ("Qt51514QWindowTool", "微信", (0, 0, 950, 950), False),      # excluded tool window
        }
        pids = {201: 6001, 202: 6002, 203: 6002, 204: 6002}
        fake_w32 = types.SimpleNamespace(
            EnumWindows=lambda cb, extra: [cb(h, extra) for h in windows_data],
            GetClassName=lambda h: windows_data[h][0],
            GetWindowText=lambda h: windows_data[h][1],
            GetWindowRect=lambda h: windows_data[h][2],
            IsIconic=lambda h: windows_data[h][3],
            ShowWindow=lambda h, cmd: True,
        )
        fake_proc = types.SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, pids.get(h, 0)))
        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32process", fake_proc):
            wins = sender_mod.find_wechat_windows(restore=False)
        self.assertEqual([w["hwnd"] for w in wins], [201, 202])
        self.assertEqual(wins[0]["client_type"], "3x")
        self.assertEqual(wins[1]["client_type"], "4x")
        self.assertEqual(sender_mod.detect_wechat_client_type("WeChatMainWndForPC"), "3x")
        self.assertEqual(sender_mod.detect_wechat_client_type("Qt624QWindowIcon"), "4x")
        self.assertEqual(sender_mod.detect_wechat_client_type("Qt51514QWindowToolSaveBits"), "")


# ---------------------------------------------------------------------------
# 2. F3: 密码学 PID↔Account 绑定、多在线账号、get_db 防篡改与联系人校验
# ---------------------------------------------------------------------------
class TestCryptographicAccountBinding(unittest.TestCase):
    def setUp(self):
        contacts_mod.clear_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.wxdir = self.tmp.name
        self.acc_a = "wxid_dual_a_1111"
        self.acc_b = "wxid_dual_b_2222"
        self.acc_c = "wxid_offline_c_3333"
        self.key_a = "11" * 32
        self.key_b = "22" * 32
        self.key_c = "33" * 32

        # 刻意将离线账号 acc_c 的 mtime 设为最新，acc_b 的 mtime 设得比 acc_a 更旧（倒挂）
        wx_fixtures.build_mock_account_dbs(
            self.wxdir, self.acc_a, "wxid_dual_a", "账号甲", self.key_a,
            groups=[{"username": "101@chatroom", "nick_name": "甲群"}],
            friends=[{"username": "wxid_fa", "nick_name": "甲好友"}],
            sessions=[{"username": "101@chatroom", "sort_timestamp": 100}, {"username": "wxid_fa", "sort_timestamp": 90}],
            mtime=2000.0,
        )
        wx_fixtures.build_mock_account_dbs(
            self.wxdir, self.acc_b, "wxid_dual_b", "账号乙", self.key_b,
            groups=[{"username": "201@chatroom", "nick_name": "乙群"}],
            friends=[{"username": "wxid_fb", "nick_name": "乙好友"}],
            sessions=[{"username": "201@chatroom", "sort_timestamp": 100}, {"username": "wxid_fb", "sort_timestamp": 90}],
            mtime=1000.0,
        )
        wx_fixtures.build_mock_account_dbs(
            self.wxdir, self.acc_c, "wxid_offline_c", "离线丙", self.key_c,
            groups=[{"username": "301@chatroom", "nick_name": "丙群"}],
            friends=[{"username": "wxid_fc", "nick_name": "丙好友"}],
            sessions=[{"username": "301@chatroom", "sort_timestamp": 100}],
            mtime=9000.0,
        )

    def tearDown(self):
        import shutil
        contacts_mod.clear_cache()
        for acct in (self.acc_a, self.acc_b, self.acc_c):
            shutil.rmtree(os.path.join(tempfile.gettempdir(), "wechatauto_db", acct), ignore_errors=True)
        self.tmp.cleanup()

    def test_bind_via_cfg_and_cipher_fallback_ignores_inverted_and_equal_mtimes(self):
        wins = [
            {"hwnd": 1001, "pid": 5001, "title": "微信A", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
            {"hwnd": 1002, "pid": 5002, "title": "微信B", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
            {"hwnd": 1003, "pid": 5001, "title": "微信A副窗", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 400, 400), "area": 160000},
            {"hwnd": 1999, "pid": 5999, "title": "未登录微信", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
        ]

        # 1) cfg 路径：5001 -> key_a, 5002 -> key_b, 5999 -> 错误主密钥 ff*32（必须保持 unbound）
        cfg_calls = []

        def fake_cfg(pid: int):
            cfg_calls.append(pid)
            if pid == 5001:
                return (self.key_a, 0, "wxid_dual_a")
            if pid == 5002:
                return (self.key_b, 0, "wxid_dual_b")
            if pid == 5999:
                return ("ff" * 32, 0, "wxid_offline_c")  # 即使 cfg_wxid 伪装成丙，HMAC 不通过绝不能绑定
            return None

        with mock.patch.object(_wxdb, "extract_master_key_from_cfg", side_effect=fake_cfg), \
                mock.patch.object(_wxdb.WeChatDB, "_collect_key_candidates", return_value=set()):
            bound = sender_mod.bind_wechat_instances(db_dir=self.wxdir, windows=wins)

        # 同一 PID 5001 只探测一次
        self.assertEqual(sorted(cfg_calls), [5001, 5002, 5999])
        by_hwnd = {b["hwnd"]: b for b in bound}
        self.assertTrue(by_hwnd[1001]["bound"])
        self.assertEqual(by_hwnd[1001]["account"], self.acc_a)
        self.assertEqual(by_hwnd[1001]["nickname"], "账号甲")
        self.assertEqual(by_hwnd[1001]["bind_source"], "cfg_master_key")

        self.assertTrue(by_hwnd[1002]["bound"])
        self.assertEqual(by_hwnd[1002]["account"], self.acc_b)
        self.assertEqual(by_hwnd[1002]["nickname"], "账号乙")

        # 共享 PID 5001 的副窗复用同一次绑定结果
        self.assertTrue(by_hwnd[1003]["bound"])
        self.assertEqual(by_hwnd[1003]["account"], self.acc_a)

        # Rogue PID 5999 绝不能错误绑定
        self.assertFalse(by_hwnd[1999]["bound"])
        self.assertIsNone(by_hwnd[1999]["account"])
        self.assertEqual(by_hwnd[1999]["bind_source"], "none")

        # 2) 把所有账号 .db mtime 设为完全相等，且 cfg 返回 None / 不可信密钥，验证 Config.Cipher 回退 + per-PID fresh seen
        for root_dir, _, files in os.walk(self.wxdir):
            for fn in files:
                if fn.endswith(".db"):
                    os.utime(os.path.join(root_dir, fn), (5000.0, 5000.0))

        seen_sizes = []

        def fake_collect(self_db, pid: int, seen: set):
            # 每个 PID 必须传入全新的空 seen 集合
            seen_sizes.append((pid, len(seen)))
            if pid == 5001:
                master = bytes.fromhex(self.key_a)
                db_sub = os.path.join(self.wxdir, self.acc_a, "db_storage", "contact.db")
            elif pid == 5002:
                master = bytes.fromhex(self.key_b)
                db_sub = os.path.join(self.wxdir, self.acc_b, "db_storage", "contact.db")
            else:
                return set()
            with open(db_sub, "rb") as f:
                p1 = f.read(_wxdb.PAGE_SZ)
            cand = _wxdb._pbkdf2(master, p1[:16], 256000)
            seen.add(cand)
            return {(cand, None)}

        contacts_mod.clear_cache()
        with mock.patch.object(_wxdb, "extract_master_key_from_cfg", return_value=None), \
                mock.patch.object(_wxdb.WeChatDB, "_collect_key_candidates", autospec=True, side_effect=fake_collect):
            bound2 = contacts_mod.bind_wechat_instances(db_dir=self.wxdir, windows=wins[:2])

        self.assertEqual(seen_sizes, [(5001, 0), (5002, 0)])
        self.assertEqual(bound2[0]["account"], self.acc_a)
        self.assertEqual(bound2[0]["bind_source"], "cipher_scan")
        self.assertEqual(bound2[1]["account"], self.acc_b)
        self.assertEqual(bound2[1]["bind_source"], "cipher_scan")

    def test_bind_cfg_none_wxid_does_not_become_literal_none(self):
        wins = [
            {"hwnd": 1001, "pid": 5001, "title": "微信A", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
            {"hwnd": 1002, "pid": 5002, "title": "微信B", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
        ]

        def fake_cfg(pid: int):
            if pid == 5001:
                return (self.key_a, 0, None)
            if pid == 5002:
                return (self.key_b, 0, "wxid_unverified_alias")
            return None

        with mock.patch.object(_wxdb, "extract_master_key_from_cfg", side_effect=fake_cfg), \
                mock.patch.object(_wxdb.WeChatDB, "_collect_key_candidates", return_value=set()):
            bound = contacts_mod.bind_wechat_instances(db_dir=self.wxdir, windows=wins)

        by_hwnd = {b["hwnd"]: b for b in bound}
        self.assertTrue(by_hwnd[1001]["bound"])
        self.assertEqual(by_hwnd[1001]["account"], self.acc_a)
        self.assertEqual(by_hwnd[1001]["wxid"], "wxid_dual_a")
        self.assertNotEqual(by_hwnd[1001]["wxid"], "None")

        self.assertTrue(by_hwnd[1002]["bound"])
        self.assertEqual(by_hwnd[1002]["account"], self.acc_b)
        self.assertEqual(by_hwnd[1002]["wxid"], "wxid_dual_b")

    def test_list_local_accounts_get_contacts_validate_and_get_db_anti_mutation(self):
        wins = [
            {"hwnd": 2001, "pid": 6001, "title": "微信A", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
            {"hwnd": 2002, "pid": 6002, "title": "微信B", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000},
        ]

        def fake_cfg(pid: int):
            return {6001: (self.key_a, 0, "wxid_dual_a"), 6002: (self.key_b, 0, "wxid_dual_b")}.get(pid)

        with mock.patch.object(contacts_mod, "_resolve_db_dir", return_value=self.wxdir), \
                mock.patch.object(sender_mod, "find_wechat_windows", return_value=wins), \
                mock.patch.object(_wxdb, "extract_master_key_from_cfg", side_effect=fake_cfg), \
                mock.patch.object(_wxdb.WeChatDB, "_collect_key_candidates", return_value=set()), \
                mock.patch.object(_wxdb.WeChatDB, "_find_weixin_pids", return_value=[]):
            accs = contacts_mod.list_local_accounts()
            by_acc = {a["account"]: a for a in accs}
            self.assertTrue(by_acc[self.acc_a]["is_current"])
            self.assertEqual(by_acc[self.acc_a]["hwnd"], 2001)
            self.assertEqual(by_acc[self.acc_a]["pid"], 6001)
            self.assertTrue(by_acc[self.acc_b]["is_current"])
            self.assertEqual(by_acc[self.acc_b]["hwnd"], 2002)
            # 离线账号虽 mtime 最新但未登录，绝不能标 is_current=True
            self.assertFalse(by_acc[self.acc_c]["is_current"])
            self.assertIsNone(by_acc[self.acc_c]["hwnd"])

            # get_db(None) 优先选在线账号而非离线最新 mtime 的 acc_c
            db_default = contacts_mod.get_db(None)
            self.assertIn(db_default.account, (self.acc_a, self.acc_b))

            # get_contacts 与 validate_contacts 对两个在线账号均认可，拒绝离线账号 acc_c
            snap_calls = []

            def fake_snap(hwnd=None):
                snap_calls.append(hwnd)
                return {"available": True, "usernames": set(), "names": set()}

            with mock.patch.object(sender_mod, "get_live_session_snapshot", side_effect=fake_snap):
                ca = contacts_mod.get_contacts(self.acc_a, check_live_uia=True)
                cb = contacts_mod.get_contacts(self.acc_b, check_live_uia=True)

            self.assertEqual(snap_calls, [2001, 2002])
            self.assertTrue(ca["is_current_login"])
            self.assertTrue(cb["is_current_login"])

            va = contacts_mod.validate_contacts(self.acc_a, [{"name": "甲好友", "username": "wxid_fa"}])
            vb = contacts_mod.validate_contacts(self.acc_b, [{"name": "乙好友", "username": "wxid_fb"}])
            # 离线未解密账号 -> WRONG_ACCOUNT
            vc_unkeyed = contacts_mod.validate_contacts(self.acc_c, [{"name": "丙群", "username": "301@chatroom"}])
            self.assertTrue(va["ok"])
            self.assertTrue(vb["ok"])
            self.assertFalse(vc_unkeyed["ok"])
            self.assertEqual(vc_unkeyed["invalid"][0]["code"], "WRONG_ACCOUNT")

            # 若离线账号已有本地缓存密钥，get_contacts 应标 is_current_login=False 且 validate 仍拒绝
            contacts_mod.clear_cache()
            _wxdb.WeChatDB(db_dir=self.wxdir, account=self.acc_c, master_key=self.key_c)
            cc = contacts_mod.get_contacts(self.acc_c)
            self.assertFalse(cc["is_current_login"])
            vc_keyed = contacts_mod.validate_contacts(self.acc_c, [{"name": "丙群", "username": "301@chatroom"}])
            self.assertFalse(vc_keyed["ok"])
            self.assertEqual(vc_keyed["invalid"][0]["code"], "WRONG_ACCOUNT")

            # 0 窗口时全部非 current
            with mock.patch.object(sender_mod, "find_wechat_windows", return_value=[]):
                accs_zero = contacts_mod.list_local_accounts()
                self.assertTrue(all(not a["is_current"] for a in accs_zero))

        # get_db 防静默切账号保护：当 WeChatDB 暗中把 self.account 改写成其他账号时必须抛 RuntimeError
        contacts_mod.clear_cache()

        class _MutatingWeChatDB:
            def __init__(self, db_dir=None, account=None, master_key=None):
                self.account = self_other = "wxid_other_9999"
                self.db_dir = db_dir

        with mock.patch.object(contacts_mod, "_import_wechatauto", return_value=(_MutatingWeChatDB, lambda db_dir=None: [])), \
                mock.patch.object(contacts_mod, "_resolve_db_dir", return_value=self.wxdir):
            with self.assertRaises(RuntimeError):
                contacts_mod.get_db(self.acc_c)


# ---------------------------------------------------------------------------
# 3. F4: clipboard 锁与重试 + SendEngine 并发互斥与 DB 隔离
# ---------------------------------------------------------------------------
class TestSendEngineAndClipboardConcurrency(unittest.TestCase):
    def test_clipboard_lock_retry_and_no_close_on_open_failure(self):
        self.assertIs(sender_mod.INTERACTION_LOCK, clipboard_mod.INTERACTION_LOCK)

        calls = []
        open_attempts = {"n": 0}

        def open_cb():
            open_attempts["n"] += 1
            calls.append(("open", open_attempts["n"]))
            if open_attempts["n"] == 1:
                raise OSError("clipboard busy")

        fake_cb = types.SimpleNamespace(
            OpenClipboard=open_cb,
            EmptyClipboard=lambda: calls.append(("empty",)),
            SetClipboardData=lambda fmt, data: calls.append(("set", fmt, len(data))),
            CloseClipboard=lambda: calls.append(("close",)),
        )
        fake_w32con = types.SimpleNamespace(CF_DIB=8, CF_HDROP=15)

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
            tf.write(b"hello")
            fpath = tf.name
        try:
            with mock.patch.object(clipboard_mod, "win32clipboard", fake_cb), \
                    mock.patch.object(clipboard_mod, "win32con", fake_w32con), \
                    mock.patch.object(clipboard_mod.time, "sleep"):
                ok = clipboard_mod.set_files([fpath])
            self.assertTrue(ok)
            self.assertEqual([c[0] for c in calls], ["open", "open", "empty", "set", "close"])

            # 全部 OpenClipboard 失败时不得调用 CloseClipboard
            calls.clear()
            fake_cb_fail = types.SimpleNamespace(
                OpenClipboard=mock.Mock(side_effect=OSError("locked")),
                EmptyClipboard=lambda: calls.append(("empty",)),
                SetClipboardData=lambda fmt, data: calls.append(("set",)),
                CloseClipboard=lambda: calls.append(("close",)),
            )
            with mock.patch.object(clipboard_mod, "win32clipboard", fake_cb_fail), \
                    mock.patch.object(clipboard_mod, "win32con", fake_w32con), \
                    mock.patch.object(clipboard_mod.time, "sleep"):
                self.assertFalse(clipboard_mod.set_files([fpath], retries=2))
                clipboard_mod.clear(retries=2)
            self.assertEqual(calls, [])
        finally:
            os.remove(fpath)

    def test_verify_in_db_and_media_use_bound_account_not_default_wechatdb(self):
        # SendEngine.__new__ 兼容性（M1 test_r1_findability 依赖）
        bare = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        bare.hwnd = 12345
        bare.root = None
        bare.should_stop = lambda: False
        self.assertIs(bare._lock(), sender_mod.INTERACTION_LOCK)

        # 两个账号的假 DB：即使 WeChatDB() 默认会返回错误的库，SendEngine 也必须查自己绑定的 account
        class _FakeDB:
            def __init__(self, account, msgs):
                self.account = account
                self._msgs = msgs

            def get_messages(self, username, limit=6):
                return self._msgs.get(username, [])[:limit]

        db_a = _FakeDB("acc_a", {"u_target": [{"content": "来自A的消息", "type": "文本"}, {"type": "图片"}]})
        db_b = _FakeDB("acc_b", {"u_target": [{"content": "来自B的消息", "type": "文本"}, {"type": "文件"}]})

        eng_a = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng_a.account = "acc_a"
        eng_a.db_dir = None
        eng_a.db = None
        eng_a.should_stop = lambda: False

        eng_b = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng_b.account = "acc_b"
        eng_b.db_dir = None
        eng_b.db = None
        eng_b.should_stop = lambda: False

        seen_accounts = []

        def fake_get_db(account=None):
            seen_accounts.append(account)
            return {"acc_a": db_a, "acc_b": db_b}[account]

        with mock.patch.object(contacts_mod, "get_db", side_effect=fake_get_db), \
                mock.patch("wechatauto.WeChatDB", side_effect=AssertionError("不得调用无参 WeChatDB()")):
            self.assertTrue(eng_a.verify_in_db("u_target", "来自A的消息", timeout=1.0))
            self.assertFalse(eng_a.verify_in_db("u_target", "来自B的消息", timeout=0.1))
            self.assertTrue(eng_b.verify_in_db("u_target", "来自B的消息", timeout=1.0))
            self.assertTrue(eng_a.verify_media_in_db("u_target", kind="image", timeout=1.0))
            self.assertFalse(eng_a.verify_media_in_db("u_target", kind="file", timeout=0.1))
            self.assertTrue(eng_b.verify_media_in_db("u_target", kind="file", timeout=1.0))

        self.assertEqual(seen_accounts, ["acc_a", "acc_a", "acc_b", "acc_a", "acc_a", "acc_b"])

    def test_two_threads_concurrent_send_zero_overlap_and_lock_released_during_verify_and_sleeps(self):
        mon = _CriticalMonitor()
        shared_state = {"foreground": 0, "focused": 0, "clipboard": None}
        messages_by_acc: dict[str, dict[str, list[dict]]] = {"acc_a": {}, "acc_b": {}}

        def on_commit(win: _SimWin, uname: str, txt: str, has_media: bool):
            lst = messages_by_acc[win.account].setdefault(uname, [])
            if has_media:
                lst.append({"type": "图片", "content": "[图片]"})
            if txt:
                lst.append({"type": "文本", "content": txt})

        win_a = _SimWin(101, 7001, "acc_a", [("ua_1", "群甲1"), ("ua_2", "群甲2")], shared_state, mon, on_commit)
        win_b = _SimWin(202, 7002, "acc_b", [("ub_1", "群乙1"), ("ub_2", "群乙2")], shared_state, mon, on_commit)
        by_hwnd = {101: win_a, 202: win_b}

        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h in by_hwnd,
            IsIconic=lambda h: by_hwnd[h].iconic,
            ShowWindow=lambda h, cmd: _with_fg(mon, h, shared_state),
            SetForegroundWindow=lambda h: _with_fg(mon, h, shared_state),
            BringWindowToTop=lambda h: _with_fg(mon, h, shared_state),
            GetForegroundWindow=lambda: shared_state["foreground"],
            IsWindowVisible=lambda h: by_hwnd[h].visible,
        )
        fake_w32con = types.SimpleNamespace(
            SW_RESTORE=9, SW_SHOW=5, SW_SHOWNORMAL=1, CF_DIB=8, CF_UNICODETEXT=13, CF_HDROP=15
        )

        def open_cb():
            mon._lock  # 触发 OpenClipboard 进入监控
            tid = threading.get_ident()
            with mon._lock:
                for ot, secs in mon._active.items():
                    if ot != tid and secs:
                        mon.violations.append(("clipboard", tid, ot, secs[-1]))
                mon._active.setdefault(tid, []).append("clipboard")

        def close_cb():
            tid = threading.get_ident()
            with mon._lock:
                secs = mon._active.get(tid)
                if secs:
                    secs.pop()
                    if not secs:
                        mon._active.pop(tid, None)

        fake_cb = types.SimpleNamespace(
            OpenClipboard=open_cb,
            EmptyClipboard=lambda: shared_state.__setitem__("clipboard", None),
            SetClipboardData=lambda fmt, data: shared_state.__setitem__("clipboard", (fmt, len(data))),
            CloseClipboard=close_cb,
        )

        class _FakeAuto:
            @staticmethod
            def ControlFromHandle(h):
                return _SimRoot(by_hwnd[h], mon)

            @staticmethod
            def SendKeys(keys, waitTime=0.05):
                with mon.section("sendkeys", 0.01):
                    return None

        import wechatauto.accessibility as _acc

        def fake_wake(hwnds, set_flag=True, verify=True):
            with mon.section("gate_cache", 0.01):
                for h in hwnds:
                    by_hwnd[h].gate_active = True
            return True

        class _LiveDB:
            def __init__(self, acc):
                self.acc = acc

            def get_messages(self, uname, limit=6):
                return list(reversed(messages_by_acc[self.acc].get(uname, [])))[:limit]

        with tempfile.NamedTemporaryFile(suffix=".bmp", delete=False) as imgf:
            # 最小有效 BMP 头（14+40 字节）供 _image_to_dib 走无 Pillow 或 Pillow 路径
            imgf.write(b"BM" + (58).to_bytes(4, "little") + b"\x00\x00\x00\x00" + (54).to_bytes(4, "little"))
            imgf.write((40).to_bytes(4, "little") + (1).to_bytes(4, "little") + (1).to_bytes(4, "little"))
            imgf.write((1).to_bytes(2, "little") + (24).to_bytes(2, "little") + b"\x00" * 24 + b"\xff\xff\xff\x00")
            bmp_path = imgf.name

        # 显式验证：在 verify_in_db 阻塞期间，另一个线程能立即拿到 INTERACTION_LOCK
        entered_verify = threading.Event()
        allow_verify_finish = threading.Event()
        lock_free_during_verify = {"ok": False}

        orig_get_msgs_a = _LiveDB("acc_a")
        orig_get_msgs_b = _LiveDB("acc_b")

        class _BlockingDB_A(_LiveDB):
            def get_messages(self, uname, limit=6):
                if uname == "ua_1":
                    entered_verify.set()
                    allow_verify_finish.wait(timeout=3.0)
                return super().get_messages(uname, limit)

        db_map = {"acc_a": _BlockingDB_A("acc_a"), "acc_b": orig_get_msgs_b}
        results = {}
        errors = []

        def run_a():
            try:
                eng = sender_mod.SendEngine(hwnd=101, account="acc_a", db=db_map["acc_a"])
                results["a1"] = eng.send_to("群甲1", "A消息1", username="ua_1", media_path=bmp_path, media_kind="image")
                results["a2"] = eng.send_to("群甲2", "A消息2", username="ua_2")
            except Exception as exc:
                errors.append(("a", exc))

        def run_b():
            try:
                # 等 A 进入 verify_in_db 阻塞后，验证 INTERACTION_LOCK 已被释放
                if entered_verify.wait(timeout=3.0):
                    got = sender_mod.INTERACTION_LOCK.acquire(blocking=False)
                    lock_free_during_verify["ok"] = got
                    if got:
                        sender_mod.INTERACTION_LOCK.release()
                eng = sender_mod.SendEngine(hwnd=202, account="acc_b", db=db_map["acc_b"])
                results["b1"] = eng.send_to("群乙1", "B消息1", username="ub_1", media_path=bmp_path, media_kind="image")
                results["b2"] = eng.send_to("群乙2", "B消息2", username="ub_2")
            finally:
                allow_verify_finish.set()

        orig_sleep = time.sleep
        try:
            with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                    mock.patch.object(sender_mod, "win32con", fake_w32con), \
                    mock.patch.object(sender_mod, "auto", _FakeAuto), \
                    mock.patch.object(sender_mod, "init_com"), \
                    mock.patch.object(clipboard_mod, "win32clipboard", fake_cb), \
                    mock.patch.object(clipboard_mod, "win32con", fake_w32con), \
                    mock.patch.object(_acc, "wake", side_effect=fake_wake), \
                    mock.patch.object(sender_mod.time, "sleep", side_effect=lambda _s: orig_sleep(0.005)):
                ta = threading.Thread(target=run_a)
                tb = threading.Thread(target=run_b)
                ta.start()
                tb.start()
                ta.join(timeout=10.0)
                tb.join(timeout=10.0)
        finally:
            os.remove(bmp_path)

        self.assertEqual(errors, [])
        self.assertEqual(mon.violations, [])
        self.assertTrue(lock_free_during_verify["ok"], "verify_in_db 期间未释放 INTERACTION_LOCK")
        self.assertTrue(results["a1"]["ok"])
        self.assertTrue(results["a2"]["ok"])
        self.assertTrue(results["b1"]["ok"])
        self.assertTrue(results["b2"]["ok"])
        self.assertIsNone(shared_state["clipboard"])
        # 确保两条实例的消息绝未串台（media_first=True 先图后文）
        self.assertEqual([m["content"] for m in messages_by_acc["acc_a"]["ua_1"]], ["[图片]", "A消息1"])
        self.assertEqual([m["content"] for m in messages_by_acc["acc_a"]["ua_2"]], ["A消息2"])
        self.assertEqual([m["content"] for m in messages_by_acc["acc_b"]["ub_1"]], ["[图片]", "B消息1"])
        self.assertEqual([m["content"] for m in messages_by_acc["acc_b"]["ub_2"]], ["B消息2"])

    def test_wake_accessibility_releases_lock_during_retry_backoff(self):
        saw_unlocked = {"ok": False}

        def fake_sleep(sec):
            if sec == 1.0:
                got = sender_mod.INTERACTION_LOCK.acquire(blocking=False)
                if got:
                    saw_unlocked["ok"] = True
                    sender_mod.INTERACTION_LOCK.release()

        import wechatauto.accessibility as _acc

        with mock.patch.object(sender_mod, "ensure_window_visible", return_value=True), \
                mock.patch.object(_acc, "wake", return_value=True), \
                mock.patch.object(sender_mod, "_uia_ready", side_effect=[False, True]), \
                mock.patch.object(sender_mod.time, "sleep", side_effect=fake_sleep):
            ok = sender_mod.wake_accessibility(101, retries=2)
        self.assertTrue(ok)
        self.assertTrue(saw_unlocked["ok"])

    def test_custom_interaction_lock_used_in_uia_ready_and_zero_overlap(self):
        custom_lock = threading.RLock()
        mon = _CriticalMonitor()
        entered_uia_ready = threading.Event()
        allow_uia_ready_exit = threading.Event()
        custom_lock_busy_from_peer = {"busy": False}
        default_lock_free_from_peer = {"free": False}

        class _SlowRoot:
            def GroupControl(self, **_kw):
                class _G:
                    def Exists(self_g, _t=0.4):
                        with mon.section("_uia_ready:GroupControl", 0.02):
                            entered_uia_ready.set()
                            allow_uia_ready_exit.wait(timeout=3.0)
                            return True

                return _G()

        fake_auto = types.SimpleNamespace(
            ControlFromHandle=lambda _h: _SlowRoot(),
            SendKeys=lambda _k, waitTime=0.05: None,
        )
        import wechatauto.accessibility as _acc

        res = {}
        errors = []

        def run_wake():
            try:
                res["ok"] = sender_mod.wake_accessibility(101, retries=1, lock=custom_lock)
            except Exception as exc:
                errors.append(exc)

        def run_peer():
            try:
                if entered_uia_ready.wait(timeout=3.0):
                    # custom_lock 必须正在被 _uia_ready 持有；默认 INTERACTION_LOCK 不应被占用
                    got_custom = custom_lock.acquire(blocking=False)
                    custom_lock_busy_from_peer["busy"] = not got_custom
                    if got_custom:
                        custom_lock.release()
                    got_default = sender_mod.INTERACTION_LOCK.acquire(blocking=False)
                    default_lock_free_from_peer["free"] = got_default
                    if got_default:
                        sender_mod.INTERACTION_LOCK.release()
                    allow_uia_ready_exit.set()
                    with custom_lock:
                        with mon.section("B:SendKeys", 0.01):
                            pass
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(sender_mod, "ensure_window_visible", return_value=True), \
                mock.patch.object(_acc, "wake", return_value=True), \
                mock.patch.object(sender_mod, "auto", fake_auto):
            t1 = threading.Thread(target=run_wake)
            t2 = threading.Thread(target=run_peer)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertTrue(res.get("ok"))
        self.assertTrue(custom_lock_busy_from_peer["busy"], "_uia_ready 未持有传入的 custom_lock")
        self.assertTrue(default_lock_free_from_peer["free"], "_uia_ready 不应硬编码占用全局 INTERACTION_LOCK")
        self.assertEqual(mon.violations, [])

        # 同时验证 SendEngine(..., interaction_lock=custom_lock) 在 _ensure_uia 中也把 custom_lock 传给 _uia_ready
        seen_locks = []

        def spy_uia_ready(hwnd, timeout=5.0, need=3, lock=None):
            seen_locks.append(lock)
            return True

        with mock.patch.object(sender_mod, "init_com"), \
                mock.patch.object(sender_mod, "ensure_window_visible", return_value=True), \
                mock.patch.object(_acc, "wake", return_value=True), \
                mock.patch.object(sender_mod, "_uia_ready", side_effect=spy_uia_ready), \
                mock.patch.object(sender_mod, "auto", fake_auto):
            eng = sender_mod.SendEngine(hwnd=101, account="acc_x", interaction_lock=custom_lock)
        self.assertIs(eng._lock(), custom_lock)
        self.assertEqual(seen_locks, [custom_lock])

    def test_send_to_releases_interaction_lock_during_ensure_alive_retry_sleeps(self):
        mon = _CriticalMonitor()
        shared_state = {"foreground": 0, "focused": 0, "clipboard": None}
        messages_by_acc = {"acc_a": {}}

        def on_commit(win: _SimWin, uname: str, txt: str, has_media: bool):
            messages_by_acc[win.account].setdefault(uname, []).append({"type": "文本", "content": txt})

        win_a = _SimWin(101, 7001, "acc_a", [("ua_1", "群甲1")], shared_state, mon, on_commit)
        win_a.gate_active = True

        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h == 101,
            IsIconic=lambda h: False,
            ShowWindow=lambda h, cmd: True,
            SetForegroundWindow=lambda h: True,
            BringWindowToTop=lambda h: True,
            GetForegroundWindow=lambda: 101,
            IsWindowVisible=lambda h: True,
        )
        fake_w32con = types.SimpleNamespace(SW_RESTORE=9, SW_SHOW=5, SW_SHOWNORMAL=1)

        class _FakeAuto:
            @staticmethod
            def ControlFromHandle(_h):
                return _SimRoot(win_a, mon)

            @staticmethod
            def SendKeys(_k, waitTime=0.05):
                return None

        import wechatauto.accessibility as _acc

        eng = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng.hwnd = 101
        eng.account = "acc_a"
        eng.db_dir = None
        eng.db = types.SimpleNamespace(get_messages=lambda u, limit=6: list(reversed(messages_by_acc["acc_a"].get(u, [])))[:limit])
        eng.interaction_lock = sender_mod.INTERACTION_LOCK
        eng.root = _SimRoot(win_a, mon)
        eng._last_opened_username = None
        eng.last_open_error = None
        eng.last_session_error = None
        eng.should_stop = lambda: False

        entered_retry_sleep = threading.Event()
        allow_retry_continue = threading.Event()
        lock_free_during_ensure_alive = {"ok": False}

        def peer_probe():
            if entered_retry_sleep.wait(timeout=3.0):
                got = sender_mod.INTERACTION_LOCK.acquire(blocking=False)
                lock_free_during_ensure_alive["ok"] = got
                if got:
                    sender_mod.INTERACTION_LOCK.release()
                allow_retry_continue.set()

        orig_sleep = time.sleep

        def tracked_sleep(sec):
            if sec == 1.2:
                entered_retry_sleep.set()
                allow_retry_continue.wait(timeout=3.0)
                return
            orig_sleep(0.002)

        # 首轮 _uia_alive 返回 False，触发 ensure_alive() 重试与 time.sleep(1.2)，随后恢复为 True
        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32con", fake_w32con), \
                mock.patch.object(sender_mod, "auto", _FakeAuto), \
                mock.patch.object(sender_mod, "init_com"), \
                mock.patch.object(_acc, "wake", return_value=True), \
                mock.patch.object(eng, "_uia_alive", side_effect=[False, True]), \
                mock.patch.object(sender_mod.time, "sleep", side_effect=tracked_sleep):
            peer = threading.Thread(target=peer_probe)
            peer.start()
            res = eng.send_to("群甲1", "恢复后发送", username="ua_1", verify=True)
            peer.join(timeout=5.0)

        self.assertTrue(lock_free_during_ensure_alive["ok"], "send_to() 在 ensure_alive() 退避睡眠期间仍持有 INTERACTION_LOCK")
        self.assertTrue(res["ok"], res)
        self.assertEqual([m["content"] for m in messages_by_acc["acc_a"]["ua_1"]], ["恢复后发送"])

    def test_clipboard_set_text_cf_unicode_13_and_clear_if_owner(self):
        clip = {"data": None, "empty_calls": 0}
        fake_cb = types.SimpleNamespace(
            OpenClipboard=lambda: None,
            EmptyClipboard=lambda: (
                clip.__setitem__("data", None),
                clip.__setitem__("empty_calls", clip["empty_calls"] + 1),
            ),
            SetClipboardData=lambda fmt, data: clip.__setitem__("data", (fmt, data)),
            CloseClipboard=lambda: None,
        )
        # 刻意不提供 CF_UNICODETEXT 属性，验证 getattr(..., 13) 兜底
        fake_w32con = types.SimpleNamespace(CF_DIB=8, CF_HDROP=15)
        with mock.patch.object(clipboard_mod, "win32clipboard", fake_cb), \
                mock.patch.object(clipboard_mod, "win32con", fake_w32con):
            seq1 = clipboard_mod.set_text("测试群")
            self.assertIsInstance(seq1, int)
            self.assertEqual(clip["data"], (13, "测试群"))

            seq2 = clipboard_mod.set_text("另一个群")
            self.assertGreater(seq2, seq1)
            # 过期 seq1 不能误删 seq2 的剪贴板
            self.assertFalse(clipboard_mod.clear_if_owner(seq1))
            self.assertEqual(clip["data"], (13, "另一个群"))
            # 当前 owner seq2 可以安全清空
            self.assertTrue(clipboard_mod.clear_if_owner(seq2))
            self.assertIsNone(clip["data"])

    def test_wechat_3x_full_lifecycle_detection_uia_send_and_missing_db_fallback(self):
        mon = _CriticalMonitor()
        shared_state = {"foreground": 301, "focused": 301, "clipboard": None}
        win3 = _SimWin(301, 8001, "", [("3x_test@chatroom", "测试")], shared_state, mon, client_type="3x")

        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h == 301,
            GetClassName=lambda h: "WeChatMainWndForPC" if h == 301 else "",
            GetWindowRect=lambda h: (100, 100, 1000, 750),
            IsIconic=lambda h: False,
            ShowWindow=lambda h, cmd: True,
            SetForegroundWindow=lambda h: True,
            BringWindowToTop=lambda h: True,
            GetForegroundWindow=lambda: 301,
            IsWindowVisible=lambda h: True,
        )
        fake_w32con = types.SimpleNamespace(SW_RESTORE=9, SW_SHOW=5, SW_SHOWNORMAL=1, CF_UNICODETEXT=13)
        fake_auto = types.SimpleNamespace(
            ControlFromHandle=lambda h: _SimRoot(win3, mon) if h == 301 else None,
            SendKeys=lambda k, waitTime=0.05: None,
        )

        # SendEngine.__new__ 兼容 client_type 属性与 3.x 检测
        bare3 = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        bare3.hwnd = 301
        with mock.patch.object(sender_mod, "win32gui", fake_w32):
            self.assertEqual(bare3.client_type, "3x")

        # 3.x _uia_ready / wake_accessibility 无需 mmui::MainView 或 wechatauto.accessibility.wake
        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32con", fake_w32con), \
                mock.patch.object(sender_mod, "auto", fake_auto), \
                mock.patch.object(sender_mod, "init_com"), \
                mock.patch.object(sender_mod.time, "sleep"):
            self.assertTrue(sender_mod.wake_accessibility(301, retries=1))
            eng3 = sender_mod.SendEngine(hwnd=301, account=None)
            self.assertEqual(eng3.client_type, "3x")
            # 无 4.x DB 时，通过原生搜索打开「测试」并通过 header + input_is_empty 完成发送校验
            with mock.patch.object(eng3, "_get_db", side_effect=FileNotFoundError("no 4x db")):
                res = eng3.send_to("测试", "来自3x测试消息", username="3x_test@chatroom", verify=True)
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["cleared"])
            self.assertEqual(win3.sent, [("3x_test@chatroom", "来自3x测试消息", False)])

        # detect_wechat_version 支持 3.x WeChat.exe + [3.9.10.27]\WeChatWin.dll 目录结构
        with tempfile.TemporaryDirectory() as tmp:
            vdir = os.path.join(tmp, "[3.9.10.27]")
            os.makedirs(vdir, exist_ok=True)
            open(os.path.join(vdir, "WeChatWin.dll"), "wb").close()
            fake_proc = types.SimpleNamespace(
                info={"name": "WeChat.exe", "exe": os.path.join(tmp, "WeChat.exe")}
            )
            fake_psutil = types.SimpleNamespace(process_iter=lambda attrs=None: [fake_proc])
            with mock.patch.dict(sys.modules, {"psutil": fake_psutil}):
                self.assertEqual(sender_mod.detect_wechat_version(), "3.9.10.27")

    def test_click_control_zero_arg_click_and_ws_ex_transparent_restore(self):
        called = []

        class _StrictZeroArgCtrl:
            BoundingRectangle = types.SimpleNamespace(left=10, top=10, right=110, bottom=50)

            def Click(self):
                called.append("ok")

        # 确认零参数调用 Click（若传 simulateMove=False 会直接 TypeError）
        self.assertTrue(sender_mod._click_control(_StrictZeroArgCtrl(), hwnd=0))
        self.assertEqual(called, ["ok"])

        # 模拟 WS_EX_TRANSPARENT 摘除与 finally 还原
        events = []

        class _BoomCtrl:
            BoundingRectangle = types.SimpleNamespace(left=10, top=10, right=110, bottom=50)

            def Click(self):
                events.append("click_boom")
                raise RuntimeError("boom")

        with mock.patch.object(sender_mod, "_clear_transparent_chain", return_value=[(9001, 0x00080020)]) as m_clr, \
                mock.patch.object(sender_mod, "_restore_transparent_chain", side_effect=lambda s: events.append(("restore", s))):
            ok = sender_mod._click_control(_BoomCtrl(), hwnd=9000)
        self.assertFalse(ok)
        m_clr.assert_called_once_with(60, 30, target_hwnd=9000)
        self.assertEqual(events, ["click_boom", ("restore", [(9001, 0x00080020)])])


def _with_fg(mon: _CriticalMonitor, hwnd: int, shared_state: dict) -> bool:
    with mon.section("foreground", 0.01):
        shared_state["foreground"] = hwnd
        shared_state["focused"] = hwnd
    return True


# ---------------------------------------------------------------------------
# 4. doctor.run 多实例诊断
# ---------------------------------------------------------------------------
class TestDoctorMultiInstance(unittest.TestCase):
    def test_doctor_run_multi_instance_and_partial_bind_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            shot_dir = os.path.join(tmp, "shots")
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, "campaign.txt"), "w", encoding="utf-8") as f:
                f.write("# === 正文 ===\n你好\n")

            wins = [
                {"hwnd": 101, "pid": 8001, "title": "微信1", "rect": (0, 0, 800, 600), "area": 480000},
                {"hwnd": 102, "pid": 8002, "title": "微信2", "rect": (0, 0, 800, 600), "area": 480000},
            ]
            bindings_ok = [
                {"hwnd": 101, "pid": 8001, "title": "微信1", "account": "acc_1", "wxid": "wx1", "nickname": "一", "bind_source": "cfg_master_key", "bound": True},
                {"hwnd": 102, "pid": 8002, "title": "微信2", "account": "acc_2", "wxid": "wx2", "nickname": "二", "bind_source": "cfg_master_key", "bound": True},
            ]
            fake_accs = [
                {"account": "acc_1", "is_current": True, "hwnd": 101, "pid": 8001},
                {"account": "acc_2", "is_current": True, "hwnd": 102, "pid": 8002},
            ]

            with mock.patch.object(sender_mod, "init_com"), \
                    mock.patch.object(sender_mod, "find_wechat_windows", return_value=wins), \
                    mock.patch.object(sender_mod, "detect_wechat_version", return_value="4.2.0.13"), \
                    mock.patch.object(sender_mod, "wake_accessibility", return_value=True), \
                    mock.patch.object(sender_mod, "_uia_ready", return_value=True), \
                    mock.patch.object(contacts_mod, "bind_wechat_instances", return_value=bindings_ok), \
                    mock.patch.object(contacts_mod, "list_local_accounts", return_value=fake_accs), \
                    mock.patch.object(contacts_mod, "get_db", side_effect=lambda a=None: types.SimpleNamespace(account=a)), \
                    mock.patch.object(contacts_mod, "list_groups", return_value=[{"username": "1@chatroom"}]), \
                    mock.patch.object(contacts_mod, "list_friends", return_value=[{"username": "wxid_1"}]), \
                    mock.patch("wxdir.diagnose", return_value={"db_dir": tmp, "source": "auto", "source_cn": "自动探测", "accounts": fake_accs}):
                res = doctor_mod.run(data_dir, shot_dir)

            self.assertTrue(res["ok"])
            self.assertEqual(set(res.keys()), {"checks", "ok", "errors", "warnings", "summary", "at"})
            by_name = {c["name"]: c for c in res["checks"]}
            self.assertEqual(by_name["微信窗口"]["status"], "ok")
            self.assertEqual(len(by_name["微信窗口"]["instances"]), 2)
            self.assertEqual(by_name["控件树"]["status"], "ok")
            self.assertIn("2 个微信窗口", by_name["控件树"]["detail"])
            self.assertEqual(by_name["本地数据库"]["status"], "ok")
            self.assertIn("acc_1", by_name["本地数据库"]["detail"])
            self.assertIn("acc_2", by_name["本地数据库"]["detail"])

            # 部分窗口未绑定 -> WARN
            bindings_partial = [bindings_ok[0], {**bindings_ok[1], "account": None, "bound": False}]
            with mock.patch.object(sender_mod, "init_com"), \
                    mock.patch.object(sender_mod, "find_wechat_windows", return_value=wins), \
                    mock.patch.object(contacts_mod, "bind_wechat_instances", return_value=bindings_partial):
                w_res = doctor_mod._check_wechat_window()
            self.assertEqual(w_res["status"], "warn")
            self.assertIn("1/2", w_res["detail"])


class TestSilentSendAndTrayRestore(unittest.TestCase):
    def test_find_wechat_windows_discovers_and_restores_hidden_tray_window(self):
        state = {"visible": False, "iconic": False, "rect": (0, 0, 0, 0)}
        calls = []

        def show_window(h, cmd):
            calls.append((h, cmd))
            if cmd in (5, 9):
                state["visible"] = True
                state["rect"] = (0, 0, 900, 650)
            elif cmd == 0:
                state["visible"] = False
            return True

        fake_w32 = types.SimpleNamespace(
            EnumWindows=lambda cb, _: cb(201, None),
            GetClassName=lambda h: "Qt51514QWindowIcon",
            GetWindowText=lambda h: "微信",
            GetWindowRect=lambda h: state["rect"],
            IsIconic=lambda h: state["iconic"],
            IsWindowVisible=lambda h: state["visible"],
            ShowWindow=show_window,
        )
        fake_w32con = types.SimpleNamespace(SW_HIDE=0, SW_SHOW=5, SW_RESTORE=9)
        fake_proc = types.SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, 5555))

        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32con", fake_w32con), \
                mock.patch.object(sender_mod, "win32process", fake_proc), \
                mock.patch.object(sender_mod.time, "sleep"):
            # restore=False, include_iconic=True -> 发现托盘隐藏窗口但不弹窗
            hidden_found = sender_mod.find_wechat_windows(restore=False, include_iconic=True)
            self.assertEqual(len(hidden_found), 1)
            self.assertEqual(hidden_found[0]["hwnd"], 201)
            self.assertTrue(hidden_found[0]["is_hidden"])
            self.assertEqual(calls, [])

            # restore=True -> 唤醒托盘窗口并拿到正常尺寸
            restored = sender_mod.find_wechat_windows(restore=True)
            self.assertEqual(len(restored), 1)
            self.assertEqual(restored[0]["rect"], (0, 0, 900, 650))
            self.assertEqual(calls, [(201, 5), (201, 9)])

    def test_restore_window_state_handles_tray_iconic_and_background(self):
        events = []
        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h in (201, 999),
            GetForegroundWindow=lambda: 999,
            IsIconic=lambda h: False,
            IsWindowVisible=lambda h: False,
            ShowWindow=lambda h, cmd: events.append(("show", h, cmd)) or True,
            SetWindowPos=lambda h, after, *a: events.append(("pos", h, after)) or True,
            SetForegroundWindow=lambda h: events.append(("fg", h)) or True,
        )
        fake_w32con = types.SimpleNamespace(
            SW_HIDE=0, SW_MINIMIZE=6, HWND_BOTTOM=1,
            SWP_NOMOVE=2, SWP_NOSIZE=1, SWP_NOACTIVATE=16,
        )
        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32con", fake_w32con):
            # 1) 原来在托盘（was_visible=False）-> SW_HIDE + 恢复原前台 999
            st = sender_mod.capture_window_state(201)
            self.assertEqual(st, {"prev_fg": 999, "was_iconic": False, "was_visible": False})
            sender_mod.restore_window_state(201, st)
            self.assertEqual(events, [("show", 201, 0), ("fg", 999)])

            # 2) 原来最小化（was_visible=True, was_iconic=True）-> SW_MINIMIZE + 恢复 999
            events.clear()
            sender_mod.restore_window_state(201, {"prev_fg": 999, "was_iconic": True, "was_visible": True})
            self.assertEqual(events, [("show", 201, 6), ("fg", 999)])

            # 3) 原来可见但在用户窗口后面 -> HWND_BOTTOM + 恢复 999
            events.clear()
            sender_mod.restore_window_state(201, {"prev_fg": 999, "was_iconic": False, "was_visible": True})
            self.assertEqual(events, [("pos", 201, 1), ("fg", 999)])

    def test_send_to_silent_mode_restores_window_before_db_verify_and_on_error(self):
        import settings as settings_mod
        self.assertTrue(settings_mod.DEFAULTS["silent_send"])
        self.assertIn("silent_send", settings_mod.SCHEMA_KEYS)

        eng = object.__new__(sender_mod.SendEngine)
        eng.hwnd = 201
        eng.account = "acc_a"
        eng.db = None
        eng.db_dir = None
        eng.interaction_lock = sender_mod.threading.RLock()
        eng.should_stop = lambda: False
        eng.silent_send = True
        eng._client_type = "4x"
        eng._last_opened_username = None
        eng.last_open_error = None
        eng.last_open_reason = None
        eng.last_session_error = None

        order = []
        with mock.patch.object(sender_mod, "capture_window_state", return_value={"prev_fg": 999, "was_iconic": False, "was_visible": False}), \
                mock.patch.object(sender_mod, "restore_window_state", side_effect=lambda *a, **k: order.append("restore")), \
                mock.patch.object(eng, "ensure_alive", side_effect=lambda: order.append("ensure")), \
                mock.patch.object(eng, "open_chat", side_effect=lambda *a, **k: (order.append("open"), (True, ""))[1]), \
                mock.patch.object(eng, "clear_input"), \
                mock.patch.object(eng, "input_is_empty", return_value=True), \
                mock.patch.object(eng, "send_text", side_effect=lambda *a, **k: (order.append("send"), True)[1]), \
                mock.patch.object(eng, "_send_button", return_value=None), \
                mock.patch.object(eng, "verify_in_db", side_effect=lambda *a, **k: (order.append("verify_db"), True)[1]):
            res = eng.send_to("测试群", "你好", username="grp@chatroom")
        self.assertTrue(res["ok"])
        # 必须在数据库回读等待之前就把微信退回托盘/原窗口！
        self.assertEqual(order, ["ensure", "open", "send", "restore", "verify_db"])

        # 异常路径也必须执行 restore_window_state
        order.clear()
        with mock.patch.object(sender_mod, "capture_window_state", return_value={"prev_fg": 999, "was_iconic": True, "was_visible": True}), \
                mock.patch.object(sender_mod, "restore_window_state", side_effect=lambda *a, **k: order.append("restore")), \
                mock.patch.object(eng, "ensure_alive", side_effect=RuntimeError("boom")):
            res_err = eng.send_to("测试群", "你好", username="grp@chatroom")
        self.assertFalse(res_err["ok"])
        self.assertEqual(order, ["restore"])

    def test_multi_tier_silent_degradation_and_dll_exports(self):
        import ctypes
        import silent_hook as sh
        import settings as settings_mod

        self.assertTrue(settings_mod.DEFAULTS["silent_hook"])
        self.assertIn("silent_hook", settings_mod.SCHEMA_KEYS)

        # 验证编译好的 wcs_cloak_x64.dll 体积轻量且导出 WcsCallWndProc
        dll_path = sh._default_dll_path()
        self.assertTrue(os.path.isfile(dll_path), f"Missing {dll_path}")
        self.assertLess(os.path.getsize(dll_path), 200 * 1024)
        mod = ctypes.WinDLL(dll_path)
        self.assertTrue(hasattr(mod, "WcsCallWndProc"))

        # Tier 4: silent_send=False -> tier4_visible
        c4 = sh.enter_silent_session(201, silent_send=False)
        self.assertEqual(c4["tier"], sh.TIER_4_VISIBLE)
        sh.exit_silent_session(c4)

        # Tier 1A (DWMWA_CLOAK) -> Tier 1B (WS_EX_LAYERED) -> Tier 2 -> Tier 3 逐级降级验证
        with mock.patch.object(sender_mod, "capture_window_state", return_value={"prev_fg": 999, "was_iconic": False, "was_visible": False}), \
                mock.patch.object(sender_mod, "restore_window_state") as mock_restore:
            # 0) Tier 1A (DWMWA_CLOAK) 成功
            with mock.patch.object(sh, "_try_enable_tier1a_dwm", return_value=True), \
                    mock.patch.object(sh, "_disable_tier1a_dwm") as mock_dis1a:
                c1a = sh.enter_silent_session(201, silent_send=True, use_hook=True)
                self.assertEqual(c1a["tier"], sh.TIER_1A_DWM)
                sh.exit_silent_session(c1a)
                mock_dis1a.assert_called_once_with(201)
                mock_restore.assert_called_once()

            # 1) Tier 1A 失败 -> 自动进入 Tier 1B (WS_EX_LAYERED)
            mock_restore.reset_mock()
            with mock.patch.object(sh, "_try_enable_tier1a_dwm", return_value=False), \
                    mock.patch.object(sh, "_try_enable_tier1", return_value=True), \
                    mock.patch.object(sh, "_disable_tier1") as mock_dis1:
                c1 = sh.enter_silent_session(201, silent_send=True, use_hook=True)
                self.assertEqual(c1["tier"], sh.TIER_1_CLOAK)
                sh.exit_silent_session(c1)
                mock_dis1.assert_called_once_with(201)
                mock_restore.assert_called_once()

            # 2) Tier 1A + 1B 失败 -> 自动降级 Tier 2 (WS_EX_LAYERED)
            mock_restore.reset_mock()
            with mock.patch.object(sh, "_try_enable_tier1a_dwm", return_value=False), \
                    mock.patch.object(sh, "_try_enable_tier1", return_value=False), \
                    mock.patch.object(sh, "_try_enable_tier2_layered", return_value=0x100), \
                    mock.patch.object(sh, "_disable_tier2_layered") as mock_dis2:
                c2 = sh.enter_silent_session(201, silent_send=True, use_hook=True)
                self.assertEqual(c2["tier"], sh.TIER_2_LAYERED)
                sh.exit_silent_session(c2)
                mock_dis2.assert_called_once_with(201, 0x100)
                mock_restore.assert_called_once()

            # 3) Tier 1A + 1B + Tier 2 均失败 -> 自动降级 Tier 3 (快闪归位)
            mock_restore.reset_mock()
            with mock.patch.object(sh, "_try_enable_tier1a_dwm", return_value=False), \
                    mock.patch.object(sh, "_try_enable_tier1", return_value=False), \
                    mock.patch.object(sh, "_try_enable_tier2_layered", return_value=None):
                c3 = sh.enter_silent_session(201, silent_send=True, use_hook=True)
                self.assertEqual(c3["tier"], sh.TIER_3_RESTORE)
                sh.exit_silent_session(c3)
                mock_restore.assert_called_once()

        sh.trim_memory(deep=True)

        # 4) 运行期降级：Tier 1 下 open_chat 超时失败 -> 自动调用 degrade_to_tier3 并以 Tier 3 重试成功
        eng = object.__new__(sender_mod.SendEngine)
        eng.hwnd = 201
        eng.account = "acc_a"
        eng.db = None
        eng.db_dir = None
        eng.interaction_lock = sender_mod.threading.RLock()
        eng.should_stop = lambda: False
        eng.silent_send = True
        eng.silent_hook = True
        eng._send_count = 0
        eng._no_foreground_mode = False
        eng._client_type = "4x"
        eng._last_opened_username = None
        eng.last_open_error = None
        eng.last_open_reason = None
        eng.last_session_error = None

        open_calls = []
        def fake_open(*a, **k):
            open_calls.append(len(open_calls))
            if len(open_calls) == 1:
                return (False, "search_timeout")
            return (True, "")

        with mock.patch.object(sh, "enter_silent_session", return_value={"tier": sh.TIER_1_CLOAK, "hwnd": 201, "orig_ex": None, "win_state": {"prev_fg": 999, "was_iconic": False, "was_visible": False}}), \
                mock.patch.object(sh, "degrade_to_tier3", side_effect=lambda c, lock=None: c.update({"tier": sh.TIER_3_RESTORE})) as mock_deg, \
                mock.patch.object(sh, "exit_silent_session"), \
                mock.patch.object(eng, "ensure_alive"), \
                mock.patch.object(eng, "open_chat", side_effect=fake_open), \
                mock.patch.object(eng, "clear_input"), \
                mock.patch.object(eng, "input_is_empty", return_value=True), \
                mock.patch.object(eng, "send_text", return_value=True), \
                mock.patch.object(eng, "_send_button", return_value=None), \
                mock.patch.object(eng, "verify_in_db", return_value=True):
            res_deg = eng.send_to("测试", "你好", username="grp@chatroom")
        self.assertTrue(res_deg["ok"])
        self.assertEqual(res_deg["silent_tier"], sh.TIER_3_RESTORE)
        self.assertEqual(len(open_calls), 2)
        mock_deg.assert_called_once()

        # 5) Tier 1A 下 open_chat 失败 -> 先自动降级 Tier 1B 并成功
        open_calls.clear()
        with mock.patch.object(sh, "enter_silent_session", return_value={"tier": sh.TIER_1A_DWM, "hwnd": 201, "orig_ex": None, "win_state": {"prev_fg": 999, "was_iconic": False, "was_visible": False}}), \
                mock.patch.object(sh, "degrade_to_tier1b", side_effect=lambda c, lock=None: (c.update({"tier": sh.TIER_1_CLOAK}), True)[1]) as mock_deg1b, \
                mock.patch.object(sh, "exit_silent_session"), \
                mock.patch.object(eng, "ensure_alive"), \
                mock.patch.object(eng, "open_chat", side_effect=fake_open), \
                mock.patch.object(eng, "clear_input"), \
                mock.patch.object(eng, "input_is_empty", return_value=True), \
                mock.patch.object(eng, "send_text", return_value=True), \
                mock.patch.object(eng, "_send_button", return_value=None), \
                mock.patch.object(eng, "verify_in_db", return_value=True):
            res_deg1b = eng.send_to("测试", "你好", username="grp@chatroom")
        self.assertTrue(res_deg1b["ok"])
        self.assertEqual(res_deg1b["silent_tier"], sh.TIER_1_CLOAK)
        self.assertFalse(eng._no_foreground_mode)
        self.assertEqual(len(open_calls), 2)
        mock_deg1b.assert_called_once()


if __name__ == "__main__":
    unittest.main()
