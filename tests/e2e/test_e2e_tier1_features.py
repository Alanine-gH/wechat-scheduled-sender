# -*- coding: utf-8 -*-
"""Tier 1 E2E Feature Suite: >=5 opaque-box tests per feature F1-F5 (25 tests total).

Strictly derived from PROJECT.md § Feature Inventory & § Interface Contracts and
TEST_INFRA.md. Zero false passes on unimplemented M1-M3 contracts.
"""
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


class TestTier1F1MultiSelectUI(unittest.TestCase):
    """F1: Contact Multi-Select UI (Box-Select & Select-All)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def _f1_account(self):
        return make_default_account(
            "A",
            groups=[
                {"username": "g1@chatroom", "nick_name": "测试群1", "member_count": 10},
                {"username": "g2@chatroom", "nick_name": "测试群2", "member_count": 8},
                {"username": "g3@chatroom", "nick_name": "测试群3", "member_count": 6},
            ],
            friends=[
                {"username": "wxid_f1", "nick_name": "好友Alpha"},
                {"username": "wxid_f2", "nick_name": "好友Beta"},
                {"username": "wxid_f3", "nick_name": "好友Gamma"},
            ],
        )

    def test_f1_01_panel_renders_groups_and_friends(self) -> None:
        acc = self._f1_account()
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                items = get_msel_items(page)
                keys = {it["key"] for it in items}
                self.assertIn("group::g1@chatroom", keys)
                self.assertIn("group::g2@chatroom", keys)
                self.assertIn("friend::wxid_f1", keys, "Friends must render cleanly in #mselPanel without requiring search")
                self.assertIn("friend::wxid_f2", keys)
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_02_select_all_button_selects_all_visible_findable(self) -> None:
        acc = self._f1_account()
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all, "Expected '全选' button inside #mselPanel (distinct from #selAllGroups)")
                page.click(sel_all)
                items = get_msel_items(page)
                findable_items = [it for it in items if not it["unfindable"]]
                self.assertGreaterEqual(len(findable_items), 6)
                self.assertTrue(all(it["checked"] for it in findable_items))
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], len(findable_items))
                self.assertEqual(len(metrics["chips"]), len(findable_items))
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_03_drag_box_marquee_selects_range_of_contacts(self) -> None:
        acc = self._f1_account()
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                items = get_msel_items(page)
                self.assertGreaterEqual(len(items), 4)
                first = items[0]["rect"]
                third = items[2]["rect"]
                # Drag across items 0..2 inside #mselList
                x1 = first["left"] + 18
                y1 = first["top"] + 4
                x2 = third["left"] + min(140, third["width"] - 10)
                y2 = third["bottom"] - 4
                page.drag_box(x1, y1, x2, y2, steps=12)

                after = get_msel_items(page)
                self.assertTrue(after[0]["checked"], "First item inside drag box must be checked")
                self.assertTrue(after[1]["checked"], "Middle item inside drag box must be checked")
                self.assertTrue(after[2]["checked"], "Last item inside drag box must be checked")
                self.assertFalse(after[3]["checked"], "Item outside drag box must remain unchecked")
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], 3)
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_04_search_filter_plus_select_all_adds_matching_only(self) -> None:
        acc = self._f1_account()
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all, "Expected '全选' button inside #mselPanel")
                page.set_input_value("#mselSearch", "好友")
                items = get_msel_items(page)
                self.assertEqual(len(items), 3)
                page.click(sel_all)
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], 3)
                chip_names = {c["text"] for c in metrics["chips"]}
                self.assertEqual(chip_names, {"好友Alpha", "好友Beta", "好友Gamma"})
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_05_chip_removal_and_plan_submission(self) -> None:
        acc = self._f1_account()
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all, "Expected '全选' button inside #mselPanel")
                page.click(sel_all)
                # Close dropdown first so #mselPanel overlay does not cover #chips
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                # Remove one chip via .chip .x
                page.click("#chips .chip .x")
                page.wait_for("document.querySelector('#mSelected')?.textContent?.trim() === '5'", timeout=3.0)
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], 5)

                page.click("#genPlan")
                page.wait_for("document.querySelector('#planSum')?.textContent?.includes('覆盖 5 个目标')", timeout=6.0)
                assert_clean_page(page)
            finally:
                page.close()


class TestTier1F2Findability(unittest.TestCase):
    """F2: Contact Findability & Existence Guarantee."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def _f2_accounts(self):
        acc_a = make_default_account(
            "A",
            groups=[
                {"username": "ok_grp@chatroom", "nick_name": "可查群", "member_count": 5},
                {"username": "hidden_grp@chatroom", "nick_name": "隐藏会话群", "member_count": 4},
                {"username": "dup1@chatroom", "nick_name": "同名测试群", "member_count": 6},
                {"username": "dup2@chatroom", "nick_name": "同名测试群", "member_count": 7},
                {"username": "noname@chatroom", "nick_name": "", "member_count": 3},
            ],
            friends=[
                {"username": "wxid_ok_f", "nick_name": "可查好友"},
                {"username": "wxid_raw_f", "nick_name": "wxid_raw_f"},
            ],
            sessions=[
                {"username": "ok_grp@chatroom", "is_hidden": 0},
                {"username": "hidden_grp@chatroom", "is_hidden": 1},
                {"username": "dup1@chatroom", "is_hidden": 0},
                {"username": "dup2@chatroom", "is_hidden": 0},
                {"username": "noname@chatroom", "is_hidden": 0},
                {"username": "wxid_ok_f", "is_hidden": 0},
                {"username": "wxid_raw_f", "is_hidden": 0},
            ],
            uia_sessions=[
                {"username": "ok_grp@chatroom", "name": "可查群"},
                {"username": "dup1@chatroom", "name": "同名测试群"},
                {"username": "dup2@chatroom", "name": "同名测试群"},
                {"username": "wxid_ok_f", "name": "可查好友"},
            ],
        )
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            logged_in=False,
            mtime=time.time() - 3600,
            groups=[{"username": "only_b@chatroom", "nick_name": "B专属群", "member_count": 5}],
            friends=[],
            sessions=[{"username": "only_b@chatroom", "is_hidden": 0}],
        )
        return [acc_a, acc_b]

    def test_f2_01_get_contacts_includes_findability_metadata(self) -> None:
        accs = self._f2_accounts()
        with SimServerHandle(accs) as srv:
            code, data = srv.get_json(f"/api/contacts?account={accs[0]['account']}")
            self.assertEqual(code, 200)
            by_u = {x["username"]: x for x in data["groups"] + data["friends"]}

            for u in ("ok_grp@chatroom", "hidden_grp@chatroom", "noname@chatroom", "wxid_ok_f", "wxid_raw_f"):
                entry = by_u[u]
                for field in ("findable", "findable_reason", "in_session", "has_display_name", "duplicate_name"):
                    self.assertIn(field, entry, f"Missing {field} on contact {u}")

            self.assertTrue(by_u["ok_grp@chatroom"]["findable"])
            self.assertTrue(by_u["ok_grp@chatroom"]["in_session"])
            self.assertTrue(by_u["ok_grp@chatroom"]["has_display_name"])

            self.assertTrue(by_u["hidden_grp@chatroom"]["findable"])
            self.assertFalse(by_u["hidden_grp@chatroom"]["in_session"])
            self.assertFalse(by_u["noname@chatroom"]["findable"])
            self.assertFalse(by_u["noname@chatroom"]["has_display_name"])
            self.assertFalse(by_u["wxid_raw_f"]["findable"])
            self.assertTrue(by_u["dup1@chatroom"]["duplicate_name"])
            self.assertTrue(by_u["dup2@chatroom"]["duplicate_name"])

    def test_f2_02_validate_endpoint_classifies_all_error_codes(self) -> None:
        accs = self._f2_accounts()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            code, res = srv.post_json(
                "/api/contacts/validate",
                {
                    "account": acc_a,
                    "check_live": False,
                    "targets": [
                        {"name": "可查群", "username": "ok_grp@chatroom", "kind": "group"},
                        {"name": "noname@chatroom", "username": "noname@chatroom", "kind": "group"},
                        {"name": "不存在的群", "username": "ghost@chatroom", "kind": "group"},
                        {"name": "隐藏会话群", "username": "hidden_grp@chatroom", "kind": "group"},
                        {"name": "同名测试群", "username": "", "kind": "group"},
                        {"name": "B专属群", "username": "only_b@chatroom", "kind": "group"},
                    ],
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(res["ok"])
            self.assertEqual(len(res["valid"]), 2)
            self.assertEqual({v["username"] for v in res["valid"]}, {"ok_grp@chatroom", "hidden_grp@chatroom"})
            codes = {inv.get("code") for inv in res["invalid"]}
            self.assertIn("MISSING_DISPLAY_NAME", codes)
            self.assertIn("NOT_IN_CONTACT_DB", codes)
            self.assertNotIn("NOT_IN_SESSION_LIST", codes)
            self.assertIn("DUPLICATE_NAME_NO_USERNAME", codes)
            self.assertTrue("WRONG_ACCOUNT" in codes or "NOT_IN_CONTACT_DB" in codes)

    def test_f2_03_plan_and_start_block_unfindable_and_support_filter_invalid(self) -> None:
        accs = self._f2_accounts()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            # Default /api/plan rejects invalid targets with 400
            code, bad_plan = srv.post_json(
                "/api/plan",
                {"account": acc_a, "targets": ["可查群", "noname@chatroom"]},
            )
            self.assertEqual(code, 400)
            self.assertFalse(bad_plan.get("ok"))
            self.assertTrue(bad_plan.get("invalid"))

            # filter_invalid=True keeps valid target and reports filtered_out
            code, good_plan = srv.post_json(
                "/api/plan",
                {
                    "account": acc_a,
                    "targets": ["可查群", "noname@chatroom"],
                    "filter_invalid": True,
                    "interval_min": 1,
                    "interval_max": 1,
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(good_plan.get("ok"))
            self.assertTrue(good_plan.get("filtered_out"))
            self.assertEqual(good_plan["plan"]["targets"], ["可查群"])
            self.assertIsInstance(good_plan["plan"]["estimated_seconds"], int)

            # /api/start rejects forged plan containing unfindable target
            forged_plan = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "noname@chatroom",
                                "username": "noname@chatroom",
                                "text": "不应发送",
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            code, bad_start = srv.post_json("/api/start", {"account": acc_a, "plan": forged_plan})
            self.assertEqual(code, 400)
            self.assertFalse(bad_start.get("ok"))

    def test_f2_04_open_chat_disambiguates_duplicate_names_by_wxid(self) -> None:
        accs = self._f2_accounts()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            plan = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "同名测试群",
                                "username": "dup2@chatroom",
                                "text": "只发给dup2_UNIQUE",
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            code, res = srv.post_json("/api/start", {"account": acc_a, "plan": plan})
            self.assertEqual(code, 200)
            st = srv.wait_until_idle(timeout=15.0, account=acc_a)
            self.assertEqual((st.get("accounts", {}).get(acc_a) or st)["progress"]["sent"], 1)

            msgs_dup2 = srv.read_account_messages(acc_a, "dup2@chatroom")
            msgs_dup1 = srv.read_account_messages(acc_a, "dup1@chatroom")
            self.assertTrue(any("只发给dup2_UNIQUE" in (m.get("content") or "") for m in msgs_dup2))
            self.assertEqual(msgs_dup1, [], "Duplicate-named sibling dup1@chatroom must NOT receive the message!")

    def test_f2_05_ui_blocks_or_marks_unfindable_contacts(self) -> None:
        accs = self._f2_accounts()
        with SimServerHandle([accs[0]]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                items = get_msel_items(page)
                hidden_items = [it for it in items if "hidden_grp@chatroom" in it["key"] or "noname@chatroom" in it["key"]]
                # Either UI marks/disables unfindable items OR "全选" excludes them from selection
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all, "Expected '全选' button inside #mselPanel")
                page.click(sel_all)
                after = get_msel_items(page)
                checked_keys = {it["key"] for it in after if it["checked"]}
                self.assertIn("group::ok_grp@chatroom", checked_keys)
                self.assertIn("group::hidden_grp@chatroom", checked_keys)
                self.assertNotIn("group::noname@chatroom", checked_keys)
                self.assertNotIn("friend::wxid_raw_f", checked_keys)
                assert_clean_page(page)
            finally:
                page.close()


class TestTier1F3DualDiscoveryBinding(unittest.TestCase):
    """F3: Dual-WeChat Window Discovery & PID<->Account Binding."""

    def test_f3_01_api_wechat_discovers_two_live_instances(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertTrue(wx.get("ok"))
            self.assertTrue(wx.get("found"))
            self.assertEqual(wx.get("count"), 2)
            insts = wx.get("instances") or []
            self.assertEqual(len(insts), 2)
            by_hwnd = {i["hwnd"]: i for i in insts}
            self.assertTrue(by_hwnd[0x10010]["bound"])
            self.assertEqual(by_hwnd[0x10010]["account"], acc_a["account"])
            self.assertEqual(by_hwnd[0x10010]["pid"], 51001)
            self.assertTrue(by_hwnd[0x20020]["bound"])
            self.assertEqual(by_hwnd[0x20020]["account"], acc_b["account"])
            self.assertEqual(by_hwnd[0x20020]["pid"], 52002)

    def test_f3_02_api_accounts_marks_both_logged_in_accounts_active(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, logged_in=True)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, logged_in=True)
        acc_c = make_default_account("C", hwnd=0x30030, pid=53003, logged_in=False)
        with SimServerHandle([acc_a, acc_b, acc_c]) as srv:
            code, data = srv.get_json("/api/accounts")
            self.assertEqual(code, 200)
            by_acc = {a["account"]: a for a in data["accounts"]}
            self.assertTrue(by_acc[acc_a["account"]]["is_current"])
            self.assertEqual(by_acc[acc_a["account"]]["hwnd"], 0x10010)
            self.assertEqual(by_acc[acc_a["account"]]["pid"], 51001)

            self.assertTrue(by_acc[acc_b["account"]]["is_current"])
            self.assertEqual(by_acc[acc_b["account"]]["hwnd"], 0x20020)
            self.assertEqual(by_acc[acc_b["account"]]["pid"], 52002)

            self.assertFalse(by_acc[acc_c["account"]]["is_current"])

    def test_f3_03_inverted_db_mtime_binds_via_pid_not_mtime(self) -> None:
        now = time.time()
        # Give A a much OLDER mtime than B, and verify PID binding still maps both accurately
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, mtime=now - 7200)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, mtime=now)
        with SimServerHandle([acc_a, acc_b]) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            by_pid = {i["pid"]: i for i in (wx.get("instances") or [])}
            self.assertEqual(by_pid[51001]["account"], acc_a["account"])
            self.assertEqual(by_pid[52002]["account"], acc_b["account"])

    def test_f3_04_single_instance_among_two_db_accounts(self) -> None:
        now = time.time()
        # Only A is logged in, even though B has newer DB files on disk
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, mtime=now - 3600, logged_in=True)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, mtime=now, logged_in=False)
        with SimServerHandle([acc_a, acc_b]) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertEqual(wx.get("count"), 1)
            self.assertEqual(wx["instances"][0]["account"], acc_a["account"])

            code, data = srv.get_json("/api/accounts")
            by_acc = {a["account"]: a for a in data["accounts"]}
            self.assertTrue(by_acc[acc_a["account"]]["is_current"])
            self.assertFalse(by_acc[acc_b["account"]]["is_current"])

    def test_f3_05_zero_wechat_windows_reports_not_found(self) -> None:
        acc_a = make_default_account("A", logged_in=False)
        acc_b = make_default_account("B", logged_in=False)
        with SimServerHandle([acc_a, acc_b]) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertTrue(wx.get("ok"))
            self.assertFalse(wx.get("found"))
            self.assertEqual(wx.get("count"), 0)
            self.assertIsNone(wx.get("hwnd"))
            self.assertEqual(wx.get("instances"), [])


