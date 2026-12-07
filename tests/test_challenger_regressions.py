# -*- coding: utf-8 -*-
"""Gate 2 Challenger Regression Tests (R1 / R2 / R3).

Captures reproducible boundary, homonym-disambiguation, verification,
integer-second persistence, and static-path security regressions without
touching real desktop windows or real WeChat data directories.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
for p in (BACKEND, ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import planner as planner_mod  # noqa: E402
import scheduler as scheduler_mod  # noqa: E402
import sender as sender_mod  # noqa: E402
import server as server_mod  # noqa: E402
import settings as settings_mod  # noqa: E402


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class _FakeSearchValuePattern:
    def __init__(self, st: dict):
        self._st = st

    @property
    def Value(self) -> str:
        return self._st["query"]

    def SetValue(self, val: str) -> None:
        self._st["query"] = str(val or "")
        self._st["search_open"] = bool(self._st["query"])


class _FakeCtrl:
    def __init__(self, st: dict, aid: str = "", name: str = "", cls: str = "", ctype: str = "Control"):
        self._st = st
        self.AutomationId = aid
        if not isinstance(getattr(type(self), "Name", None), property):
            self.Name = name
        self.ClassName = cls
        self.ControlTypeName = ctype
        self.BoundingRectangle = _FakeRect(40, 20, 220, 44)

    def Exists(self, _t: float = 0.2) -> bool:
        return True

    def Click(self) -> None:
        pass

    def GetChildren(self):
        return []

    def GetParentControl(self):
        return None

    def EditControl(self, **_kw):
        return None

    def GroupControl(self, **_kw):
        return None

    def ListControl(self, **_kw):
        return None

    def ButtonControl(self, **_kw):
        return None


class _FakeSearchBox(_FakeCtrl):
    def __init__(self, st: dict):
        super().__init__(st, aid="search_input", name="搜索", cls="mmui::XValidatorTextEdit", ctype="EditControl")

    def Click(self) -> None:
        self._st["search_focused"] = True

    def GetValuePattern(self):
        return _FakeSearchValuePattern(self._st)


class _FakeSearchItem(_FakeCtrl):
    def __init__(self, st: dict, username: str, name: str):
        super().__init__(st, aid=f"search_item_{username}", name=name, cls="mmui::SearchItemCell", ctype="ListItemControl")
        self.username = username

    def Click(self) -> None:
        self._st["current_chat_name"] = self.Name
        self._st["current_chat_username"] = self.username
        self._st["search_open"] = False
        self._st["search_focused"] = False
        self._st["query"] = ""
        self._st["clicks"].append(self.username)


class _FakeNetworkItem(_FakeCtrl):
    def __init__(self, st: dict):
        super().__init__(st, aid="search_network_item", name=f"搜索网络结果 {st['query']}", cls="mmui::SearchNetworkCell", ctype="ListItemControl")

    def Click(self) -> None:
        self._st["current_chat_name"] = "搜一搜"
        self._st["current_chat_username"] = ""
        self._st["clicks"].append("NETWORK")


class _FakeSearchList(_FakeCtrl):
    def __init__(self, st: dict, item_builder):
        super().__init__(st, aid="search_list", name="搜索结果", cls="mmui::SearchList", ctype="ListControl")
        self._item_builder = item_builder

    def Exists(self, _t: float = 0.2) -> bool:
        return bool(self._st["search_open"] and self._st["query"])

    def GetChildren(self):
        if not self.Exists():
            return []
        return self._item_builder(self._st)


class _FakeInputField(_FakeCtrl):
    def __init__(self, st: dict):
        super().__init__(st, cls="mmui::ChatInputField", ctype="EditControl")

    @property
    def Name(self) -> str:
        return self._st["current_chat_name"]


class _FakeRoot(_FakeCtrl):
    def __init__(self, st: dict, item_builder):
        super().__init__(st, cls="mmui::MainWindow", ctype="WindowControl")
        self._item_builder = item_builder

    def GroupControl(self, AutomationId: str = "", ClassName: str = "", **_kw):
        if AutomationId == "MainView":
            return _FakeCtrl(self._st, aid="MainView", cls="mmui::MainView")
        if ClassName == "mmui::XSearchField":
            return _FakeCtrl(self._st, cls="mmui::XSearchField")
        null = _FakeCtrl(self._st)
        null.Exists = lambda _t=0.2: False
        return null

    def ListControl(self, AutomationId: str = "", **_kw):
        if AutomationId == "search_list":
            return _FakeSearchList(self._st, self._item_builder)
        null = _FakeCtrl(self._st)
        null.Exists = lambda _t=0.2: False
        return null

    def EditControl(self, AutomationId: str = "", ClassName: str = "", Name: str = "", **_kw):
        if AutomationId in ("search_input", "search_field", "search_edit") or ClassName == "mmui::XValidatorTextEdit" or Name == "搜索":
            return _FakeSearchBox(self._st)
        if ClassName == "mmui::ChatInputField":
            return _FakeInputField(self._st)
        null = _FakeCtrl(self._st)
        null.Exists = lambda _t=0.2: False
        return null

    def ButtonControl(self, **_kw):
        null = _FakeCtrl(self._st)
        null.Exists = lambda _t=0.2: False
        return null


def _make_engine(st: dict, item_builder):
    eng = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
    eng.hwnd = 9001
    eng.account = None
    eng.db_dir = None
    eng.db = None
    eng._client_type = "4x"
    eng.interaction_lock = threading.RLock()
    eng._last_opened_username = None
    eng.last_open_error = None
    eng.last_open_reason = None
    eng.last_session_error = None
    eng.should_stop = lambda: False
    eng._skip_ensure_alive = True
    eng.root = _FakeRoot(st, item_builder)
    return eng


def _fake_sendkeys(st: dict, keys: str, **_kw):
    if "{Ctrl}f" in keys:
        st["search_focused"] = True
        st["search_open"] = True
    if "{Ctrl}a" in keys and "{BackSpace}" in keys and st["search_focused"]:
        st["query"] = ""
    if "{Esc}" in keys:
        st["search_open"] = False
        st["search_focused"] = False
        st["query"] = ""


class TestR1ChallengerRegressions(unittest.TestCase):
    def _patch_win_auto(self, st: dict):
        fake_w32 = types.SimpleNamespace(
            IsWindow=lambda h: int(h) == 9001,
            IsIconic=lambda _h: False,
            IsWindowVisible=lambda _h: True,
            ShowWindow=lambda _h, _c: True,
            GetForegroundWindow=lambda: 9001,
            SetForegroundWindow=lambda _h: True,
            BringWindowToTop=lambda _h: True,
            GetWindowRect=lambda _h: (100, 100, 1000, 750),
            GetClassName=lambda _h: "Qt51514QWindowIcon",
        )
        fake_auto = types.SimpleNamespace(
            SendKeys=lambda keys, waitTime=0.05: _fake_sendkeys(st, keys),
        )
        return (
            mock.patch.object(sender_mod, "win32gui", fake_w32),
            mock.patch.object(sender_mod, "auto", fake_auto),
        )

    def test_homonym_fresh_engine_must_not_skip_when_other_homonym_open(self):
        """Fresh SendEngine (_last_opened_username=None) must NOT skip open_chat
        when WeChat already has a different homonym open with the same display name.
        """
        st = {
            "current_chat_name": "同名群",
            "current_chat_username": "wxid_dup_a@chatroom",
            "search_focused": False,
            "search_open": False,
            "query": "",
            "clicks": [],
        }

        def builder(s):
            if "同名群" in s["query"]:
                return [
                    _FakeSearchItem(s, "wxid_dup_a@chatroom", "同名群"),
                    _FakeSearchItem(s, "wxid_dup_b@chatroom", "同名群"),
                    _FakeNetworkItem(s),
                ]
            return [_FakeNetworkItem(s)]

        eng = _make_engine(st, builder)
        p1, p2 = self._patch_win_auto(st)
        with p1, p2:
            ok, err = eng.open_chat("同名群", username="wxid_dup_b@chatroom", timeout=4.0)
        self.assertTrue(ok, err)
        self.assertEqual(st["current_chat_username"], "wxid_dup_b@chatroom")
        self.assertIn("wxid_dup_b@chatroom", st["clicks"])

    def test_verify_chat_rejects_distinct_numbered_group_suffix(self):
        """Target '测试群(1)' / '研发测试群(1)' must NOT match open chat '测试群(2)' / '研发测试群(2)'."""
        st = {
            "current_chat_name": "测试群(2)",
            "current_chat_username": "wxid_2@chatroom",
            "search_focused": False,
            "search_open": False,
            "query": "",
            "clicks": [],
        }
        eng = _make_engine(st, lambda s: [])
        self.assertFalse(eng._verify_chat("测试群(1)", timeout=0.05))
        st["current_chat_name"] = "研发测试群(2)"
        self.assertFalse(eng._already_in_chat("研发测试群(1)", None))
        self.assertFalse(eng._verify_chat("研发测试群(1)", timeout=0.05))

    def test_verify_chat_and_already_in_chat_reject_substring_mismatch(self):
        """Open chat '山西旅游' or '群' must NOT falsely match target '山西旅游群' / '测试群聊'."""
        st = {
            "current_chat_name": "山西旅游",
            "current_chat_username": "wxid_tour@chatroom",
            "search_focused": False,
            "search_open": False,
            "query": "",
            "clicks": [],
        }
        eng = _make_engine(st, lambda s: [])
        self.assertFalse(eng._already_in_chat("山西旅游群", None))
        self.assertFalse(eng._verify_chat("山西旅游群", timeout=0.05))
        st["current_chat_name"] = "群"
        self.assertFalse(eng._verify_chat("测试群聊", timeout=0.05))

    def test_special_symbol_progressive_fallback_avoids_false_match_and_network_cutoff(self):
        """Progressive fallback for '╰‿╯山西☜☞陕西-物流信息群' skips '山西旅游群' and network rows."""
        st = {
            "current_chat_name": "",
            "current_chat_username": "",
            "search_focused": False,
            "search_open": False,
            "query": "",
            "clicks": [],
        }

        def builder(s):
            q = s["query"]
            # Full name & long tokens miss; only short key '山西' hits both unrelated & target
            if q == "山西":
                return [
                    _FakeSearchItem(s, "wxid_tour@chatroom", "山西旅游群"),
                    _FakeSearchItem(s, "wxid_sx@chatroom", "╰‿╯山西☜☞陕西-物流信息群"),
                    _FakeNetworkItem(s),
                ]
            return [_FakeNetworkItem(s)]

        eng = _make_engine(st, builder)
        p1, p2 = self._patch_win_auto(st)
        with p1, p2:
            ok, err = eng.open_chat("╰‿╯山西☜☞陕西-物流信息群", timeout=5.0)
        self.assertTrue(ok, err)
        self.assertEqual(st["current_chat_username"], "wxid_sx@chatroom")
        self.assertNotIn("wxid_tour@chatroom", st["clicks"])
        self.assertNotIn("NETWORK", st["clicks"])

    def test_network_row_before_local_results_never_clicked(self):
        """If '搜索网络结果' appears first in search_list, stop scanning and clean up."""
        st = {
            "current_chat_name": "",
            "current_chat_username": "",
            "search_focused": False,
            "search_open": False,
            "query": "",
            "clicks": [],
        }

        def builder(s):
            return [
                _FakeNetworkItem(s),
                _FakeSearchItem(s, "wxid_test@chatroom", "测试 (3)"),
            ]

        eng = _make_engine(st, builder)
        p1, p2 = self._patch_win_auto(st)
        with p1, p2:
            ok, reason = eng.open_chat("测试", timeout=3.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "search_network_only")
        self.assertEqual(st["clicks"], [])
        self.assertFalse(st["search_open"])
        self.assertEqual(st["query"], "")


class TestR2AndR3ChallengerRegressions(unittest.TestCase):
    def test_settings_save_atomic_no_disk_corruption_and_unit_lock(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(settings_mod.save(td, {"interval_min": 12, "interval_max": 24})["ok"])
            cfg_path = os.path.join(td, settings_mod.SETTINGS_FILE)
            with open(cfg_path, "r", encoding="utf-8") as f:
                before = f.read()

            for bad in (
                {"interval_unit": "minutes"},
                {"interval_min": True},
                {"interval_min": 0},
                {"interval_max": 36001},
                {"interval_min": 3.5},
                {"interval_min": "5.0"},
                {"interval_min": "1e2"},
                {"interval_min": float("nan")},
                {"interval_min": 50, "interval_max": 10},
                {"interval_min": 15, "unknown_key": 1},
            ):
                r = settings_mod.save(td, bad)
                self.assertFalse(r["ok"], f"Expected failure for {bad}")
                with open(cfg_path, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), before, f"Disk modified on invalid save {bad}")

    def test_planner_and_scheduler_reject_invalid_interval_bounds(self):
        for bad in (True, False, 0, -5, 36001, 3.5, "3.5", "5.0", "1e2", float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"build_plan accepted {bad!r}"):
                planner_mod.build_plan(["hi"], ["t1"], interval_min=bad, interval_max=300)
            with self.assertRaises(ValueError, msg=f"build_events accepted {bad!r}"):
                scheduler_mod.build_events(["t1"], None, interval_min=bad, interval_max=300)

    def test_server_static_handler_blocks_windows_backslash_outside_frontend(self):
        """GET /C:\\...\\outside.js must NOT bypass FRONTEND_DIR containment on Windows."""
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        ascii_tmp = os.path.join(os.environ.get("LOCALAPPDATA", r"C:\Windows"), "Temp")
        if not os.path.isdir(ascii_tmp):
            ascii_tmp = r"C:\Windows\Temp"
        try:
            with tempfile.NamedTemporaryFile(dir=ascii_tmp, suffix=".js", delete=False) as f:
                f.write(b"// outside-frontend-canary\n")
                outside_js = f.name
            try:
                url = f"http://127.0.0.1:{port}/{outside_js}"
                try:
                    with urllib.request.urlopen(url, timeout=5) as resp:
                        status = resp.status
                except urllib.error.HTTPError as exc:
                    status = exc.code
                self.assertEqual(status, 404, f"Static handler leaked outside file {outside_js} with HTTP {status}")
            finally:
                if os.path.exists(outside_js):
                    os.remove(outside_js)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
