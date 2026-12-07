# -*- coding: utf-8 -*-
"""Tier 2 E2E Boundary, Corner & Negative Suite: >=5 tests per feature F1-F5 (25 tests total)."""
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


class TestTier2F1Boundaries(unittest.TestCase):
    """F1 Boundaries: empty contacts, out-of-bounds drag, reverse drag, XSS/emoji escaping, account switch."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def test_f1_b01_empty_contacts_panel_and_select_all_noop(self) -> None:
        acc = make_default_account("A", groups=[], friends=[], sessions=[], uia_sessions=[])
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                self.assertEqual(get_msel_items(page), [])
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all, "Expected '全选' button inside #mselPanel")
                page.click(sel_all)
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], 0)
                self.assertEqual(metrics["chips"], [])
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_b02_drag_box_outside_items_or_zero_drag_selects_nothing(self) -> None:
        acc = make_default_account("A")
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                rect = page.get_rect("#mselPanel")
                # Drag in the top toolbar/padding area away from .msel-item rows
                page.drag_box(rect["left"] + 4, rect["top"] + 4, rect["left"] + 8, rect["top"] + 6, steps=4)
                items = get_msel_items(page)
                self.assertFalse(any(it["checked"] for it in items))
                self.assertEqual(get_selected_metrics(page)["mSelected"], 0)
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_b03_reverse_drag_bottom_right_to_top_left(self) -> None:
        acc = make_default_account("A")
        with SimServerHandle([acc]) as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                items = get_msel_items(page)
                self.assertGreaterEqual(len(items), 4)
                first = items[0]["rect"]
                third = items[2]["rect"]
                # Reverse drag: bottom-right of item 2 to top-left of item 0
                page.drag_box(
                    third["left"] + min(140, third["width"] - 10),
                    third["bottom"] - 4,
                    first["left"] + 18,
                    first["top"] + 4,
                    steps=12,
                )
                after = get_msel_items(page)
                self.assertTrue(after[0]["checked"])
                self.assertTrue(after[1]["checked"])
                self.assertTrue(after[2]["checked"])
                self.assertFalse(after[3]["checked"])
                self.assertEqual(get_selected_metrics(page)["mSelected"], 3)
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_b04_special_chars_and_emoji_in_contact_names(self) -> None:
        xss_name = '<img src=x onerror="window.__xss=1">&"测试'
        emoji_name = "【财税】&1️⃣VIP群"
        acc = make_default_account(
            "A",
            groups=[
                {"username": "xss@chatroom", "nick_name": xss_name, "member_count": 5},
                {"username": "emoji@chatroom", "nick_name": emoji_name, "member_count": 6},
            ],
            friends=[],
            sessions=[
                {"username": "xss@chatroom", "is_hidden": 0},
                {"username": "emoji@chatroom", "is_hidden": 0},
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
                self.assertEqual(metrics["mSelected"], 2)
                self.assertIsNone(page.eval("window.__xss || null", await_promise=False))
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                page.click("#genPlan")
                page.wait_for("document.querySelector('#planSum')?.textContent?.includes('覆盖 2 个目标')", timeout=6.0)
                assert_clean_page(page)
            finally:
                page.close()

    def test_f1_b05_account_switch_resets_stale_selection(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            page = open_console(self.browser, srv)
            try:
                page.select_option("#accountSel", acc_a["account"])
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('A群一')", timeout=5.0)
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                self.assertGreater(get_selected_metrics(page)["mSelected"], 0)

                page.select_option("#accountSel", acc_b["account"])
                page.wait_for("document.querySelector('#mSelected')?.textContent?.trim() === '0'", timeout=5.0)
                metrics = get_selected_metrics(page)
                self.assertEqual(metrics["mSelected"], 0)
                self.assertEqual(metrics["chips"], [])
                assert_clean_page(page)
            finally:
                page.close()


class TestTier2F2Boundaries(unittest.TestCase):
    """F2 Boundaries: blank/raw names, hidden vs live UIA rescue, wrong account, filter_invalid edge cases."""

    def _fixtures(self):
        acc_a = make_default_account(
            "A",
            gate_active=True,
            groups=[
                {"username": "valid_g@chatroom", "nick_name": "有效群", "member_count": 4},
                {"username": "hidden_no_uia@chatroom", "nick_name": "彻底隐藏群", "member_count": 4},
                {"username": "hidden_in_uia@chatroom", "nick_name": "会话复活群", "member_count": 4},
                {"username": "raw_g@chatroom", "nick_name": "raw_g@chatroom", "member_count": 4},
            ],
            friends=[
                {"username": "wxid_blank", "nick_name": "", "remark": ""},
                {"username": "gh_official_1", "nick_name": "gh_official_1", "remark": ""},
            ],
            sessions=[
                {"username": "valid_g@chatroom", "is_hidden": 0},
                {"username": "hidden_no_uia@chatroom", "is_hidden": 1},
                {"username": "hidden_in_uia@chatroom", "is_hidden": 1},
                {"username": "raw_g@chatroom", "is_hidden": 0},
            ],
            uia_sessions=[
                {"username": "valid_g@chatroom", "name": "有效群"},
                {"username": "hidden_in_uia@chatroom", "name": "会话复活群"},
            ],
        )
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            logged_in=False,
            mtime=time.time() - 3600,
            groups=[{"username": "b_only@chatroom", "nick_name": "仅B账号群", "member_count": 5}],
            friends=[],
            sessions=[{"username": "b_only@chatroom", "is_hidden": 0}],
        )
        return [acc_a, acc_b]

    def test_f2_b01_blank_and_raw_wxid_display_names_unfindable(self) -> None:
        accs = self._fixtures()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            code, res = srv.post_json(
                "/api/contacts/validate",
                {
                    "account": acc_a,
                    "targets": [
                        {"name": "raw_g@chatroom", "username": "raw_g@chatroom", "kind": "group"},
                        {"name": "wxid_blank", "username": "wxid_blank", "kind": "friend"},
                    ],
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(res["ok"])
            self.assertEqual(len(res["valid"]), 0)
            codes = {x["code"] for x in res["invalid"]}
            self.assertIn("MISSING_DISPLAY_NAME", codes)

    def test_f2_b02_hidden_session_not_in_uia_vs_live_uia_rescue(self) -> None:
        accs = self._fixtures()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            # With native search, hidden sessions with valid display names are valid regardless of check_live
            c1, r1 = srv.post_json(
                "/api/contacts/validate",
                {
                    "account": acc_a,
                    "check_live": False,
                    "targets": [
                        {"name": "彻底隐藏群", "username": "hidden_no_uia@chatroom"},
                        {"name": "会话复活群", "username": "hidden_in_uia@chatroom"},
                    ],
                },
            )
            self.assertEqual(c1, 200)
            self.assertTrue(r1["ok"])
            self.assertEqual(len(r1["invalid"]), 0)
            self.assertEqual([v["username"] for v in r1["valid"]], ["hidden_no_uia@chatroom", "hidden_in_uia@chatroom"])

            c2, r2 = srv.post_json(
                "/api/contacts/validate",
                {
                    "account": acc_a,
                    "check_live": True,
                    "targets": [
                        {"name": "彻底隐藏群", "username": "hidden_no_uia@chatroom"},
                        {"name": "会话复活群", "username": "hidden_in_uia@chatroom"},
                    ],
                },
            )
            self.assertEqual(c2, 200)
            self.assertTrue(r2["ok"])
            self.assertEqual([v["username"] for v in r2["valid"]], ["hidden_no_uia@chatroom", "hidden_in_uia@chatroom"])
            self.assertEqual(len(r2["invalid"]), 0)

    def test_f2_b03_wrong_account_target_blocked(self) -> None:
        accs = self._fixtures()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            code, res = srv.post_json(
                "/api/contacts/validate",
                {
                    "account": acc_a,
                    "targets": [{"name": "仅B账号群", "username": "b_only@chatroom", "kind": "group"}],
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(res["ok"])
            self.assertIn(res["invalid"][0]["code"], ("WRONG_ACCOUNT", "NOT_IN_CONTACT_DB"))

            bad_plan = {
                "assignments": [
                    {"index": 1, "pairs": [{"target": "仅B账号群", "username": "b_only@chatroom", "text": "x", "delay_seconds": 0.0}]}
                ]
            }
            c_start, _ = srv.post_json("/api/start", {"account": acc_a, "plan": bad_plan})
            self.assertEqual(c_start, 400)

    def test_f2_b04_mixed_valid_invalid_filter_invalid_false_vs_true(self) -> None:
        accs = self._fixtures()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            c_fail, r_fail = srv.post_json(
                "/api/plan",
                {"account": acc_a, "targets": ["有效群", "raw_g@chatroom"], "filter_invalid": False},
            )
            self.assertEqual(c_fail, 400)
            self.assertFalse(r_fail.get("ok"))

            c_ok, r_ok = srv.post_json(
                "/api/plan",
                {"account": acc_a, "targets": ["有效群", "raw_g@chatroom"], "filter_invalid": True},
            )
            self.assertEqual(c_ok, 200)
            self.assertTrue(r_ok.get("ok"))
            self.assertEqual(r_ok["plan"]["targets"], ["有效群"])
            self.assertEqual(len(r_ok.get("filtered_out") or []), 1)

    def test_f2_b05_all_invalid_targets_with_filter_invalid_true_still_rejected(self) -> None:
        accs = self._fixtures()
        with SimServerHandle(accs) as srv:
            acc_a = accs[0]["account"]
            code, res = srv.post_json(
                "/api/plan",
                {"account": acc_a, "targets": ["raw_g@chatroom", "不存在的目标"], "filter_invalid": True},
            )
            self.assertEqual(code, 400)
            self.assertFalse(res.get("ok"))


class TestTier2F3Boundaries(unittest.TestCase):
    """F3 Boundaries: iconic restore, tool/tiny windows ignored, unbound PID, 3 DBs/2 live, empty wxdir."""

    def test_f3_b01_minimized_iconic_wechat_windows_restored(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, iconic=True)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, iconic=True)
        with SimServerHandle([acc_a, acc_b]) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertEqual(wx.get("count"), 2)
            self.assertTrue(all(i["bound"] for i in wx["instances"]))

    def test_f3_b02_tool_and_tiny_windows_ignored(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        extra = [
            {"hwnd": 0x90001, "pid": 51001, "cls": "Qt51514QWindowToolSaveBits", "title": "微信", "rect": [0, 0, 500, 500]},
            {"hwnd": 0x90002, "pid": 51001, "cls": "Qt51514QWindowIcon", "title": "微信", "rect": [0, 0, 120, 120]},
            {"hwnd": 0x90003, "pid": 51001, "cls": "Chrome_WidgetWin_1", "title": "其他窗口", "rect": [0, 0, 1200, 800]},
        ]
        with SimServerHandle([acc_a], extra_windows=extra) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertEqual(wx.get("count"), 1)
            self.assertEqual([i["hwnd"] for i in wx["instances"]], [0x10010])

    def test_f3_b03_non_matching_pid_leaves_instance_unbound(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        # Window B exists in OS, but its master key does NOT match any local DB directory
        acc_rogue = make_default_account("B", hwnd=0x20020, pid=52002)
        acc_rogue["create_db"] = False
        acc_rogue["master_key_hex"] = "ff" * 32
        with SimServerHandle([acc_a, acc_rogue]) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertEqual(wx.get("count"), 2)
            by_hwnd = {i["hwnd"]: i for i in wx["instances"]}
            self.assertTrue(by_hwnd[0x10010]["bound"])
            self.assertFalse(by_hwnd[0x20020]["bound"])

    def test_f3_b04_three_accounts_with_only_two_logged_in(self) -> None:
        accs = [
            make_default_account("A", hwnd=0x10010, pid=51001, logged_in=True),
            make_default_account("B", hwnd=0x20020, pid=52002, logged_in=True),
            make_default_account("C", hwnd=0x30030, pid=53003, logged_in=False),
        ]
        with SimServerHandle(accs) as srv:
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(wx.get("count"), 2)
            code, ac = srv.get_json("/api/accounts")
            self.assertEqual(len(ac["accounts"]), 3)
            active = {a["account"] for a in ac["accounts"] if a.get("is_current")}
            self.assertEqual(active, {accs[0]["account"], accs[1]["account"]})

    def test_f3_b05_missing_wechat_db_dir_graceful_response(self) -> None:
        with SimServerHandle([], create_wxdir=False, write_xwechat_config=False) as srv:
            code, ac = srv.get_json("/api/accounts")
            self.assertEqual(code, 200)
            self.assertEqual(ac.get("accounts"), [])
            code, wx = srv.get_json("/api/wechat")
            self.assertEqual(code, 200)
            self.assertFalse(wx.get("found"))


class TestTier2F4Boundaries(unittest.TestCase):
    """F4 Boundaries: >9 row PageDown scroll, missing media isolation, cold gate reset, multiline text, clipboard cleared."""

    def test_f4_b01_paged_session_list_beyond_9_rows(self) -> None:
        groups = [{"username": f"pg_{i}@chatroom", "nick_name": f"翻页群_{i:02d}", "member_count": 4} for i in range(15)]
        acc_a = make_default_account(
            "A",
            groups=groups,
            friends=[],
            sessions=[{"username": g["username"], "is_hidden": 0} for g in groups],
            page_size=9,
        )
        with SimServerHandle([acc_a]) as srv:
            plan = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "翻页群_13", "username": "pg_13@chatroom", "text": "翻页成功_13", "delay_seconds": 0.0}
                        ],
                    }
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})[0], 200)
            st = srv.wait_until_idle(timeout=20.0, account=acc_a["account"])
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            msgs = srv.read_account_messages(acc_a["account"], "pg_13@chatroom")
            self.assertTrue(any("翻页成功_13" in (m.get("content") or "") for m in msgs))

    def test_f4_b02_missing_media_file_fails_cleanly_without_poisoning_other_account(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan_a = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "A群一",
                                "username": "grp_A_1@chatroom",
                                "text": "带坏图",
                                "media_path": "Z:\\nonexistent_path\\ghost.png",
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
                            {"target": "B群一", "username": "grp_B_1@chatroom", "text": "B正常文本", "delay_seconds": 0.0}
                        ],
                    }
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})[0], 200)
            self.assertEqual(srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})[0], 200)
            st = srv.wait_until_idle(timeout=20.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["failed"], 1)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)
            self.assertEqual(srv.get_violations(), [])

    def test_f4_b03_uia_gate_cold_reset_self_heals(self) -> None:
        acc_a = make_default_account("A", gate_active=False)
        with SimServerHandle([acc_a]) as srv:
            plan = {
                "assignments": [
                    {"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "冷启动激活", "delay_seconds": 0.0}]}
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})[0], 200)
            st = srv.wait_until_idle(timeout=15.0, account=acc_a["account"])
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            sim_st = srv.read_sim_state()
            self.assertTrue(sim_st["instances"][str(acc_a["hwnd"])]["gate_active"])

    def test_f4_b04_special_characters_and_multiline_text_delivery(self) -> None:
        acc_a = make_default_account("A")
        payload = '第一行 "引号" & <tag>\n第二行 {括号} 100%'
        with SimServerHandle([acc_a]) as srv:
            plan = {
                "assignments": [
                    {"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": payload, "delay_seconds": 0.0}]}
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})[0], 200)
            st = srv.wait_until_idle(timeout=15.0, account=acc_a["account"])
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            msgs = srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")
            self.assertTrue(any('第一行 "引号"' in (m.get("content") or "") for m in msgs))

    def test_f4_b05_clipboard_cleared_after_media_send(self) -> None:
        acc_a = make_default_account("A")
        with SimServerHandle([acc_a]) as srv:
            png = srv.create_test_png("clip.png")
            plan = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {
                                "target": "A群一",
                                "username": "grp_A_1@chatroom",
                                "text": "发图后清剪贴板",
                                "media_path": png,
                                "delay_seconds": 0.0,
                            }
                        ],
                    }
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})[0], 200)
            st = srv.wait_until_idle(timeout=20.0, account=acc_a["account"])
            self.assertEqual((st.get("accounts", {}).get(acc_a["account"]) or st)["progress"]["sent"], 1)
            msgs = srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")
            self.assertTrue(any("发图后清剪贴板" in (m.get("content") or "") for m in msgs))
            sim_st = srv.read_sim_state()
            self.assertTrue(sim_st.get("clipboard_empty"), "Clipboard must be cleared after media send")
            self.assertGreaterEqual(sim_st.get("clipboard_cleared_count", 0), 1)


class TestTier2F5Boundaries(unittest.TestCase):
    """F5 Boundaries: logged-out account start 400, empty jobs 400, idle/unknown stop, global stop, empty autorun."""

    def test_f5_b01_start_for_logged_out_account_returns_400(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, logged_in=True)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, logged_in=False)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan_b = {
                "assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "x", "delay_seconds": 0.0}]}]
            }
            code, res = srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})
            self.assertEqual(code, 400)
            self.assertFalse(res.get("ok"))

    def test_f5_b02_empty_jobs_or_empty_plan_returns_400(self) -> None:
        acc_a = make_default_account("A")
        with SimServerHandle([acc_a]) as srv:
            c1, _ = srv.post_json("/api/start", {"jobs": []})
            self.assertEqual(c1, 400)
            c2, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": {"assignments": []}})
            self.assertEqual(c2, 400)

    def test_f5_b03_stop_unknown_or_idle_account_graceful_and_isolated(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan_a = {
                "assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "继续跑", "delay_seconds": 0.0}]}]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})[0], 200)
            c_stop, _ = srv.post_json("/api/stop", {"account": "nonexistent_account_999"})
            self.assertNotEqual(c_stop, 500)
            st = srv.wait_until_idle(timeout=15.0, account=acc_a["account"])
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)

    def test_f5_b04_global_stop_all_accounts(self) -> None:
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b]) as srv:
            plan_a = {"assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "A", "delay_seconds": 5.0}]}]}
            plan_b = {"assignments": [{"index": 1, "pairs": [{"target": "B群一", "username": "grp_B_1@chatroom", "text": "B", "delay_seconds": 5.0}]}]}
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a})[0], 200)
            self.assertEqual(srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})[0], 200)
            c_stop, _ = srv.post_json("/api/stop", {})
            self.assertEqual(c_stop, 200)
            st = srv.wait_until_idle(timeout=10.0)
            self.assertFalse(st["running"])
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 0)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 0)

    def test_f5_b05_autorun_run_now_with_no_targets_returns_400(self) -> None:
        acc_a = make_default_account("A")
        with SimServerHandle([acc_a]) as srv:
            code, res = srv.post_json("/api/auto/run-now", {})
            self.assertEqual(code, 400)
            self.assertFalse(res.get("ok"))


if __name__ == "__main__":
    unittest.main()