class TestTier1F4SendEngineMutex(unittest.TestCase):
    """F4: Per-Instance SendEngine & OS Interaction Mutex."""

    def test_f4_01_send_to_explicit_account_scopes_db_verify(self) -> None:
        now = time.time()
        # B has newer mtime than A, so unscoped WeChatDB() would open B and fail verify_in_db!
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, mtime=now - 3600)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, mtime=now)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "A群一",
                                "username": "grp_A_1@chatroom",
                                "text": "账号A回读校验_9911",
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            code, res = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})
            self.assertEqual(code, 200)
            st = srv.wait_until_idle(timeout=15.0, account=acc_a["account"])
            acct_st = (st.get("accounts") or {}).get(acc_a["account"])
            self.assertIsNotNone(acct_st, "Expected per-account status map in /api/status")
            self.assertEqual(acct_st["progress"]["sent"], 1)
            log_text = "\n".join(l["msg"] for l in acct_st["logs"])
            self.assertIn("已校验", log_text, "verify_in_db must read Account A's DB, not Account B's")

            msgs_a = srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")
            self.assertTrue(any("账号A回读校验_9911" in (m.get("content") or "") for m in msgs_a))

    def test_f4_02_concurrent_dual_send_zero_concurrency_violations(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        # 120ms per UIA op ensures long overlapping worker lifetimes
        with SimServerHandle([acc_a, acc_b], send_delay_ms=120) as srv:
            plan_a = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "A群一", "username": "grp_A_1@chatroom", "text": "并发A1", "delay_seconds": 0.0},
                            {"target": "A群二", "username": "grp_A_2@chatroom", "text": "并发A2", "delay_seconds": 0.0},
                        ],
                    }
                ]
            }
            plan_b = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "B群一", "username": "grp_B_1@chatroom", "text": "并发B1", "delay_seconds": 0.0},
                            {"target": "B群二", "username": "grp_B_2@chatroom", "text": "并发B2", "delay_seconds": 0.0},
                        ],
                    }
                ]
            }
            c1, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})
            c2, _ = srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})
            self.assertEqual(c1, 200)
            self.assertEqual(c2, 200)

            # 预算：4 条消息（2 账号 × 2）各自 ~8s 原子链 + 双构造 ~3s；
            # 原子段全局互斥但 sleep 锁外，实测 ~22s，取 45s 安全余量。
            st = srv.wait_until_idle(timeout=45.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 2)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 2)
            self.assertEqual(srv.get_violations(), [], "OS critical-section overlap detected across dual SendEngines!")

    def test_f4_03_concurrent_dual_media_send_clipboard_mutex(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=100) as srv:
            img_a = srv.create_test_png("promo_a.png", (200, 30, 30))
            img_b = srv.create_test_png("promo_b.png", (30, 30, 200))
            plan_a = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "A群一",
                                "username": "grp_A_1@chatroom",
                                "text": "图片A文案",
                                "media_path": img_a,
                                "media_first": True,
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            plan_b = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "B群一",
                                "username": "grp_B_1@chatroom",
                                "text": "图片B文案",
                                "media_path": img_b,
                                "media_first": True,
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            c1, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})
            c2, _ = srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})
            self.assertEqual(c1, 200)
            self.assertEqual(c2, 200)

            # 双素材链比文字链更重（粘贴 + 8s 渲染轮询 + 回读），预算 45s
            st = srv.wait_until_idle(timeout=45.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)
            self.assertEqual(srv.get_violations(), [])

            msgs_a = srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")
            msgs_b = srv.read_account_messages(acc_b["account"], "grp_B_1@chatroom")
            self.assertTrue(any(m.get("type") == "图片" for m in msgs_a))
            self.assertTrue(any(m.get("type") == "图片" for m in msgs_b))

    def test_f4_04_unfindable_target_in_send_engine_returns_clean_error(self) -> None:
        # Contact is in contact.db & session.db (passes preflight), but absent from live UIA session_list
        acc_a = make_default_account(
            "A",
            uia_sessions=[{"username": "grp_A_1@chatroom", "name": "A群一"}],
        )
        with SimServerHandle([acc_a]) as srv:
            plan = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "A群二",
                                "username": "grp_A_2@chatroom",
                                "text": "不应发出",
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            code, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})
            self.assertEqual(code, 200)
            st = srv.wait_until_idle(timeout=20.0, account=acc_a["account"])
            acct_st = st["accounts"][acc_a["account"]]
            self.assertEqual(acct_st["progress"]["failed"], 1)
            self.assertEqual(acct_st["progress"]["sent"], 0)
            self.assertEqual(srv.read_account_messages(acc_a["account"], "grp_A_2@chatroom"), [])

    def test_f4_05_interaction_lock_does_not_serialize_sleep_intervals(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            # Account A waits 6s before sending its 1st message; Account B sends immediately.
            # If INTERACTION_LOCK were held across sleep, B would take >=6s!
            plan_a = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "A群一", "username": "grp_A_1@chatroom", "text": "慢A", "delay_seconds": 6.0}
                        ],
                    }
                ]
            }
            plan_b = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "B群一", "username": "grp_B_1@chatroom", "text": "快B", "delay_seconds": 0.0}
                        ],
                    }
                ]
            }
            t0 = time.monotonic()
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})[0], 200)
            self.assertEqual(srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})[0], 200)
            # 预算 = A 的 6s delay + B 自身完整链（构造~3s + open_chat~3s +
            # send~2.5s + verify ~4s ≈ 13s，模拟环境实测校准）。
            # 若全局锁横跨了 A 的 sleep 间隔，B 会再多等 ≥6s 破 20s 预算。
            st_b = srv.wait_until_idle(timeout=20.0, account=acc_b["account"])
            elapsed_b = time.monotonic() - t0
            self.assertLess(elapsed_b, 20.0, "Account B was blocked by Account A's sleep interval!")
            self.assertEqual(st_b["accounts"][acc_b["account"]]["progress"]["sent"], 1)
            srv.post_json("/api/stop", {"account": acc_a["account"]})
            srv.wait_until_idle(timeout=10.0)


