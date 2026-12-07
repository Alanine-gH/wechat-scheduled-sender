# -*- coding: utf-8 -*-
"""Tier 3 E2E Pairwise Combinatorial Suite: all 10 pairs across F1-F5."""
from __future__ import annotations

import os
import sys
import time
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tests.e2e.cdp_client import HeadlessBrowser
from tests.e2e.harness import (
    SimServerHandle,
    _scratch_base,
    assert_clean_page,
    find_select_all_selector,
    get_msel_items,
    get_selected_metrics,
    make_default_account,
    open_console,
    open_msel_panel,
)


class TestTier3Pairwise(unittest.TestCase):
    """Covers all 10 feature pairs: (F1,F2), (F1,F3), (F1,F4), (F1,F5), (F2,F3), (F2,F4), (F2,F5), (F3,F4), (F3,F5), (F4,F5)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def test_p01_f1_x_f2_ui_select_all_and_drag_exclude_unfindable(self) -> None:
        """F1 x F2: Drag-box and '全选' only submit findable contacts cleanly."""
        acc = make_default_account(
            "A",
            groups=[
                {"username": "ok1@chatroom", "nick_name": "正常群1", "member_count": 5},
                {"username": "bad_hidden@chatroom", "nick_name": "", "member_count": 4},
                {"username": "ok2@chatroom", "nick_name": "正常群2", "member_count": 6},
            ],
            friends=[{"username": "wxid_okf", "nick_name": "正常好友"}],
            sessions=[
                {"username": "ok1@chatroom", "is_hidden": 0},
                {"username": "bad_hidden@chatroom", "is_hidden": 1},
                {"username": "ok2@chatroom", "is_hidden": 0},
                {"username": "wxid_okf", "is_hidden": 0},
            ],
            uia_sessions=[
                {"username": "ok1@chatroom", "name": "正常群1"},
                {"username": "ok2@chatroom", "name": "正常群2"},
                {"username": "wxid_okf", "name": "正常好友"},
            ],
        )
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                metrics = get_selected_metrics(page)
                chip_keys = {c["key"] for c in metrics["chips"]}
                self.assertIn("group::ok1@chatroom", chip_keys)
                self.assertIn("group::ok2@chatroom", chip_keys)
                self.assertIn("friend::wxid_okf", chip_keys)
                self.assertNotIn("group::bad_hidden@chatroom", chip_keys)

                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                page.click("#genPlan")
                page.wait_for("document.querySelector('#planSum')?.textContent?.includes('覆盖 3 个目标')", timeout=6.0)
                assert_clean_page(page)
            finally:
                page.close()

    def test_p02_f1_x_f3_multi_select_across_two_bound_accounts(self) -> None:
        """F1 x F3: Two PID-bound accounts switch and render independent multi-select lists."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            page = open_console(self.browser, srv)
            try:
                page.select_option("#accountSel", acc_a["account"])
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('A群一')", timeout=5.0)
                open_msel_panel(page)
                items_a = get_msel_items(page)
                self.assertTrue(any("A群一" in it["name"] for it in items_a))

                page.select_option("#accountSel", acc_b["account"])
                page.wait_for(
                    "document.querySelector('#mselList')?.textContent?.includes('B群一')",
                    timeout=5.0,
                )
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], 4)
                assert_clean_page(page)
            finally:
                page.close()

    def test_p03_f1_x_f4_drag_box_select_to_send_engine_db_verify(self) -> None:
        """F1 x F4: Real CDP drag-box selects targets -> #startBtn -> SendEngine delivers & DB verifies."""
        acc = make_default_account("A")
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                items = get_msel_items(page)
                r0, r1 = items[0]["rect"], items[1]["rect"]
                page.drag_box(r0["left"] + 15, r0["top"] + 4, r1["left"] + 120, r1["bottom"] - 4, steps=10)
                self.assertEqual(get_selected_metrics(page)["mSelected"], 2)

                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                page.set_input_value("#iMin", "1")
                page.set_input_value("#iMax", "1")
                page.click("#startBtn")
                st = srv.wait_until_idle(timeout=20.0, account=acc["account"])
                self.assertEqual(st["accounts"][acc["account"]]["progress"]["sent"], 2)
                self.assertEqual(srv.get_violations(), [])
                assert_clean_page(page)
            finally:
                page.close()

    def test_p04_f1_x_f5_ui_select_and_dual_orchestration_status(self) -> None:
        """F1 x F5: Select-all on Account A in UI while running dual orchestration & observing live UI status."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=100) as srv:
            page = open_console(self.browser, srv)
            try:
                page.select_option("#accountSel", acc_a["account"])
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('A群一')", timeout=5.0)
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                self.assertEqual(get_selected_metrics(page)["mSelected"], 4)

                # Start both accounts concurrently via /api/start jobs contract
                c, _ = srv.post_json(
                    "/api/start",
                    {
                        "jobs": [
                            {
                                "account": acc_a["account"],
                                "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "P4_A", "delay_seconds": 0.0}]}]},
                            },
                            {
                                "account": acc_b["account"],
                                "plan": {"assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "P4_B", "delay_seconds": 0.0}]}]},
                            },
                        ]
                    },
                )
                self.assertEqual(c, 200)
                st = srv.wait_until_idle(timeout=20.0)
                self.assertEqual(st["progress"]["sent"], 2)
                page.wait_for(
                    "document.querySelector('#pSent')?.textContent?.trim() === '2'",
                    timeout=10.0,
                )
                self.assertEqual(
                    page.eval("document.querySelector('#pSent')?.textContent?.trim()", await_promise=False),
                    "2",
                )
                assert_clean_page(page)
            finally:
                page.close()

    def test_p05_f2_x_f3_duplicate_names_and_wrong_account_across_dual_instances(self) -> None:
        """F2 x F3: Two accounts both have '同名VIP群'; validate & deliver strictly to bound account's wxid."""
        acc_a = make_default_account(
            "A",
            hwnd=0x10010,
            pid=51001,
            groups=[{"username": "vip_A@chatroom", "nick_name": "同名VIP群", "member_count": 5}],
            friends=[],
            sessions=[{"username": "vip_A@chatroom", "is_hidden": 0}],
        )
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            groups=[{"username": "vip_B@chatroom", "nick_name": "同名VIP群", "member_count": 5}],
            friends=[],
            sessions=[{"username": "vip_B@chatroom", "is_hidden": 0}],
        )
        with SimServerHandle([acc_a, acc_b]) as srv:
            # Cross-account username must fail validation on Account A
            c_v, r_v = srv.post_json(
                "/api/contacts/validate",
                {"account": acc_a["account"], "targets": [{"name": "同名VIP群", "username": "vip_B@chatroom"}]},
            )
            self.assertEqual(c_v, 200)
            self.assertFalse(r_v["ok"])

            # Each account sends to its own vip_*@chatroom
            c_s, _ = srv.post_json(
                "/api/start",
                {
                    "jobs": [
                        {
                            "account": acc_a["account"],
                            "plan": {"assignments": [{"index": 1, "pairs": [{"target": "同名VIP群", "username": "vip_A@chatroom", "text": "MSG_FOR_A", "delay_seconds": 0.0}]}]},
                        },
                        {
                            "account": acc_b["account"],
                            "plan": {"assignments": [{"index": 1, "pairs": [{"target": "同名VIP群", "username": "vip_B@chatroom", "text": "MSG_FOR_B", "delay_seconds": 0.0}]}]},
                        },
                    ]
                },
            )
            self.assertEqual(c_s, 200)
            srv.wait_until_idle(timeout=20.0)
            self.assertTrue(any("MSG_FOR_A" in m["content"] for m in srv.read_account_messages(acc_a["account"], "vip_A@chatroom")))
            self.assertTrue(any("MSG_FOR_B" in m["content"] for m in srv.read_account_messages(acc_b["account"], "vip_B@chatroom")))

    def test_p06_f2_x_f4_filter_invalid_plan_never_touches_uia_for_invalid(self) -> None:
        """F2 x F4: filter_invalid=True drops unfindable contact before SendEngine runs."""
        acc = make_default_account(
            "A",
            groups=[
                {"username": "good@chatroom", "nick_name": "好群", "member_count": 5},
                {"username": "bad@chatroom", "nick_name": "", "member_count": 4},
            ],
            friends=[],
            sessions=[
                {"username": "good@chatroom", "is_hidden": 0},
                {"username": "bad@chatroom", "is_hidden": 1},
            ],
            uia_sessions=[{"username": "good@chatroom", "name": "好群"}],
        )
        with SimServerHandle([acc]) as srv:
            c_p, r_p = srv.post_json(
                "/api/plan",
                {"account": acc["account"], "targets": ["好群", "bad@chatroom"], "filter_invalid": True},
            )
            self.assertEqual(c_p, 200)
            plan = r_p["plan"]
            plan["assignments"][0]["pairs"][0]["username"] = "good@chatroom"
            plan["assignments"][0]["pairs"][0]["delay_seconds"] = 0.0
            self.assertEqual(srv.post_json("/api/start", {"account": acc["account"], "plan": plan})[0], 200)
            st = srv.wait_until_idle(timeout=15.0, account=acc["account"])
            self.assertEqual(st["accounts"][acc["account"]]["progress"]["sent"], 1)
            self.assertEqual(st["accounts"][acc["account"]]["progress"]["failed"], 0)
            clicks = [r for r in srv.read_trace() if r.get("event") == "open_chat_click"]
            self.assertTrue(all(c.get("username") != "bad@chatroom" for c in clicks))

    def test_p07_f2_x_f5_dual_jobs_preflight_blocks_partial_invalid_batch(self) -> None:
        """F2 x F5: {jobs: [valid_A, invalid_B]} rejects with 400 before starting A."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            groups=[{"username": "bad_b@chatroom", "nick_name": "", "member_count": 3}],
            friends=[],
            sessions=[{"username": "bad_b@chatroom", "is_hidden": 1}],
            uia_sessions=[],
        )
        with SimServerHandle([acc_a, acc_b]) as srv:
            code, res = srv.post_json(
                "/api/start",
                {
                    "jobs": [
                        {
                            "account": acc_a["account"],
                            "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "A", "delay_seconds": 0.0}]}]},
                        },
                        {
                            "account": acc_b["account"],
                            "plan": {"assignments": [{"index": 1, "pairs": [{"target": "bad_b@chatroom", "username": "bad_b@chatroom", "text": "B", "delay_seconds": 0.0}]}]},
                        },
                    ]
                },
            )
            self.assertEqual(code, 400)
            self.assertFalse(res.get("ok"))
            invalid = res.get("invalid") or []
            self.assertTrue(invalid, f"Expected non-empty 'invalid' list in 400 response, got: {res}")
            self.assertTrue(
                any(
                    item.get("username") == "bad_b@chatroom"
                    or item.get("target") == "bad_b@chatroom"
                    or item.get("code") == "MISSING_DISPLAY_NAME"
                    for item in invalid
                    if isinstance(item, dict)
                ),
                f"Expected invalid entry referencing bad_b@chatroom / MISSING_DISPLAY_NAME, got: {res}",
            )
            self.assertEqual(srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom"), [])

    def test_p08_f3_x_f4_inverted_mtime_pid_bound_concurrent_media_and_text(self) -> None:
        """F3 x F4: Inverted DB mtimes + PID binding + concurrent media & text with 0 violations."""
        now = time.time()
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, mtime=now - 5000)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, mtime=now)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=120) as srv:
            png = srv.create_test_png("p08.png")
            c, _ = srv.post_json(
                "/api/start",
                {
                    "jobs": [
                        {
                            "account": acc_a["account"],
                            "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "P8_A_TEXT", "media_path": png, "delay_seconds": 0.0}]}]},
                        },
                        {
                            "account": acc_b["account"],
                            "plan": {"assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "P8_B_TEXT", "delay_seconds": 0.0}]}]},
                        },
                    ]
                },
            )
            self.assertEqual(c, 200)
            st = srv.wait_until_idle(timeout=25.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)
            self.assertEqual(srv.get_violations(), [])
            self.assertTrue(any("P8_A_TEXT" in m["content"] for m in srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")))
            self.assertTrue(any("P8_B_TEXT" in m["content"] for m in srv.read_account_messages(acc_b["account"], "grp_B_1@chatroom")))

    def test_p09_f3_x_f5_only_bound_live_accounts_start_while_offline_blocked(self) -> None:
        """F3 x F5: 3 DB accounts (2 live, 1 offline) -> live 2 run concurrently, offline rejected 400."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, logged_in=True)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, logged_in=True)
        acc_c = make_default_account("C", hwnd=0x30030, pid=53003, logged_in=False)
        with SimServerHandle([acc_a, acc_b, acc_c]) as srv:
            c_bad, _ = srv.post_json(
                "/api/start",
                {
                    "account": acc_c["account"],
                    "plan": {"assignments": [{"index": 1, "pairs": [{"target": "C群一", "username": "grp_C_1@chatroom", "text": "x", "delay_seconds": 0.0}]}]},
                },
            )
            self.assertEqual(c_bad, 400)
            c_ok, _ = srv.post_json(
                "/api/start",
                {
                    "jobs": [
                        {"account": acc_a["account"], "plan": {"assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "A", "delay_seconds": 0.0}]}]}},
                        {"account": acc_b["account"], "plan": {"assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "B", "delay_seconds": 0.0}]}]}},
                    ]
                },
            )
            self.assertEqual(c_ok, 200)
            st = srv.wait_until_idle(timeout=20.0)
            self.assertEqual(st["progress"]["sent"], 2)

    def test_p10_f4_x_f5_concurrent_stop_restart_single_account(self) -> None:
        """F4 x F5: Concurrent execution -> stop A only -> B finishes -> restart A with 0 violations."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=100) as srv:
            plan_a_slow = {
                "assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "A_slow", "delay_seconds": 5.0}]}]
            }
            plan_b = {
                "assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "B_ok", "delay_seconds": 0.0}]}]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a_slow})[0], 200)
            self.assertEqual(srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})[0], 200)
            self.assertEqual(srv.post_json("/api/stop", {"account": acc_a["account"]})[0], 200)

            srv.wait_until_idle(timeout=10.0, account=acc_a["account"])
            # Restart Account A immediately with fast plan
            plan_a_fast = {
                "assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "A_restarted", "delay_seconds": 0.0}]}]
            }
            c_re, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a_fast})
            self.assertEqual(c_re, 200)
            st = srv.wait_until_idle(timeout=20.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)
            self.assertEqual(srv.get_violations(), [])


if __name__ == "__main__":
    unittest.main()
