# -*- coding: utf-8 -*-
"""Harness self-verification smoke tests (Tier 0 — must pass 100% independently)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tests.e2e import REPO_ROOT, wx_fixtures
from tests.e2e.cdp_client import HeadlessBrowser
from tests.e2e.harness import (
    MASTER_KEY_A,
    MASTER_KEY_B,
    SimServerHandle,
    _scratch_base,
    assert_clean_page,
    make_default_account,
    open_console,
    open_msel_panel,
)
from tests.e2e.sim_os import SimOSState


def _snapshot_tree(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    snap = {}
    for root, dirs, files in os.walk(path):
        for fn in files:
            p = os.path.join(root, fn)
            try:
                st = os.stat(p)
                snap[os.path.relpath(p, path)] = (st.st_size, st.st_mtime_ns)
            except OSError:
                pass
    return snap


class TestHarnessSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def test_smoke_01_isolated_temp_data_root_no_repo_leakage(self) -> None:
        watched = ("data", "logs", "shots", "cache")
        before = {d: _snapshot_tree(os.path.join(REPO_ROOT, d)) for d in watched}

        acc = make_default_account("A")
        with SimServerHandle([acc]) as srv:
            code, paths = srv.get_json("/api/paths")
            self.assertEqual(code, 200)
            self.assertEqual(os.path.normcase(paths["root"]), os.path.normcase(srv.data_root))

            code, accs = srv.get_json("/api/accounts")
            self.assertEqual(code, 200)
            names = [a["account"] for a in accs["accounts"]]
            self.assertEqual(names, [acc["account"]])

            code, contacts = srv.get_json(f"/api/contacts?account={acc['account']}")
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(contacts["groups"]), 2)
            self.assertGreaterEqual(len(contacts["friends"]), 2)

        after = {d: _snapshot_tree(os.path.join(REPO_ROOT, d)) for d in watched}
        self.assertEqual(before, after, "E2E run leaked/modified files in repo root!")

    def test_smoke_02_sqlcipher4_roundtrip_and_append(self) -> None:
        from wechatauto import WeChatDB

        tmp = tempfile.mkdtemp(prefix="wcs-sqlcipher-smoke-", dir=_scratch_base())
        try:
            wxdir = os.path.join(tmp, "wxdir")
            workdir_a = os.path.join(tmp, "workA")
            workdir_b = os.path.join(tmp, "workB")

            wx_fixtures.build_mock_account_dbs(
                wxdir,
                account="wxid_accA_1111",
                wxid="wxid_accA_1111",
                nickname="测试号A",
                master_key_hex=MASTER_KEY_A,
                groups=[{"username": "grpA@chatroom", "nick_name": "群A", "member_count": 5}],
                friends=[{"username": "wxid_fA", "nick_name": "好友A"}],
                sessions=[{"username": "grpA@chatroom", "is_hidden": 0}],
                initial_messages={"grpA@chatroom": [{"content": "初始消息A"}]},
            )
            wx_fixtures.build_mock_account_dbs(
                wxdir,
                account="wxid_accB_2222",
                wxid="wxid_accB_2222",
                nickname="测试号B",
                master_key_hex=MASTER_KEY_B,
                groups=[{"username": "grpB@chatroom", "nick_name": "群B", "member_count": 4}],
                friends=[{"username": "wxid_fB", "nick_name": "好友B"}],
                sessions=[{"username": "grpB@chatroom", "is_hidden": 0}],
                initial_messages={"grpB@chatroom": [{"content": "初始消息B"}]},
            )

            db_a = WeChatDB(
                db_dir=wxdir,
                account="wxid_accA_1111",
                master_key=MASTER_KEY_A,
                workdir=workdir_a,
                keys_file=os.path.join(workdir_a, "keys.json"),
            )
            self.assertEqual(db_a.unkeyed, [])
            sess_a = db_a.get_sessions()
            self.assertEqual([s["username"] for s in sess_a], ["grpA@chatroom"])
            msgs_a = db_a.get_messages("grpA@chatroom")
            self.assertEqual(msgs_a[0]["content"], "初始消息A")

            # Verify cross-key isolation: MASTER_KEY_B cannot decrypt Account A
            db_b = WeChatDB(
                db_dir=wxdir,
                account="wxid_accB_2222",
                master_key=MASTER_KEY_B,
                workdir=workdir_b,
                keys_file=os.path.join(workdir_b, "keys.json"),
            )
            self.assertEqual(db_b.get_messages("grpB@chatroom")[0]["content"], "初始消息B")

            # Append encrypted message to Account A and verify real WeChatDB read-back
            wx_fixtures.append_encrypted_message(
                wxdir,
                "wxid_accA_1111",
                "grpA@chatroom",
                "追加回读校验消息_12345",
                local_type=1,
                sender_username="wxid_accA_1111",
            )
            msgs_a2 = db_a.get_messages("grpA@chatroom")
            self.assertTrue(any("追加回读校验消息_12345" in (m.get("content") or "") for m in msgs_a2))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_smoke_03_headless_cdp_render_and_drag_box(self) -> None:
        acc = make_default_account("A")
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                title = page.eval("document.title", await_promise=False)
                self.assertIn("微信", title)
                open_msel_panel(page)
                rect = page.get_rect("#mselList")
                self.assertGreater(rect["width"], 50)
                self.assertGreater(rect["height"], 20)

                # Dispatch real pointer drag across #mselList
                page.drag_box(
                    rect["left"] + 15,
                    rect["top"] + 10,
                    rect["left"] + 120,
                    rect["top"] + min(60, rect["height"] - 5),
                    steps=8,
                )
                assert_clean_page(page)
            finally:
                page.close()

    def test_smoke_04_sim_os_overlap_monitor_catches_intentional_overlap(self) -> None:
        tmp = tempfile.mkdtemp(prefix="wcs-overlap-smoke-", dir=_scratch_base())
        try:
            trace_path = os.path.join(tmp, "trace.jsonl")
            state_path = os.path.join(tmp, "sim_state.json")
            st = SimOSState(
                {
                    "trace_path": trace_path,
                    "state_path": state_path,
                    "send_delay_ms": 80,
                    "op_delay_ms": 10,
                    "instances": [{"hwnd": 0x10010, "pid": 51001, "account": "accA", "wxid": "accA"}],
                }
            )

            barrier = threading.Barrier(2)

            def _unlocked_worker(hwnd: int) -> None:
                barrier.wait(timeout=3.0)
                with st.critical("uia_input", hwnd=hwnd, delay_s=0.08, detail="intentional_overlap"):
                    pass

            t1 = threading.Thread(target=_unlocked_worker, args=(0x10010,))
            t2 = threading.Thread(target=_unlocked_worker, args=(0x20020,))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            self.assertGreaterEqual(len(st.violations), 1, "Overlap monitor failed to catch concurrent OS entry!")
            with open(trace_path, "r", encoding="utf-8") as f:
                lines = f.read()
            self.assertIn("CONCURRENCY_VIOLATION", lines)

            # Now reset violations and confirm serialized execution produces zero violations
            st.violations.clear()
            lock = threading.RLock()

            def _locked_worker(hwnd: int) -> None:
                with lock:
                    with st.critical("uia_input", hwnd=hwnd, delay_s=0.03, detail="serialized"):
                        pass

            t3 = threading.Thread(target=_locked_worker, args=(0x10010,))
            t4 = threading.Thread(target=_locked_worker, args=(0x20020,))
            t3.start()
            t4.start()
            t3.join(timeout=5.0)
            t4.join(timeout=5.0)
            self.assertEqual(len(st.violations), 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_smoke_05_sim_os_catches_foreground_and_clipboard_continuity_violations(self) -> None:
        from tests.e2e.sim_os import _BaseMockControl, _MockChatInputField

        tmp = tempfile.mkdtemp(prefix="wcs-fg-clip-smoke-", dir=_scratch_base())
        try:
            trace_path = os.path.join(tmp, "trace.jsonl")
            state_path = os.path.join(tmp, "sim_state.json")
            st = SimOSState(
                {
                    "trace_path": trace_path,
                    "state_path": state_path,
                    "send_delay_ms": 5,
                    "op_delay_ms": 1,
                    "instances": [
                        {"hwnd": 0x10010, "pid": 51001, "account": "accA", "wxid": "accA", "gate_active": True},
                        {"hwnd": 0x20020, "pid": 52002, "account": "accB", "wxid": "accB", "gate_active": True},
                    ],
                }
            )
            inst_a, inst_b = st.instances[0], st.instances[1]

            # 1) Foreground mismatch on Click & SendKeys must record CONCURRENCY_VIOLATION
            st.foreground_hwnd = inst_b.hwnd
            _BaseMockControl(st, inst_a).Click()
            _BaseMockControl(st, inst_a).SendKeys("{Home}")
            self.assertEqual(len(st.violations), 2)
            self.assertTrue(all(v["section"] == "foreground_mismatch" for v in st.violations))

            # 2) Ctrl+V with empty clipboard must record CONCURRENCY_VIOLATION
            st.violations.clear()
            st.foreground_hwnd = inst_a.hwnd
            _MockChatInputField(st, inst_a).SendKeys("{Ctrl}v")
            self.assertEqual(len(st.violations), 1)
            self.assertEqual(st.violations[0]["section"], "clipboard_empty")

            # 3) Ctrl+V when clipboard was written by another window/thread must record CONCURRENCY_VIOLATION
            st.violations.clear()
            done = threading.Event()

            def _other_writer() -> None:
                st.clipboard_data = {"format": 8, "size": 16}
                st.clipboard_writer_hwnd = inst_b.hwnd
                st.clipboard_writer_tid = threading.get_ident()
                done.set()

            t = threading.Thread(target=_other_writer)
            t.start()
            done.wait(timeout=2.0)
            t.join(timeout=2.0)

            _MockChatInputField(st, inst_a).SendKeys("{Ctrl}v")
            self.assertEqual(len(st.violations), 1)
            self.assertEqual(st.violations[0]["section"], "clipboard_owner_mismatch")

            # 4) Proper foreground + same-thread clipboard write passes with 0 violations
            st.violations.clear()
            st.clipboard_data = {"format": 8, "size": 16}
            st.clipboard_writer_hwnd = inst_a.hwnd
            st.clipboard_writer_tid = threading.get_ident()
            _MockChatInputField(st, inst_a).SendKeys("{Ctrl}v")
            self.assertEqual(len(st.violations), 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