class TestTier1F5DualOrchestration(unittest.TestCase):
    """F5: Dual-WeChat Runtime Orchestration, AutoRun & UI."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def test_f5_01_concurrent_api_start_two_accounts_no_409(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan_a = {
                "assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "A_ok", "delay_seconds": 0.0}]}]
            }
            plan_b = {
                "assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "B_ok", "delay_seconds": 0.0}]}]
            }
            c1, r1 = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})
            c2, r2 = srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})
            self.assertEqual(c1, 200, f"Account A start failed: {r1}")
            self.assertEqual(c2, 200, f"Account B start returned {c2} (must not 409!): {r2}")

            # 双账号各一条完整链 ~13s（构造+发送+回读），预算 40s
            st = srv.wait_until_idle(timeout=40.0)
            self.assertIn("accounts", st)
            self.assertIn(acc_a["account"], st["accounts"])
            self.assertIn(acc_b["account"], st["accounts"])
            self.assertEqual(st["progress"]["sent"], 2)

    def test_f5_02_duplicate_start_same_account_returns_409(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=150) as srv:
            plan_a = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "A群一", "username": "grp_A_1@chatroom", "text": "A1", "delay_seconds": 3.0},
                        ],
                    }
                ]
            }
            c1, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})
            self.assertEqual(c1, 200)
            c_dup, r_dup = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})
            self.assertEqual(c_dup, 409, f"Expected 409 for same running account, got {c_dup}: {r_dup}")
            srv.post_json("/api/stop", {"account": acc_a["account"]})
            srv.wait_until_idle(timeout=10.0)

    def test_f5_03_selective_stop_single_account(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan_a = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "A群一", "username": "grp_A_1@chatroom", "text": "A_1", "delay_seconds": 4.0},
                            {"target": "A群二", "username": "grp_A_2@chatroom", "text": "A_2", "delay_seconds": 4.0},
                        ],
                    }
                ]
            }
            plan_b = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "B群一", "username": "grp_B_1@chatroom", "text": "B_1", "delay_seconds": 0.0},
                        ],
                    }
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})[0], 200)
            self.assertEqual(srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})[0], 200)

            # Stop ONLY Account A
            c_stop, _ = srv.post_json("/api/stop", {"account": acc_a["account"]})
            self.assertEqual(c_stop, 200)

            st = srv.wait_until_idle(timeout=15.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 0)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)

    def test_f5_04_dual_autorun_targets_and_run_now(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            c_t, r_t = srv.post_json(
                "/api/auto/targets",
                {
                    "dual_mode": True,
                    "accounts": [
                        {
                            "account": acc_a["account"],
                            "targets": [{"name": "A群一", "username": "grp_A_1@chatroom"}],
                        },
                        {
                            "account": acc_b["account"],
                            "targets": [{"name": "B群一", "username": "grp_B_1@chatroom"}],
                        },
                    ],
                },
            )
            self.assertEqual(c_t, 200, f"Dual /api/auto/targets failed: {r_t}")

            c_run, r_run = srv.post_json("/api/auto/run-now", {})
            self.assertEqual(c_run, 200, f"Dual /api/auto/run-now failed: {r_run}")
            # 双账号 run-now = 建计划 + 各自完整发送链，预算 40s
            st = srv.wait_until_idle(timeout=40.0)
            self.assertIn("accounts", st)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)

    def test_f5_05_dual_wechat_ui_rendering_and_control(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            page = open_console(self.browser, srv)
            try:
                # 1) #wxWarn hidden when 2 windows live
                wx_warn_disp = page.eval("getComputedStyle(document.querySelector('#wxWarn')).display", await_promise=False)
                self.assertEqual(wx_warn_disp, "none")

                # 2) Both accounts recognized as active in #accountSel & no false accWarn on either
                opts = page.eval(
                    "[...document.querySelectorAll('#accountSel option')].map(o => ({v: o.value, t: o.textContent}))",
                    await_promise=False,
                )
                active_opts = [o for o in opts if "当前登录" in o["t"] or "已登录" in o["t"]]
                self.assertEqual(len(active_opts), 2, f"Expected both live accounts marked active in #accountSel: {opts}")

                # Switch to second account and verify #accWarn remains hidden
                page.select_option("#accountSel", acc_b["account"])
                page.wait_for(
                    "document.querySelector('#mselList')?.textContent?.includes('B群一')",
                    timeout=10.0,
                )
                acc_warn_disp = page.eval("getComputedStyle(document.querySelector('#accWarn')).display", await_promise=False)
                self.assertEqual(acc_warn_disp, "none", "Switching to second logged-in account must not show mismatch warning")

                # 3) Dual-WeChat UI shows both bound instances / dual orchestration capability
                body_text = page.eval("document.body.innerText", await_promise=False)
                self.assertIn("测试号A", body_text)
                self.assertIn("测试号B", body_text)
                assert_clean_page(page)
            finally:
                page.close()


if __name__ == "__main__":
    unittest.main()
