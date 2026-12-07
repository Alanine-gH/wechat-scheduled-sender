# -*- coding: utf-8 -*-
"""v2.0.6 回归测试集：覆盖全部 9 项已修复缺陷的行为级单测与集成测试。

支持两种运行方式：
1. `.\\vendor\\python\\python.exe -B tests/test_v206_regressions.py -v`
2. `.\\vendor\\python\\python.exe -B -m unittest discover -s tests -p "test_*.py" -v`
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
TESTS = os.path.dirname(os.path.abspath(__file__))
for p in (BACKEND, ROOT, TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)

import autorun as autorun_mod  # noqa: E402
import clipboard as clipboard_mod  # noqa: E402
import contacts as contacts_mod  # noqa: E402
import sender as sender_mod  # noqa: E402
import server as server_mod  # noqa: E402
import wechatauto.db as _wxdb  # noqa: E402
from test_r1_findability import FakeWeChatDB, _create_account_dbs  # noqa: E402
from tests.e2e import wx_fixtures  # noqa: E402


# ---------------------------------------------------------------------------
# 1. send_media 剪贴板->粘贴原子性 & clear_if_owner 不误清并发线程剪贴板
# ---------------------------------------------------------------------------
class TestClipboardAndSendMediaAtomicity(unittest.TestCase):
    def test_clear_if_owner_preserves_newer_concurrent_payload(self):
        state = {"data": None, "empty_calls": 0}

        fake_cb = types.SimpleNamespace(
            OpenClipboard=lambda: None,
            EmptyClipboard=lambda: (
                state.__setitem__("data", None),
                state.__setitem__("empty_calls", state["empty_calls"] + 1),
            ),
            SetClipboardData=lambda fmt, data: state.__setitem__("data", (fmt, bytes(data))),
            CloseClipboard=lambda: None,
        )
        fake_w32con = types.SimpleNamespace(CF_DIB=8, CF_HDROP=15)

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f1, \
                tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f2:
            f1.write(b"A")
            f2.write(b"B")
            p1, p2 = f1.name, f2.name

        try:
            with mock.patch.object(clipboard_mod, "win32clipboard", fake_cb), \
                    mock.patch.object(clipboard_mod, "win32con", fake_w32con):
                self.assertTrue(clipboard_mod.set_files([p1]))
                seq1 = clipboard_mod.current_seq()
                self.assertTrue(clipboard_mod.set_files([p2]))
                seq2 = clipboard_mod.current_seq()
                self.assertGreater(seq2, seq1)

                empty_before = state["empty_calls"]
                # seq1 已过期：clear_if_owner 不得清空属于 seq2 的剪贴板
                self.assertFalse(clipboard_mod.clear_if_owner(seq1))
                self.assertEqual(state["empty_calls"], empty_before)
                self.assertIsNotNone(state["data"])
                self.assertIn(os.path.abspath(p2).encode("utf-16-le"), state["data"][1])

                # seq2 仍归属当前写入：clear_if_owner 应精确清空
                self.assertTrue(clipboard_mod.clear_if_owner(seq2))
                self.assertEqual(state["empty_calls"], empty_before + 1)
                self.assertIsNone(state["data"])
        finally:
            os.remove(p1)
            os.remove(p2)

    def test_send_media_concurrent_clipboard_to_paste_atomicity_and_non_clobber(self):
        with tempfile.NamedTemporaryFile(suffix="_acctA.txt", delete=False) as fa, \
                tempfile.NamedTemporaryFile(suffix="_acctB.txt", delete=False) as fb:
            fa.write(b"fileA")
            fb.write(b"fileB")
            path_a, path_b = fa.name, fb.name

        shared = {"fg": 0, "clip": None}
        pasted_by_hwnd = {101: [], 202: []}
        staged_by_hwnd = {101: False, 202: False}
        fg_violations = []
        a_staged_ev = threading.Event()
        orig_sleep = time.sleep

        def set_fg(hwnd):
            shared["fg"] = hwnd
            return True

        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h in (101, 202),
            IsIconic=lambda h: False,
            IsWindowVisible=lambda h: True,
            ShowWindow=lambda h, cmd: True,
            SetForegroundWindow=set_fg,
            BringWindowToTop=set_fg,
            GetForegroundWindow=lambda: shared["fg"],
        )
        fake_w32con = types.SimpleNamespace(SW_RESTORE=9, SW_SHOW=5, SW_SHOWNORMAL=1, CF_DIB=8, CF_HDROP=15)

        def set_clip_data(fmt, data):
            shared["clip"] = (fmt, bytes(data))
            if os.path.abspath(path_a).encode("utf-16-le") in bytes(data):
                a_staged_ev.set()

        fake_cb = types.SimpleNamespace(
            OpenClipboard=lambda: None,
            EmptyClipboard=lambda: shared.__setitem__("clip", None),
            SetClipboardData=set_clip_data,
            CloseClipboard=lambda: None,
        )

        class _SendBtn:
            def __init__(self, hwnd):
                self.hwnd = hwnd

            def Exists(self, _t=0.2):
                return staged_by_hwnd[self.hwnd]

            def Click(self):
                if shared["fg"] != self.hwnd:
                    fg_violations.append(("send_btn", self.hwnd, shared["fg"]))
                staged_by_hwnd[self.hwnd] = False

        class _Field:
            def __init__(self, hwnd):
                self.hwnd = hwnd

            def Exists(self, _t=0.2):
                return True

            def SetFocus(self):
                if shared["fg"] != self.hwnd:
                    fg_violations.append(("SetFocus", self.hwnd, shared["fg"]))

            def SendKeys(self, keys, waitTime=0.05):
                if shared["fg"] != self.hwnd:
                    fg_violations.append(("SendKeys", self.hwnd, shared["fg"]))
                if "{Ctrl}v" in keys:
                    self.pasted_check()
                    staged_by_hwnd[self.hwnd] = True

            def pasted_check(self):
                clip = shared["clip"]
                pasted_by_hwnd[self.hwnd].append(clip[1] if clip else None)

        class _InputView:
            def __init__(self, hwnd):
                self.hwnd = hwnd

            def Exists(self, _t=0.2):
                return True

            def ButtonControl(self, **_kw):
                return _SendBtn(self.hwnd)

        class _Root:
            def __init__(self, hwnd):
                self.hwnd = hwnd

            def GroupControl(self, ClassName="", **_kw):
                if ClassName == "mmui::ChatInputView":
                    return _InputView(self.hwnd)
                null = types.SimpleNamespace(Exists=lambda _t=0.2: False)
                return null

            def EditControl(self, ClassName="", **_kw):
                if ClassName == "mmui::ChatInputField":
                    return _Field(self.hwnd)
                return types.SimpleNamespace(Exists=lambda _t=0.2: False)

        eng_a = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng_a.hwnd = 101
        eng_a.account = "acctA"
        eng_a.root = _Root(101)
        eng_a.interaction_lock = sender_mod.INTERACTION_LOCK
        eng_a.should_stop = lambda: False

        eng_b = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng_b.hwnd = 202
        eng_b.account = "acctB"
        eng_b.root = _Root(202)
        eng_b.interaction_lock = sender_mod.INTERACTION_LOCK
        eng_b.should_stop = lambda: False

        res = {}

        def run_a():
            res["a"] = eng_a.send_media(path_a, kind="file")

        def run_b():
            # 在 A 刚写入剪贴板准备 Ctrl+V 时立即并发抢写 B 的文件
            a_staged_ev.wait(timeout=3.0)
            res["b"] = eng_b.send_media(path_b, kind="file")

        try:
            with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                    mock.patch.object(sender_mod, "win32con", fake_w32con), \
                    mock.patch.object(clipboard_mod, "win32clipboard", fake_cb), \
                    mock.patch.object(clipboard_mod, "win32con", fake_w32con), \
                    mock.patch.object(sender_mod.time, "sleep", side_effect=lambda s: orig_sleep(min(0.03, float(s)))):
                ta = threading.Thread(target=run_a)
                tb = threading.Thread(target=run_b)
                ta.start()
                tb.start()
                ta.join(timeout=8.0)
                tb.join(timeout=8.0)

            self.assertTrue(res.get("a"))
            self.assertTrue(res.get("b"))
            self.assertEqual(fg_violations, [])
            self.assertEqual(len(pasted_by_hwnd[101]), 1)
            self.assertEqual(len(pasted_by_hwnd[202]), 1)
            self.assertIn(os.path.abspath(path_a).encode("utf-16-le"), pasted_by_hwnd[101][0])
            self.assertNotIn(os.path.abspath(path_b).encode("utf-16-le"), pasted_by_hwnd[101][0])
            self.assertIn(os.path.abspath(path_b).encode("utf-16-le"), pasted_by_hwnd[202][0])
            self.assertNotIn(os.path.abspath(path_a).encode("utf-16-le"), pasted_by_hwnd[202][0])
        finally:
            os.remove(path_a)
            os.remove(path_b)


# ---------------------------------------------------------------------------
# 2. SendEngine 在锁外 sleep 后进入每个临界区前必须重申前台
# ---------------------------------------------------------------------------
class TestForegroundReassertionAcrossUnlockedSleeps(unittest.TestCase):
    def test_send_text_clear_input_and_open_chat_reassert_foreground(self):
        shared_fg = {"hwnd": 999}
        observed = []

        def set_fg(hwnd):
            shared_fg["hwnd"] = hwnd
            return True

        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h == 101,
            IsIconic=lambda h: False,
            IsWindowVisible=lambda h: True,
            ShowWindow=lambda h, cmd: True,
            SetForegroundWindow=set_fg,
            BringWindowToTop=set_fg,
            GetForegroundWindow=lambda: shared_fg["hwnd"],
        )
        fake_w32con = types.SimpleNamespace(SW_RESTORE=9, SW_SHOW=5, SW_SHOWNORMAL=1)

        def check_fg(op: str):
            observed.append((op, shared_fg["hwnd"]))

        class _VP:
            def __init__(self):
                self.val = ""

            @property
            def Value(self):
                return self.val

            def SetValue(self, v):
                check_fg("SetValue")
                self.val = v

        vp = _VP()

        class _Field:
            Name = "目标群"

            def Exists(self, _t=0.2):
                return True

            def Click(self):
                check_fg("field.Click")

            def SetFocus(self):
                check_fg("field.SetFocus")

            def SendKeys(self, keys, waitTime=0.05):
                check_fg(f"field.SendKeys:{keys}")
                if "{Delete}" in keys:
                    vp.val = ""
                elif "{Enter}" in keys:
                    vp.val = ""

            def GetValuePattern(self):
                return vp

        class _SendBtn:
            def Exists(self, _t=0.2):
                return bool(vp.val)

            def Click(self):
                check_fg("btn.Click")
                vp.val = ""

        class _SessItem:
            AutomationId = "session_item_g1"
            Name = "目标群"
            ControlTypeName = "ListItemControl"
            BoundingRectangle = types.SimpleNamespace(left=20, top=80, right=240, bottom=120)

            def Exists(self, _t=0.2):
                return True

            def Click(self):
                check_fg("search_item.Click")

        class _SearchBox:
            Name = "搜索"
            BoundingRectangle = types.SimpleNamespace(left=20, top=20, right=220, bottom=52)

            def __init__(self):
                self._vp = _VP()
                self._vp.val = ""

            def Exists(self, _t=0.2):
                return True

            def Click(self):
                check_fg("search_box.Click")

            def SetFocus(self):
                check_fg("search_box.SetFocus")

            def GetValuePattern(self):
                return self._vp

        class _SessList:
            def __init__(self, search_box):
                self._sb = search_box

            def Exists(self, _t=0.2):
                return bool((self._sb.GetValuePattern().Value or "").strip())

            def SetFocus(self):
                check_fg("search_list.SetFocus")

            def GetChildren(self):
                if not self.Exists():
                    return []
                return [_SessItem()]

        class _FakeAuto:
            @staticmethod
            def SendKeys(keys, waitTime=0.05):
                check_fg(f"auto.SendKeys:{keys}")

        search_box = _SearchBox()
        search_list = _SessList(search_box)

        class _Root:
            def EditControl(self, ClassName="", AutomationId="", **_kw):
                if ClassName == "mmui::ChatInputField":
                    return _Field()
                if ClassName == "mmui::XValidatorTextEdit" or AutomationId == "search_input":
                    return search_box
                return types.SimpleNamespace(Exists=lambda _t=0.2: False)

            def GroupControl(self, ClassName="", **_kw):
                if ClassName == "mmui::ChatInputView":
                    return types.SimpleNamespace(
                        Exists=lambda _t=0.2: True,
                        ButtonControl=lambda **_k: _SendBtn(),
                    )
                return types.SimpleNamespace(Exists=lambda _t=0.2: False)

            def ListControl(self, AutomationId="", **_kw):
                if AutomationId == "search_list":
                    return search_list
                return types.SimpleNamespace(Exists=lambda _t=0.2: False)

        # 每次无锁 sleep 都模拟外部窗口抢走前台焦点（shared_fg["hwnd"] = 999）
        def hijacking_sleep(_sec):
            if not sender_mod.INTERACTION_LOCK._is_owned():
                shared_fg["hwnd"] = 999

        eng = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng.hwnd = 101
        eng.account = "acctA"
        eng.root = _Root()
        eng.interaction_lock = sender_mod.INTERACTION_LOCK
        eng.should_stop = lambda: False
        eng._skip_ensure_alive = True
        eng._last_opened_username = None
        eng.last_open_error = None
        eng.last_session_error = None

        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32con", fake_w32con), \
                mock.patch.object(sender_mod, "auto", _FakeAuto), \
                mock.patch.object(sender_mod.time, "sleep", side_effect=hijacking_sleep):
            ok_open, _ = eng.open_chat("目标群", username="g1")
            self.assertTrue(ok_open)
            eng.clear_input()
            ok_send = eng.send_text("重申前台测试")
            self.assertTrue(ok_send)

        self.assertGreater(len(observed), 5)
        bad = [(op, fg) for op, fg in observed if fg != 101]
        self.assertEqual(bad, [], f"Operations executed with wrong foreground hwnd: {bad}")


# ---------------------------------------------------------------------------
# 3. wake_accessibility & _uia_ready 不得在 0.8s / 0.4s 睡眠与轮询中持有 INTERACTION_LOCK
# ---------------------------------------------------------------------------
class TestWakeAccessibilityAndUiaReadyLockFreedom(unittest.TestCase):
    def test_wake_accessibility_and_uia_ready_do_not_hold_interaction_lock_across_sleeps(self):
        state = {"iconic": True, "ready_polls": 0}
        probe_results = {}
        orig_sleep = time.sleep

        def probe_lock(tag: str) -> None:
            got = {}

            def _try():
                acquired = sender_mod.INTERACTION_LOCK.acquire(blocking=False)
                got["ok"] = acquired
                if acquired:
                    sender_mod.INTERACTION_LOCK.release()

            t = threading.Thread(target=_try)
            t.start()
            t.join(timeout=2.0)
            probe_results[tag] = got.get("ok", False)

        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: h == 101,
            IsIconic=lambda h: state["iconic"],
            IsWindowVisible=lambda h: True,
            ShowWindow=lambda h, cmd: state.__setitem__("iconic", False) or True,
            SetForegroundWindow=lambda h: True,
            BringWindowToTop=lambda h: True,
            GetForegroundWindow=lambda: 101,
        )
        fake_w32con = types.SimpleNamespace(SW_RESTORE=9, SW_SHOW=5, SW_SHOWNORMAL=1)

        class _MainView:
            def Exists(self, _t=0.4):
                state["ready_polls"] += 1
                probe_lock(f"uia_exists_{state['ready_polls']}")
                return state["ready_polls"] >= 2

        class _Root:
            def GetChildren(self):
                return []

            def GroupControl(self, AutomationId="", **_kw):
                if AutomationId == "MainView":
                    return _MainView()
                return types.SimpleNamespace(Exists=lambda _t=0.2: False)

        fake_auto = types.SimpleNamespace(ControlFromHandle=lambda h: _Root())

        def fake_sleep(sec):
            if abs(float(sec) - 0.8) < 0.05:
                probe_lock("restore_sleep_0_8s")
            elif abs(float(sec) - 0.4) < 0.05:
                probe_lock("uia_poll_sleep_0_4s")
            orig_sleep(0.01)

        import wechatauto.accessibility as _acc

        with mock.patch.object(sender_mod, "win32gui", fake_w32), \
                mock.patch.object(sender_mod, "win32con", fake_w32con), \
                mock.patch.object(sender_mod, "auto", fake_auto), \
                mock.patch.object(_acc, "wake", return_value=True), \
                mock.patch.object(sender_mod.time, "sleep", side_effect=fake_sleep):
            ok = sender_mod.wake_accessibility(101, retries=1)

        self.assertTrue(ok)
        self.assertTrue(probe_results.get("restore_sleep_0_8s"), f"Lock held during 0.8s restore sleep: {probe_results}")
        self.assertTrue(probe_results.get("uia_exists_1"), f"Lock held during _uia_ready Exists(0.4): {probe_results}")
        self.assertTrue(probe_results.get("uia_poll_sleep_0_4s"), f"Lock held during _uia_ready 0.4s sleep: {probe_results}")


# ---------------------------------------------------------------------------
# 4. send_to 空文字 + 空素材守卫
# ---------------------------------------------------------------------------
class TestSendToEmptyContentGuard(unittest.TestCase):
    def test_send_to_rejects_empty_text_and_empty_media_before_open_chat(self):
        eng = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng.hwnd = 101
        eng.account = "acctA"
        eng.should_stop = lambda: False
        open_calls = []
        eng.open_chat = lambda *a, **kw: open_calls.append((a, kw)) or (True, "")

        r1 = eng.send_to("测试群", "", media_path=None)
        r2 = eng.send_to("测试群", "   \n\t ", media_path="")

        self.assertFalse(r1["ok"])
        self.assertIn("为空", r1["error"])
        self.assertFalse(r2["ok"])
        self.assertIn("为空", r2["error"])
        self.assertEqual(open_calls, [])


# ---------------------------------------------------------------------------
# 5. contacts.bind_wechat_instances 异常清理、clear_cache、未绑定不缓存、同 PID 切换失效
# ---------------------------------------------------------------------------
class TestContactsBindingInflightRecoveryAndCacheInvalidation(unittest.TestCase):
    def setUp(self):
        contacts_mod.clear_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.wxdir = self.tmp.name
        self.acc_a = "wxid_reg_a_1111"
        self.acc_b = "wxid_reg_b_2222"
        self.key_a = "11" * 32
        self.key_b = "22" * 32
        wx_fixtures.build_mock_account_dbs(
            self.wxdir, self.acc_a, "wxid_reg_a", "账号甲", self.key_a,
            groups=[{"username": "101@chatroom", "nick_name": "甲群"}],
            friends=[],
            sessions=[{"username": "101@chatroom", "sort_timestamp": 100}],
        )
        wx_fixtures.build_mock_account_dbs(
            self.wxdir, self.acc_b, "wxid_reg_b", "账号乙", self.key_b,
            groups=[{"username": "201@chatroom", "nick_name": "乙群"}],
            friends=[],
            sessions=[{"username": "201@chatroom", "sort_timestamp": 100}],
        )

    def tearDown(self):
        contacts_mod.clear_cache()
        for acct in (self.acc_a, self.acc_b):
            shutil.rmtree(os.path.join(tempfile.gettempdir(), "wechatauto_db", acct), ignore_errors=True)
        self.tmp.cleanup()

    def test_inflight_exception_try_finally_recovery_does_not_hang_waiter(self):
        wins = [{"hwnd": 1001, "pid": 5001, "title": "微信", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000}]
        entered_probe = threading.Event()
        release_boom = threading.Event()
        orig_read_page1 = contacts_mod._read_page1

        def exploding_read_page1(path, page_sz):
            entered_probe.set()
            release_boom.wait(timeout=3.0)
            raise RuntimeError("injected probe crash")

        results = {}

        def t1_fn():
            try:
                contacts_mod.bind_wechat_instances(db_dir=self.wxdir)
                results["t1"] = "ok"
            except Exception as exc:
                results["t1"] = f"exc:{exc}"

        def t2_fn():
            entered_probe.wait(timeout=3.0)
            # 短暂等待确保 t2 进入 _BINDINGS_INFLIGHT 的 ev.wait()
            time.sleep(0.05)
            release_boom.set()
            try:
                res = contacts_mod.bind_wechat_instances(db_dir=self.wxdir)
                results["t2"] = res
            except Exception as exc:
                results["t2"] = f"exc:{exc}"

        with mock.patch.object(contacts_mod, "_resolve_db_dir", return_value=self.wxdir), \
                mock.patch("sender.find_wechat_windows", return_value=wins), \
                mock.patch.object(_wxdb, "extract_master_key_from_cfg", return_value=(self.key_a, 0, "wxid_reg_a")), \
                mock.patch.object(contacts_mod, "_read_page1", side_effect=exploding_read_page1):
            t1 = threading.Thread(target=t1_fn)
            t2 = threading.Thread(target=t2_fn)
            t0 = time.monotonic()
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            elapsed = time.monotonic() - t0

        # 不得卡死在 30s ev.wait() 上，且 _BINDINGS_INFLIGHT 必须清空
        self.assertLess(elapsed, 4.0)
        self.assertTrue(str(results.get("t1", "")).startswith("exc:injected probe crash"))
        self.assertEqual(contacts_mod._BINDINGS_INFLIGHT, {})
        self.assertEqual(contacts_mod._BINDINGS_INFLIGHT_VAL, {})

        # 异常恢复后再次调用必须立即成功
        with mock.patch.object(contacts_mod, "_resolve_db_dir", return_value=self.wxdir), \
                mock.patch("sender.find_wechat_windows", return_value=wins), \
                mock.patch.object(_wxdb, "extract_master_key_from_cfg", return_value=(self.key_a, 0, "wxid_reg_a")), \
                mock.patch.object(contacts_mod, "_read_page1", side_effect=orig_read_page1):
            bound = contacts_mod.bind_wechat_instances(db_dir=self.wxdir)
        self.assertEqual(len(bound), 1)
        self.assertTrue(bound[0]["bound"])
        self.assertEqual(bound[0]["account"], self.acc_a)

    def test_unbound_not_cached_same_pid_switch_invalidates_and_clear_cache(self):
        wins = [{"hwnd": 1001, "pid": 5001, "title": "微信", "cls": "Qt51514QWindowIcon", "rect": (0, 0, 800, 600), "area": 480000}]
        cfg_state = {"val": None}

        with mock.patch.object(contacts_mod, "_resolve_db_dir", return_value=self.wxdir), \
                mock.patch("sender.find_wechat_windows", return_value=wins), \
                mock.patch.object(_wxdb, "extract_master_key_from_cfg", side_effect=lambda _pid: cfg_state["val"]), \
                mock.patch.object(_wxdb.WeChatDB, "_collect_key_candidates", return_value=set()):
            # 1) 未登录窗口（bound=False）绝不能写入 20s _BINDINGS_CACHE
            b0 = contacts_mod.bind_wechat_instances(db_dir=self.wxdir)
            self.assertFalse(b0[0]["bound"])
            self.assertIsNone(contacts_mod._BINDINGS_CACHE["value"])

            # 2) 同一 (hwnd, pid) 立即扫码登录为账号 A -> 马上识别
            cfg_state["val"] = (self.key_a, 0, "wxid_reg_a")
            b1 = contacts_mod.bind_wechat_instances(db_dir=self.wxdir)
            self.assertTrue(b1[0]["bound"])
            self.assertEqual(b1[0]["account"], self.acc_a)
            self.assertIsNotNone(contacts_mod._BINDINGS_CACHE["value"])
            self.assertTrue(bool(contacts_mod._BINDINGS_INFLIGHT_VAL))

            # 3) 20s 内同一 (hwnd, pid) 切换账号 B -> cache_key 变化，立即返回 B
            cfg_state["val"] = (self.key_b, 0, "wxid_reg_b")
            b2 = contacts_mod.bind_wechat_instances(db_dir=self.wxdir)
            self.assertTrue(b2[0]["bound"])
            self.assertEqual(b2[0]["account"], self.acc_b)

            # 4) clear_cache() 必须同步清空 _BINDINGS_CACHE 与 _BINDINGS_INFLIGHT_VAL
            contacts_mod.clear_cache()
            self.assertIsNone(contacts_mod._BINDINGS_CACHE["value"])
            self.assertEqual(contacts_mod._BINDINGS_INFLIGHT_VAL, {})


# ---------------------------------------------------------------------------
# 6. server.py & autorun.py: 编排选择性停止 / _start_jobs / _live_window_for / AutoRunner
# ---------------------------------------------------------------------------
class TestServerDualWeChatAndAutoRunRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = cls.tmp.name
        cls.data_dir = os.path.join(cls.root, "data")
        cls.log_dir = os.path.join(cls.root, "logs")
        cls.shot_dir = os.path.join(cls.root, "shots")
        os.makedirs(cls.data_dir, exist_ok=True)
        os.makedirs(cls.log_dir, exist_ok=True)
        os.makedirs(cls.shot_dir, exist_ok=True)
        cls.messages_file = os.path.join(cls.data_dir, "messages.txt")
        with open(cls.messages_file, "w", encoding="utf-8") as f:
            f.write("v2.0.6 测试文案\n")
        cls.campaign_file = os.path.join(cls.data_dir, "campaign.txt")
        with open(cls.campaign_file, "w", encoding="utf-8") as f:
            f.write("[body]\n编排正文\n")

        cls.db_dir = os.path.join(cls.root, "wxdb")
        cls.acc_a = "wxid_srv_a_1111"
        cls.acc_b = "wxid_srv_b_2222"
        cls.acc_off = "wxid_srv_off_3333"

        _create_account_dbs(
            cls.db_dir, cls.acc_a,
            [(1, "wxid_srv_a", "我A", "", "", 1, 0), (2, "wxid_fa1", "A好友1", "", "", 1, 0)],
            [], [], [("wxid_fa1", 1000, 0, 1000)],
        )
        _create_account_dbs(
            cls.db_dir, cls.acc_b,
            [(1, "wxid_srv_b", "我B", "", "", 1, 0), (2, "wxid_fb1", "B好友1", "", "", 1, 0)],
            [], [], [("wxid_fb1", 1000, 0, 1000)],
        )
        _create_account_dbs(
            cls.db_dir, cls.acc_off,
            [(1, "wxid_srv_off", "离线C", "", "", 1, 0), (2, "wxid_fc1", "C好友1", "", "", 1, 0)],
            [], [], [("wxid_fc1", 1000, 0, 1000)],
        )
        cls.db_map = {
            cls.acc_a: FakeWeChatDB(cls.db_dir, cls.acc_a),
            cls.acc_b: FakeWeChatDB(cls.db_dir, cls.acc_b),
            cls.acc_off: FakeWeChatDB(cls.db_dir, cls.acc_off),
        }
        cls.accounts_meta = [
            {"account": cls.acc_a, "wxid": "wxid_srv_a", "path": os.path.join(cls.db_dir, cls.acc_a), "last_activity": 2000, "is_current": True, "hwnd": 9001, "pid": 4001},
            {"account": cls.acc_b, "wxid": "wxid_srv_b", "path": os.path.join(cls.db_dir, cls.acc_b), "last_activity": 1900, "is_current": True, "hwnd": 9002, "pid": 4002},
            {"account": cls.acc_off, "wxid": "wxid_srv_off", "path": os.path.join(cls.db_dir, cls.acc_off), "last_activity": 9000, "is_current": False, "hwnd": None, "pid": None},
        ]
        cls.bindings = [
            {"hwnd": 9001, "pid": 4001, "title": "微信", "account": cls.acc_a, "wxid": "wxid_srv_a", "nickname": "我A", "bind_source": "test", "bound": True},
            {"hwnd": 9002, "pid": 4002, "title": "微信", "account": cls.acc_b, "wxid": "wxid_srv_b", "nickname": "我B", "bind_source": "test", "bound": True},
        ]

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        with server_mod.RT.lock:
            server_mod.RT.slots.clear()
            server_mod.RT.plan = None
            server_mod.RT.logs = []
        self.patches = [
            mock.patch.object(server_mod, "DATA_DIR", self.data_dir),
            mock.patch.object(server_mod, "LOG_DIR", self.log_dir),
            mock.patch.object(server_mod, "SHOT_DIR", self.shot_dir),
            mock.patch.object(server_mod, "MESSAGES_FILE", self.messages_file),
            mock.patch.object(server_mod, "CAMPAIGN_FILE", self.campaign_file),
            mock.patch.object(server_mod, "AUTH_TOKEN", ""),
            mock.patch.object(server_mod.AUTORUN, "data_dir", self.data_dir),
            mock.patch.object(contacts_mod, "get_db", side_effect=lambda acc=None, **_kw: self.db_map[acc or self.acc_a]),
            mock.patch.object(contacts_mod, "list_local_accounts", return_value=list(self.accounts_meta)),
            mock.patch.object(contacts_mod, "bind_wechat_instances", return_value=list(self.bindings)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        # 确保线程退出，不污染后续测试
        for s in list(server_mod.RT.slots.values()):
            s["running"] = False
            th = s.get("thread")
            if th and th.is_alive():
                th.join(timeout=2.0)
        for p in reversed(self.patches):
            p.stop()

    def _req(self, method: str, path: str, payload=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            finally:
                e.close()

    def test_campaign_run_events_selective_stop_acctA_leaves_acctB_running(self):
        sent_by_acc = {self.acc_a: [], self.acc_b: []}
        b_entered = threading.Event()
        b_release = threading.Event()

        class _StubEngine:
            def __init__(self, account=None, **_kw):
                self.account = account
                self.hwnd = 9001 if account == TestServerDualWeChatAndAutoRunRegressions.acc_a else 9002

            def send_to(self, target, text, display=None, username=None, **_kw):
                if self.account == TestServerDualWeChatAndAutoRunRegressions.acc_b:
                    b_entered.set()
                    b_release.wait(timeout=4.0)
                sent_by_acc[self.account].append((display, username, text))
                return {"ok": True, "verified": True}

        now = _dt.datetime.now()
        plan_a = {
            "mode": "campaign",
            "start_at": "20:00",
            "events": [
                {"at": (now + _dt.timedelta(seconds=30)).isoformat(), "target": "A好友1", "username": "wxid_fa1", "kind": "main", "text": "A不应发"}
            ],
        }
        plan_b = {
            "mode": "campaign",
            "start_at": "20:00",
            "events": [
                {"at": (now - _dt.timedelta(seconds=1)).isoformat(), "target": "B好友1", "username": "wxid_fb1", "kind": "main", "text": "B正常发"}
            ],
        }

        with mock.patch.object(server_mod, "SendEngine", side_effect=_StubEngine):
            c, r = self._req("POST", "/api/start", {
                "jobs": [
                    {"account": self.acc_a, "plan": plan_a},
                    {"account": self.acc_b, "plan": plan_b},
                ]
            })
            self.assertEqual(c, 200, r)
            self.assertTrue(b_entered.wait(timeout=3.0))

            # 仅停止 A：A 的线程必须迅速终止且不发消息，B 必须保持运行直至放行并完成
            c_stop, _ = self._req("POST", "/api/stop", {"account": self.acc_a})
            self.assertEqual(c_stop, 200)
            th_a = server_mod.RT.slot(self.acc_a)["thread"]
            th_a.join(timeout=3.0)
            self.assertFalse(th_a.is_alive(), "Account A thread stayed alive after selective stop in campaign mode!")
            self.assertTrue(server_mod.RT.running_of(self.acc_b), "Account B must still be running after stopping Account A!")

            b_release.set()
            th_b = server_mod.RT.slot(self.acc_b)["thread"]
            th_b.join(timeout=4.0)
            self.assertEqual(sent_by_acc[self.acc_a], [])
            self.assertEqual(len(sent_by_acc[self.acc_b]), 1)

    def test_start_jobs_filter_invalid_pruning_400_and_409_guards(self):
        dispatched = []

        def fake_run_plan(pl, account=None):
            dispatched.append((account, pl))

        with mock.patch.object(server_mod, "_run_plan", side_effect=fake_run_plan):
            # 1) filter_invalid=True 必须真正剥离 assignments 和 events 中的无效条目
            c_ok, r_ok = self._req("POST", "/api/start", {
                "filter_invalid": True,
                "jobs": [
                    {
                        "account": self.acc_a,
                        "plan": {
                            "assignments": [{
                                "index": 1,
                                "pairs": [
                                    {"target": "A好友1", "username": "wxid_fa1", "text": "okA"},
                                    {"target": "幽灵好友", "username": "wxid_ghost", "text": "badA"},
                                ],
                            }],
                        },
                    },
                    {
                        "account": self.acc_b,
                        "plan": {
                            "mode": "campaign",
                            "events": [
                                {"at": "2026-12-01T20:00:00", "target": "B好友1", "username": "wxid_fb1", "kind": "main", "text": "okB"},
                                {"at": "2026-12-01T20:01:00", "target": "幽灵B", "username": "wxid_ghost_b", "kind": "main", "text": "badB"},
                            ],
                        },
                    },
                ],
            })
            self.assertEqual(c_ok, 200, r_ok)
            self.assertEqual(len(r_ok["filtered_out"]), 2)
            for _ in range(30):
                if len(dispatched) == 2:
                    break
                time.sleep(0.05)
            by_acc = dict(dispatched)
            self.assertEqual([p["username"] for p in by_acc[self.acc_a]["assignments"][0]["pairs"]], ["wxid_fa1"])
            self.assertEqual([e["username"] for e in by_acc[self.acc_b]["events"]], ["wxid_fb1"])

            # 2) 全部过滤后剩 0 个有效目标 -> 400 且不启动任何线程
            dispatched.clear()
            c_400, r_400 = self._req("POST", "/api/start", {
                "filter_invalid": True,
                "jobs": [{
                    "account": self.acc_a,
                    "plan": {"assignments": [{"index": 1, "pairs": [{"target": "幽灵", "username": "wxid_ghost", "text": "x"}]}]},
                }],
            })
            self.assertEqual(c_400, 400, r_400)
            self.assertEqual(dispatched, [])

            # 3) 同批 jobs 包含重复账号 -> 409 且一个都不启动
            c_dup, r_dup = self._req("POST", "/api/start", {
                "jobs": [
                    {"account": self.acc_a, "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A好友1", "username": "wxid_fa1", "text": "1"}]}]}},
                    {"account": self.acc_a, "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A好友1", "username": "wxid_fa1", "text": "2"}]}]}},
                ],
            })
            self.assertEqual(c_dup, 409, r_dup)
            self.assertEqual(dispatched, [])

            # 4) 对已在运行中的账号再提交 jobs -> 409
            server_mod.RT.slot(self.acc_a)["running"] = True
            c_run, r_run = self._req("POST", "/api/start", {
                "jobs": [
                    {"account": self.acc_a, "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A好友1", "username": "wxid_fa1", "text": "1"}]}]}},
                    {"account": self.acc_b, "plan": {"assignments": [{"index": 1, "pairs": [{"target": "B好友1", "username": "wxid_fb1", "text": "2"}]}]}},
                ],
            })
            self.assertEqual(c_run, 409, r_run)
            self.assertEqual(dispatched, [])

    def test_live_window_for_offline_account_returns_none_no_fallback(self):
        with mock.patch.object(server_mod, "find_wechat_window", return_value=9001):
            self.assertEqual(server_mod._live_window_for(self.acc_a), 9001)
            self.assertEqual(server_mod._live_window_for(self.acc_b), 9002)
            self.assertIsNone(server_mod._live_window_for(self.acc_off))

        # 通过 /api/start 尝试启动离线账号也必须返回 400
        with mock.patch.object(server_mod, "find_wechat_window", return_value=9001):
            c, r = self._req("POST", "/api/start", {
                "account": self.acc_off,
                "plan": {"assignments": [{"index": 1, "pairs": [{"target": "C好友1", "username": "wxid_fc1", "text": "hi"}]}]},
            })
            self.assertEqual(c, 400, r)

    def test_single_account_auto_targets_clears_stale_accounts_and_status_exposes_accounts(self):
        # 1) 先存双账号自动任务
        c1, r1 = self._req("POST", "/api/auto/targets", {
            "dual_mode": True,
            "accounts": [
                {"account": self.acc_a, "targets": [{"name": "A好友1", "username": "wxid_fa1"}]},
                {"account": self.acc_b, "targets": [{"name": "B好友1", "username": "wxid_fb1"}]},
            ],
        })
        self.assertEqual(c1, 200, r1)
        self.assertEqual(len(r1["accounts"]), 2)
        self.assertEqual(len(server_mod.AUTORUN.status()["accounts"]), 2)

        # 2) 再存单账号自动任务：必须把旧 accounts 清空为 []
        c2, r2 = self._req("POST", "/api/auto/targets", {
            "account": self.acc_a,
            "targets": [{"name": "A好友1", "username": "wxid_fa1"}],
        })
        self.assertEqual(c2, 200, r2)
        self.assertEqual(r2["accounts"], [])
        self.assertEqual(autorun_mod.load_task(self.data_dir)["accounts"], [])
        self.assertEqual(server_mod.AUTORUN.status()["accounts"], [])

        # 3) 触发 /api/auto/run-now 只能起 A，不能起残留的 B
        spawned = []
        cfg_no_win = dict(server_mod.schedule_config(), enforce_window=False)
        with mock.patch.object(server_mod, "find_wechat_window", return_value=9001), \
                mock.patch.object(server_mod, "schedule_config", return_value=cfg_no_win), \
                mock.patch.object(server_mod, "_spawn_plan", side_effect=lambda pl, account=None: spawned.append(account)):
            c3, r3 = self._req("POST", "/api/auto/run-now", {})
        self.assertEqual(c3, 200, r3)
        self.assertEqual(spawned, [None])  # 单账号任务走主槽位 account=None（而非残留的 [acc_a, acc_b]）

    def test_start_empty_body_when_rt_plan_none_returns_400_not_500(self):
        server_mod.RT.plan = None
        c, r = self._req("POST", "/api/start", {})
        self.assertEqual(c, 400, r)
        self.assertFalse(r.get("ok"))
        c_bad, r_bad = self._req("POST", "/api/start", {"plan": "not_a_dict"})
        self.assertEqual(c_bad, 400, r_bad)
        # 确保 Failed 请求未锁死占位集合且未提前向 /api/status 暴露空槽位
        self.assertNotIn("", server_mod.RT._reserving)
        self.assertNotIn("", server_mod.RT.slots)

    def test_concurrent_start_same_account_atomic_409_and_rollback(self):
        dispatched = []
        probe_entered = threading.Event()
        probe_release = threading.Event()
        orig_live = server_mod._live_window_for

        def slow_live(acc):
            probe_entered.set()
            probe_release.wait(timeout=4.0)
            return orig_live(acc)

        def fake_run(pl, account=None):
            dispatched.append(account)

        plan_a = {"assignments": [{"index": 1, "pairs": [{"target": "A好友1", "username": "wxid_fa1", "text": "并发测试"}]}]}
        with mock.patch.object(server_mod, "_live_window_for", side_effect=slow_live), \
                mock.patch.object(server_mod, "_run_plan", side_effect=fake_run):
            results = {}

            def worker(idx):
                results[idx] = self._req("POST", "/api/start", {"account": self.acc_a, "plan": plan_a})

            t1 = threading.Thread(target=worker, args=(1,))
            t1.start()
            self.assertTrue(probe_entered.wait(timeout=2.0))
            # t1 仍在慢速 _live_window_for 探测期：同账号并发请求必须立刻被 409 拦下，且不向 /api/status 暴露假槽
            self.assertNotIn(self.acc_a, server_mod.RT.slots)
            c2, r2 = self._req("POST", "/api/start", {"account": self.acc_a, "plan": plan_a})
            self.assertEqual(c2, 409, r2)
            c_jobs, r_jobs = self._req("POST", "/api/start", {"jobs": [{"account": self.acc_a, "plan": plan_a}]})
            self.assertEqual(c_jobs, 409, r_jobs)

            probe_release.set()
            t1.join(timeout=4.0)
            self.assertEqual(results[1][0], 200, results[1])

            for _ in range(30):
                if dispatched and not server_mod.RT.running_of(self.acc_a) and self.acc_a not in server_mod.RT._reserving:
                    break
                time.sleep(0.05)
            self.assertEqual(dispatched, [self.acc_a])

            # 预检失败（如联系人无效 400）必须完整释放占位，后续合法请求应正常 200
            bad_plan = {"assignments": [{"index": 1, "pairs": [{"target": "不存在的幽灵", "username": "wxid_ghost", "text": "x"}]}]}
            c_fail, _ = self._req("POST", "/api/start", {"account": self.acc_a, "plan": bad_plan})
            self.assertEqual(c_fail, 400)
            self.assertNotIn(self.acc_a, server_mod.RT._reserving)
            c_retry, _ = self._req("POST", "/api/start", {"account": self.acc_a, "plan": plan_a})
            self.assertEqual(c_retry, 200)
            th = server_mod.RT.slot(self.acc_a).get("thread")
            if th:
                th.join(timeout=2.0)

    def test_contacts_resolve_db_dir_passes_data_dir_for_manual_wechat_db_dir(self):
        import settings as settings_mod
        import userdata as userdata_mod
        custom_wx = os.path.join(self.root, "custom_wx_root")
        os.makedirs(os.path.join(custom_wx, "wxid_custom", "db_storage"), exist_ok=True)
        old_cfg = userdata_mod._configured_root
        try:
            userdata_mod._configured_root = self.root
            settings_mod.save(self.data_dir, {"wechat_db_dir": custom_wx})
            wxdir_mod = contacts_mod.wxdir
            wxdir_mod.clear_cache()
            resolved = contacts_mod._resolve_db_dir()
            self.assertEqual(os.path.abspath(resolved or ""), os.path.abspath(custom_wx))
        finally:
            userdata_mod._configured_root = old_cfg
            settings_mod.save(self.data_dir, {"wechat_db_dir": ""})
            contacts_mod.wxdir.clear_cache()

    def test_dev_diagnostics_redacts_all_user_info_and_secrets(self):
        import devdiag as devdiag_mod

        raw = (
            "Error for wxid_secret_999 (我A) in grp_vip_88@chatroom gh_pub_123 "
            "at C:\\Users\\AlicePersonal\\WeChat\\data token=tok_abc123 "
            "key=0123456789abcdef0123456789abcdef ?account=wxid_secret_999&manual=C:\\Users\\AlicePersonal"
        )
        red = devdiag_mod.redact_text(
            raw,
            extra_secrets=["我A", "wxid_srv_a_1111"],
            data_dir=self.data_dir,
            root_dir=self.root,
            token="tok_abc123",
        )
        for forbidden in ("wxid_secret_999", "我A", "grp_vip_88@chatroom", "gh_pub_123", "AlicePersonal", "tok_abc123", "0123456789abcdef0123456789abcdef"):
            self.assertNotIn(forbidden, red, f"Leaked PII/secret: {forbidden} in {red}")

        server_mod.DEV_DIAG.clear()
        server_mod.RT.slot(self.acc_a)["last_error"] = "Send failed for wxid_srv_a_1111"
        server_mod.RT.log("ERROR", "发送失败：我A -> wxid_fa1 / grp_vip_1@chatroom", account=self.acc_a)
        # 触发一次 400 请求记录流水
        c_bad, _ = self._req("POST", "/api/start", {"account": self.acc_a})
        self.assertEqual(c_bad, 400)

        c, snap = self._req("GET", "/api/dev/diagnostics")
        self.assertEqual(c, 200, snap)
        self.assertTrue(snap.get("redacted"))
        serialized = json.dumps(snap, ensure_ascii=False)
        for forbidden in (self.acc_a, "我A", "wxid_fa1", "grp_vip_1@chatroom"):
            self.assertNotIn(forbidden, serialized, f"Leaked user info {forbidden} in /api/dev/diagnostics!")
        self.assertEqual(snap["runtime"]["slots"][0]["slot"], "slot#1")
        c_clr, r_clr = self._req("POST", "/api/dev/clear", {})
        self.assertEqual(c_clr, 200, r_clr)
        self.assertTrue(r_clr.get("ok"))

    def test_logs_download_zip_includes_wechat_version_and_logs(self):
        import io
        import urllib.request
        import zipfile
        import sender as sender_mod

        os.makedirs(server_mod.LOG_DIR, exist_ok=True)
        run_log = os.path.join(server_mod.LOG_DIR, "run-20261202.log")
        with open(run_log, "w", encoding="utf-8") as f:
            f.write("[12:00:00] INFO 已连接微信窗口 hwnd=123（微信 4.2.0.53）\n")

        with mock.patch.object(server_mod.sender, "detect_wechat_version", return_value="4.2.0.53"), \
             mock.patch.object(server_mod.sender, "find_wechat_windows", return_value=[]):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/logs/download")
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("application/zip", resp.headers.get("Content-Type", ""))
                raw = resp.read()
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = zf.namelist()
            self.assertIn("env_summary.txt", names)
            self.assertIn("logs/run-20261202.log", names)
            env_txt = zf.read("env_summary.txt").decode("utf-8")
            self.assertIn("wechat_version: 4.2.0.53", env_txt)

    def test_eula_and_settings_schema_primary_and_desc(self):
        import settings as settings_mod
        desc_res = settings_mod.describe(self.data_dir)
        groups = desc_res["groups"]
        self.assertTrue(len(groups) >= 4)
        self.assertTrue(all(g.get("primary") for g in groups[:4]))
        self.assertTrue(all(not g.get("primary") for g in groups[4:]))
        for g in groups:
            for item in g["items"]:
                self.assertTrue((item.get("desc") or "").strip(), f"Missing desc for {item['key']}")

        c0, r0 = self._req("GET", "/api/eula")
        self.assertEqual(c0, 200)
        self.assertFalse(r0.get("accepted"))
        c1, r1 = self._req("POST", "/api/eula/accept", {})
        self.assertEqual(c1, 200)
        self.assertTrue(r1.get("accepted"))
        c2, r2 = self._req("GET", "/api/eula")
        self.assertEqual(c2, 200)
        self.assertTrue(r2.get("accepted"))

    def test_wxdir_manual_overrides_cache_and_probes_nested_levels(self):
        import wxdir as wxdir_mod
        wxdir_mod.clear_cache()
        base = os.path.join(self.root, "wx_custom")
        db_sub = os.path.join(base, "Tencent", "xwechat_files", "wxid_test_1", "db_storage", "contact")
        os.makedirs(db_sub, exist_ok=True)
        expected = os.path.join(base, "Tencent", "xwechat_files")

        # 先缓存一次 auto/none，验证传入 manual 时不会被旧缓存挡住
        with mock.patch.object(wxdir_mod, "_scan_candidates", return_value=[]):
            d0, s0 = wxdir_mod.resolve("", use_cache=True)
            self.assertIn(s0, ("auto", "none"))

        # 选到 db_storage 子目录或上两层父目录都能自动对齐到 xwechat_files
        d1, s1 = wxdir_mod.resolve(db_sub, use_cache=True)
        self.assertEqual(os.path.normcase(d1), os.path.normcase(expected))
        self.assertEqual(s1, "setting")

        d2, s2 = wxdir_mod.resolve(base, use_cache=True)
        self.assertEqual(os.path.normcase(d2), os.path.normcase(expected))
        self.assertEqual(s2, "setting")
        wxdir_mod.clear_cache()


if __name__ == "__main__":
    unittest.main()
