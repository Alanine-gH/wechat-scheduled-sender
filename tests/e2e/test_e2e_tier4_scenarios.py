# -*- coding: utf-8 -*-
"""Tier 4 E2E Real-World Application Scenarios (6 comprehensive multi-step workflows)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import json

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tests.e2e import FRONTEND_DIR, REPO_ROOT, VENDOR_PYTHON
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


class TestTier4Scenarios(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = HeadlessBrowser(tmp_parent=_scratch_base())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def test_s1_e2e_r1_browser_campaign(self) -> None:
        """Scenario 1: Load account -> drag-box & select-all mixed friends+groups (with unfindable) -> plan -> start -> DB verify."""
        acc = make_default_account(
            "A",
            groups=[
                {"username": "s1_g1@chatroom", "nick_name": "S1群甲", "member_count": 10},
                {"username": "s1_g2@chatroom", "nick_name": "S1群乙", "member_count": 8},
                {"username": "s1_hidden@chatroom", "nick_name": "S1隐藏群", "member_count": 4},
            ],
            friends=[
                {"username": "wxid_s1_f1", "nick_name": "S1好友甲"},
                {"username": "wxid_s1_f2", "nick_name": "S1好友乙"},
            ],
            sessions=[
                {"username": "s1_g1@chatroom", "is_hidden": 0},
                {"username": "s1_g2@chatroom", "is_hidden": 0},
                {"username": "s1_hidden@chatroom", "is_hidden": 1},
                {"username": "wxid_s1_f1", "is_hidden": 0},
                {"username": "wxid_s1_f2", "is_hidden": 0},
            ],
            uia_sessions=[
                {"username": "s1_g1@chatroom", "name": "S1群甲"},
                {"username": "s1_g2@chatroom", "name": "S1群乙"},
                {"username": "wxid_s1_f1", "name": "S1好友甲"},
                {"username": "wxid_s1_f2", "name": "S1好友乙"},
            ],
        )
        with SimServerHandle([acc], messages_text="S1实战群发通知\n") as srv:
            page = open_console(self.browser, srv)
            try:
                open_msel_panel(page)
                # 1) Drag-box first two rows
                items = get_msel_items(page)
                r0, r1 = items[0]["rect"], items[1]["rect"]
                page.drag_box(r0["left"] + 15, r0["top"] + 4, r1["left"] + 120, r1["bottom"] - 4, steps=10)
                self.assertGreaterEqual(get_selected_metrics(page)["mSelected"], 1)

                # 2) Select-all (excludes unfindable s1_hidden)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                metrics = get_selected_metrics(page)
                chip_keys = {c["key"] for c in metrics["chips"]}
                self.assertEqual(chip_keys, {"group::s1_g1@chatroom", "group::s1_g2@chatroom", "friend::wxid_s1_f1", "friend::wxid_s1_f2"})

                # 3) Close panel, generate plan, start campaign
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                page.set_input_value("#iMin", "0.01")
                page.set_input_value("#iMax", "0.01")
                page.click("#genPlan")
                page.wait_for("document.querySelector('#planSum')?.textContent?.includes('覆盖 4 个目标')", timeout=6.0)
                page.click("#startBtn")

                # 预算：4 条 × 完整发送链（构造~2s + open~3s + send~2.5s + 回读）
                # ≈ 26s 实测，取 60s 余量防慢机抖动。
                st = srv.wait_until_idle(timeout=60.0, account=acc["account"])
                self.assertEqual(st["accounts"][acc["account"]]["progress"]["sent"], 4)
                for u in ("s1_g1@chatroom", "s1_g2@chatroom", "wxid_s1_f1", "wxid_s1_f2"):
                    msgs = srv.read_account_messages(acc["account"], u)
                    self.assertTrue(any("S1实战群发通知" in m["content"] for m in msgs), f"Missing DB delivery for {u}")
                assert_clean_page(page)
            finally:
                page.close()

    def test_s2_dual_wechat_concurrent_text_and_image_campaign(self) -> None:
        """Scenario 2: Dual WeChat with inverted DB mtimes, simultaneous text+image send, 0 409, 0 overlap, DB verified."""
        now = time.time()
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001, mtime=now - 7200)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002, mtime=now)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=120) as srv:
            img_a = srv.create_test_png("s2_a.png", (220, 40, 40))
            img_b = srv.create_test_png("s2_b.png", (40, 180, 40))

            c_wx, wx = srv.get_json("/api/wechat")
            self.assertEqual(c_wx, 200)
            self.assertEqual(wx["count"], 2)

            c_st, _ = srv.post_json(
                "/api/start",
                {
                    "jobs": [
                        {
                            "account": acc_a["account"],
                            "plan": {
                                "assignments": [
                                    {
                                        "index": 1,
                                        "pairs": [
                                            {"target": "A群一", "username": "grp_A_1@chatroom", "text": "S2_A_1", "media_path": img_a, "delay_seconds": 0.0},
                                            {"target": "A群二", "username": "grp_A_2@chatroom", "text": "S2_A_2", "delay_seconds": 0.0},
                                        ],
                                    }
                                ]
                            },
                        },
                        {
                            "account": acc_b["account"],
                            "plan": {
                                "assignments": [
                                    {
                                        "index": 1,
                                        "pairs": [
                                            {"target": "B群一", "username": "grp_B_1@chatroom", "text": "S2_B_1", "media_path": img_b, "delay_seconds": 0.0},
                                            {"target": "B群二", "username": "grp_B_2@chatroom", "text": "S2_B_2", "delay_seconds": 0.0},
                                        ],
                                    }
                                ]
                            },
                        },
                    ]
                },
            )
            self.assertEqual(c_st, 200)
            st = srv.wait_until_idle(timeout=30.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 2)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 2)
            self.assertEqual(srv.get_violations(), [])

            self.assertTrue(any(m["type"] == "图片" for m in srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")))
            self.assertTrue(any("S2_A_2" in m["content"] for m in srv.read_account_messages(acc_a["account"], "grp_A_2@chatroom")))
            self.assertTrue(any(m["type"] == "图片" for m in srv.read_account_messages(acc_b["account"], "grp_B_1@chatroom")))
            self.assertTrue(any("S2_B_2" in m["content"] for m in srv.read_account_messages(acc_b["account"], "grp_B_2@chatroom")))

    def test_s3_dual_wechat_scheduled_autorun_workflow(self) -> None:
        """Scenario 3: Configure dual-account AutoRun targets (filtering invalid), trigger /api/auto/run-now, verify both accounts."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            groups=[
                {"username": "grp_B_1@chatroom", "nick_name": "B群一", "member_count": 5},
                {"username": "grp_B_bad@chatroom", "nick_name": "B隐藏群", "member_count": 3},
            ],
            friends=[],
            sessions=[
                {"username": "grp_B_1@chatroom", "is_hidden": 0},
                {"username": "grp_B_bad@chatroom", "is_hidden": 1},
            ],
            uia_sessions=[{"username": "grp_B_1@chatroom", "name": "B群一"}],
        )
        with SimServerHandle([acc_a, acc_b]) as srv:
            c_t, r_t = srv.post_json(
                "/api/auto/targets",
                {
                    "dual_mode": True,
                    "filter_invalid": True,
                    "accounts": [
                        {"account": acc_a["account"], "targets": [{"name": "A群一", "username": "grp_A_1@chatroom"}]},
                        {
                            "account": acc_b["account"],
                            "targets": [
                                {"name": "B群一", "username": "grp_B_1@chatroom"},
                                {"name": "B隐藏群", "username": "grp_B_bad@chatroom"},
                            ],
                        },
                    ],
                },
            )
            self.assertEqual(c_t, 200, f"Dual /api/auto/targets failed: {r_t}")
            c_run, _ = srv.post_json("/api/auto/run-now", {})
            self.assertEqual(c_run, 200)
            st = srv.wait_until_idle(timeout=60.0)
            self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)
            self.assertEqual(srv.get_violations(), [])
            self.assertTrue(srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom"))
            self.assertTrue(srv.read_account_messages(acc_b["account"], "grp_B_1@chatroom"))

    def test_s4_selective_interruption_and_recovery(self) -> None:
        """Scenario 4: A & B run concurrently -> stop only A -> B finishes cleanly -> restart A."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], send_delay_ms=100) as srv:
            plan_a_slow = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "A群一", "username": "grp_A_1@chatroom", "text": "S4_A_1", "delay_seconds": 5.0},
                            {"target": "A群二", "username": "grp_A_2@chatroom", "text": "S4_A_2", "delay_seconds": 5.0},
                        ],
                    }
                ]
            }
            plan_b = {
                "assignments": [
                    {
                        "index": 1,
                        "pairs": [
                            {"target": "B群一", "username": "grp_B_1@chatroom", "text": "S4_B_1", "delay_seconds": 0.0},
                            {"target": "B群二", "username": "grp_B_2@chatroom", "text": "S4_B_2", "delay_seconds": 0.0},
                        ],
                    }
                ]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a_slow})[0], 200)
            self.assertEqual(srv.post_json("/api/start", {"account": acc_b["account"], "plan": plan_b})[0], 200)

            self.assertEqual(srv.post_json("/api/stop", {"account": acc_a["account"]})[0], 200)
            srv.wait_until_idle(timeout=30.0, account=acc_a["account"])
            # B：2 条完整链 ≈14s（构造+双发送+回读），全量套件并发时更慢，取 45s
            st_b = srv.wait_until_idle(timeout=45.0, account=acc_b["account"])
            self.assertEqual(st_b["accounts"][acc_b["account"]]["progress"]["sent"], 2)

            # Recover & restart Account A
            plan_a_fast = {
                "assignments": [{"index": 1, "pairs": [{"target": "A群一", "username": "grp_A_1@chatroom", "text": "S4_A_RECOVER", "delay_seconds": 0.0}]}]
            }
            self.assertEqual(srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan_a_fast})[0], 200)
            st_final = srv.wait_until_idle(timeout=40.0, account=acc_a["account"])
            self.assertEqual(st_final["accounts"][acc_a["account"]]["progress"]["sent"], 1)
            self.assertTrue(any("S4_A_RECOVER" in m["content"] for m in srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom")))

    def test_s5_electron_token_auth_and_duplicate_disambiguation(self) -> None:
        """Scenario 5: Electron-mode window.__WCS__ + --token sidecar + dual accounts + duplicate-name disambiguation."""
        acc_a = make_default_account(
            "A",
            hwnd=0x10010,
            pid=51001,
            groups=[
                {"username": "s5_dup1@chatroom", "nick_name": "重名核心群", "member_count": 5},
                {"username": "s5_dup2@chatroom", "nick_name": "重名核心群", "member_count": 7},
            ],
            friends=[],
            sessions=[
                {"username": "s5_dup1@chatroom", "is_hidden": 0},
                {"username": "s5_dup2@chatroom", "is_hidden": 0},
            ],
        )
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], token="e2e-electron-tok-99") as srv:
            # Verify HTTP auth rejects missing token with 401
            code_401, _ = srv.get_json("/api/wechat", omit_token=True)
            self.assertEqual(code_401, 401)

            page = open_console(self.browser, srv, electron_inject=True)
            try:
                # Dual accounts loaded cleanly in Electron-emulated CDP page
                opts = page.eval(
                    "[...document.querySelectorAll('#accountSel option')].map(o => o.value)",
                    await_promise=False,
                )
                self.assertIn(acc_a["account"], opts)
                self.assertIn(acc_b["account"], opts)

                # Send to disambiguated s5_dup2@chatroom
                plan = {
                    "assignments": [
                        {
                            "index": 1,
                            "pairs": [
                                {"target": "重名核心群", "username": "s5_dup2@chatroom", "text": "S5_DUP2_ONLY", "delay_seconds": 0.0}
                            ],
                        }
                    ]
                }
                c_s, _ = srv.post_json("/api/start", {"account": acc_a["account"], "plan": plan})
                self.assertEqual(c_s, 200)
                st = srv.wait_until_idle(timeout=20.0, account=acc_a["account"])
                self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
                self.assertTrue(any("S5_DUP2_ONLY" in m["content"] for m in srv.read_account_messages(acc_a["account"], "s5_dup2@chatroom")))
                self.assertEqual(srv.read_account_messages(acc_a["account"], "s5_dup1@chatroom"), [])
                assert_clean_page(page)
            finally:
                page.close()

    def test_s6_protected_backend_packaging_and_boot_isolation(self) -> None:
        """Scenario 6: protect_backend.py into temp dir -> confirm tests/e2e excluded -> boot _boot.pyc -> 401 & /api/app."""
        tmp = tempfile.mkdtemp(prefix="wcs-s6-pkg-", dir=_scratch_base())
        proc = None
        try:
            pkg_root = os.path.join(tmp, "app")
            out_backend = os.path.join(pkg_root, "backend")
            out_frontend = os.path.join(pkg_root, "frontend")
            data_root = os.path.join(tmp, "isolated_data")
            os.makedirs(out_backend, exist_ok=True)
            os.makedirs(data_root, exist_ok=True)
            shutil.copytree(FRONTEND_DIR, out_frontend)

            cp = subprocess.run(
                [
                    VENDOR_PYTHON,
                    os.path.join(REPO_ROOT, "tools", "protect_backend.py"),
                    "--src",
                    os.path.join(REPO_ROOT, "backend"),
                    "--out",
                    out_backend,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
            )
            self.assertEqual(cp.returncode, 0, cp.stderr)
            self.assertEqual(sorted(os.listdir(out_backend)), ["_boot.pyc", "core.bin"])

            token = "s6-boot-token"
            env = dict(os.environ)
            env["WCS_DATA_ROOT"] = data_root
            env["USERPROFILE"] = os.path.join(tmp, "home")
            env["APPDATA"] = os.path.join(tmp, "appdata")
            env["LOCALAPPDATA"] = os.path.join(tmp, "localappdata")
            for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA"):
                os.makedirs(env[k], exist_ok=True)

            proc = subprocess.Popen(
                [VENDOR_PYTHON, os.path.join(out_backend, "_boot.pyc"), "0", "--token", token, "--quiet", "--version", "2.1.0"],
                cwd=data_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            port = 0
            deadline = time.monotonic() + 12.0
            assert proc.stdout is not None
            while time.monotonic() < deadline:
                ln = proc.stdout.readline()
                if ln and ln.strip().startswith("PORT="):
                    port = int(ln.strip().split("=", 1)[1])
                    break
                time.sleep(0.05)
            self.assertGreater(port, 0)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/app", timeout=5.0)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/app", headers={"X-Token": token})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(info.get("version"), "2.1.0")
            self.assertEqual(os.path.normcase(info.get("data_root", "")), os.path.normcase(data_root))
        finally:
            if proc is not None:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        timeout=5.0,
                    )
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
            for _ in range(10):
                if not os.path.exists(tmp):
                    break
                shutil.rmtree(tmp, ignore_errors=True)
                time.sleep(0.1)

    def test_s7_browser_dual_wechat_concurrent_launch_and_logs(self) -> None:
        """Scenario 7 (v2.0.6 UI): Select A -> switch to B -> select B -> switch back preserves A -> #startDualBtn -> .acct-prog-row & prefixed #logs -> DB verify."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account("B", hwnd=0x20020, pid=52002)
        with SimServerHandle([acc_a, acc_b], messages_text="S7双微信并发通知\n") as srv:
            page = open_console(self.browser, srv)
            try:
                # 1) Wait for #instPanel and both bound instances
                page.wait_for(
                    "getComputedStyle(document.querySelector('#instPanel')).display !== 'none' "
                    "&& document.querySelectorAll('#instList .inst-row').length === 2",
                    timeout=10.0,
                )

                # Ensure starting on Account A
                page.click(f"#instList .inst-switch-btn[data-account={json.dumps(acc_a['account'])}]")
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('A群一')", timeout=8.0)

                # Select all 4 targets on Account A
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                self.assertEqual(get_selected_metrics(page)["mSelected"], 4)

                # 2) Switch to Account B via .inst-switch-btn -> B starts at 0 -> select all 4 on B
                page.click(f"#instList .inst-switch-btn[data-account={json.dumps(acc_b['account'])}]")
                page.wait_for(
                    f"document.querySelector('#accountSel')?.value === {json.dumps(acc_b['account'])} "
                    "&& document.querySelector('#mselList')?.textContent?.includes('B群一')",
                    timeout=8.0,
                )
                self.assertEqual(get_selected_metrics(page)["mSelected"], 0)

                open_msel_panel(page)
                page.click(sel_all)
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                self.assertEqual(get_selected_metrics(page)["mSelected"], 4)

                # 3) Switch back to Account A -> A's 4 targets MUST be preserved
                page.click(f"#instList .inst-switch-btn[data-account={json.dumps(acc_a['account'])}]")
                page.wait_for(
                    f"document.querySelector('#accountSel')?.value === {json.dumps(acc_a['account'])} "
                    "&& document.querySelector('#mselList')?.textContent?.includes('A群一')",
                    timeout=8.0,
                )
                metrics_a = get_selected_metrics(page)
                self.assertEqual(metrics_a["mSelected"], 4)
                self.assertEqual(
                    {c["key"] for c in metrics_a["chips"]},
                    {"group::grp_A_1@chatroom", "group::grp_A_2@chatroom", "friend::wxid_fr_A_1", "friend::wxid_fr_A_2"},
                )

                # 4) Launch both concurrently via #startDualBtn
                page.set_input_value("#iMin", "0.01")
                page.set_input_value("#iMax", "0.01")
                page.click("#startDualBtn")

                # Wait for async validate -> plan -> /api/start {jobs} to register both slots first
                page.wait_for(
                    "document.querySelectorAll('#acctProgressBox .acct-prog-row').length >= 2",
                    timeout=12.0,
                )
                srv.wait_until_idle(timeout=75.0, account=acc_a["account"])
                st = srv.wait_until_idle(timeout=75.0, account=acc_b["account"])
                self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 4)
                self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 4)

                # Wait for UI polling to reflect both .acct-prog-row & account-prefixed #logs
                page.wait_for(
                    "document.querySelectorAll('#acctProgressBox .acct-prog-row').length >= 2 "
                    "&& document.querySelector('#pSent')?.textContent?.trim() === '8' "
                    "&& document.querySelector('#logs')?.textContent?.includes('[测试号A]') "
                    "&& document.querySelector('#logs')?.textContent?.includes('[测试号B]')",
                    timeout=12.0,
                )

                for u in ("grp_A_1@chatroom", "grp_A_2@chatroom", "wxid_fr_A_1", "wxid_fr_A_2"):
                    self.assertTrue(
                        any("S7双微信并发通知" in (m.get("content") or "") for m in srv.read_account_messages(acc_a["account"], u)),
                        f"Missing DB delivery for A/{u}",
                    )
                for u in ("grp_B_1@chatroom", "grp_B_2@chatroom", "wxid_fr_B_1", "wxid_fr_B_2"):
                    self.assertTrue(
                        any("S7双微信并发通知" in (m.get("content") or "") for m in srv.read_account_messages(acc_b["account"], u)),
                        f"Missing DB delivery for B/{u}",
                    )
                self.assertEqual(srv.get_violations(), [])
                assert_clean_page(page)
            finally:
                page.close()

    def test_s8_browser_sequential_dual_start_and_selective_stop(self) -> None:
        """Scenario 8 (v2.0.6 UI): Start A via #startBtn -> switch #accountSel to B -> #startBtn enabled -> start B -> selectively stop A while B finishes."""
        acc_a = make_default_account("A", hwnd=0x10010, pid=51001)
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            groups=[
                {"username": "grp_B_1@chatroom", "nick_name": "B群一", "member_count": 8},
                {"username": "grp_B_2@chatroom", "nick_name": "B群二", "member_count": 6},
            ],
            friends=[],
            sessions=[
                {"username": "grp_B_1@chatroom", "is_hidden": 0},
                {"username": "grp_B_2@chatroom", "is_hidden": 0},
            ],
            uia_sessions=[
                {"username": "grp_B_1@chatroom", "name": "B群一"},
                {"username": "grp_B_2@chatroom", "name": "B群二"},
            ],
        )
        with SimServerHandle([acc_a, acc_b], messages_text="S8顺序启动与单停\n") as srv:
            page = open_console(self.browser, srv)
            try:
                page.wait_for(
                    "document.querySelectorAll('#instList .inst-row').length === 2",
                    timeout=10.0,
                )
                page.select_option("#accountSel", acc_a["account"])
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('A群一')", timeout=8.0)

                # Select all 4 on A with long interval so A keeps running while B starts and is selectively stopped
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                page.set_input_value("#iMin", "0.3")
                page.set_input_value("#iMax", "0.3")
                page.click("#startBtn")

                # Wait until Account A is visibly running in #acctProgressBox and #startBtn is disabled on A
                page.wait_for(
                    f"document.querySelector('#acctProgressBox .acct-prog-row[data-account={json.dumps(acc_a['account'])}]') !== null "
                    "&& document.querySelector('#startBtn').disabled === true",
                    timeout=10.0,
                )

                # Switch #accountSel to Account B -> #startBtn MUST NOT be disabled while A is running!
                page.select_option("#accountSel", acc_b["account"])
                page.wait_for(
                    f"document.querySelector('#accountSel')?.value === {json.dumps(acc_b['account'])} "
                    "&& document.querySelector('#mselList')?.textContent?.includes('B群一')",
                    timeout=8.0,
                )
                self.assertFalse(
                    page.eval("document.querySelector('#startBtn').disabled", await_promise=False),
                    "#startBtn must remain enabled on Account B while Account A is running!",
                )

                # Configure B fast and start Account B concurrently
                open_msel_panel(page)
                page.click(sel_all)
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)
                page.set_input_value("#iMin", "0.01")
                page.set_input_value("#iMax", "0.01")
                page.click("#startBtn")

                # Wait for both accounts to be visible in #acctProgressBox
                page.wait_for(
                    "document.querySelectorAll('#acctProgressBox .acct-prog-row').length >= 2 "
                    "&& getComputedStyle(document.querySelector('#stopCurBtn')).display !== 'none'",
                    timeout=10.0,
                )
                self.assertFalse(
                    page.eval("document.querySelector('#stopCurBtn').disabled", await_promise=False),
                    "#stopCurBtn must be enabled while active Account B is running",
                )

                # Selectively stop ONLY Account A via .inst-stop-btn while Account B finishes cleanly
                inst_stop_a = f"#instList .inst-stop-btn[data-account={json.dumps(acc_a['account'])}]"
                self.assertFalse(page.eval(f"document.querySelector({json.dumps(inst_stop_a)}).disabled", await_promise=False))
                page.click(inst_stop_a)

                st_a = srv.wait_until_idle(timeout=45.0, account=acc_a["account"])
                st_b = srv.wait_until_idle(timeout=45.0, account=acc_b["account"])
                self.assertLess(st_a["accounts"][acc_a["account"]]["progress"]["sent"], 4)
                self.assertEqual(st_b["accounts"][acc_b["account"]]["progress"]["sent"], 2)
                for u in ("grp_B_1@chatroom", "grp_B_2@chatroom"):
                    self.assertTrue(
                        any("S8顺序启动与单停" in (m.get("content") or "") for m in srv.read_account_messages(acc_b["account"], u)),
                        f"Missing DB delivery for B/{u}",
                    )
                self.assertEqual(srv.get_violations(), [])
                assert_clean_page(page)
            finally:
                page.close()

    def test_s9_browser_dual_autorun_save_summary_and_run_now(self) -> None:
        """Scenario 9 (v2.0.6 UI): Select targets on A & B -> #saveDualAutoBtn -> verify #autoTargetSummary & /api/auto accounts -> trigger /api/auto/run-now."""
        acc_a = make_default_account(
            "A",
            hwnd=0x10010,
            pid=51001,
            groups=[{"username": "grp_A_1@chatroom", "nick_name": "A群一", "member_count": 6}],
            friends=[],
            sessions=[{"username": "grp_A_1@chatroom", "is_hidden": 0}],
            uia_sessions=[{"username": "grp_A_1@chatroom", "name": "A群一"}],
        )
        acc_b = make_default_account(
            "B",
            hwnd=0x20020,
            pid=52002,
            groups=[{"username": "grp_B_1@chatroom", "nick_name": "B群一", "member_count": 6}],
            friends=[],
            sessions=[{"username": "grp_B_1@chatroom", "is_hidden": 0}],
            uia_sessions=[{"username": "grp_B_1@chatroom", "name": "B群一"}],
        )
        with SimServerHandle([acc_a, acc_b], messages_text="S9自动运行正文\n") as srv:
            page = open_console(self.browser, srv)
            try:
                page.wait_for("document.querySelectorAll('#instList .inst-row').length === 2", timeout=10.0)

                # Select A's target
                page.click(f"#instList .inst-switch-btn[data-account={json.dumps(acc_a['account'])}]")
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('A群一')", timeout=8.0)
                open_msel_panel(page)
                sel_all = find_select_all_selector(page)
                self.assertIsNotNone(sel_all)
                page.click(sel_all)
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)

                # Switch to B and select B's target
                page.click(f"#instList .inst-switch-btn[data-account={json.dumps(acc_b['account'])}]")
                page.wait_for("document.querySelector('#mselList')?.textContent?.includes('B群一')", timeout=8.0)
                open_msel_panel(page)
                page.click(sel_all)
                page.click("#mselBtn")
                page.wait_for("!document.querySelector('#mselPanel')?.classList.contains('open')", timeout=3.0)

                # Click #saveDualAutoBtn and verify #autoTargetSummary + /api/auto accounts
                page.click("#saveDualAutoBtn")
                page.wait_for(
                    "document.querySelector('#autoTargetSummary')?.textContent?.includes('双账号任务') "
                    "&& document.querySelector('#autoTargetSummary')?.textContent?.includes('测试号A') "
                    "&& document.querySelector('#autoTargetSummary')?.textContent?.includes('测试号B')",
                    timeout=10.0,
                )
                c_auto, auto_st = srv.get_json("/api/auto")
                self.assertEqual(c_auto, 200)
                self.assertEqual(
                    [g["account"] for g in (auto_st.get("accounts") or [])],
                    [acc_a["account"], acc_b["account"]],
                )

                # Trigger /api/auto/run-now
                c_run, r_run = srv.post_json("/api/auto/run-now", {})
                self.assertEqual(c_run, 200, r_run)
                st = srv.wait_until_idle(timeout=60.0)
                self.assertEqual(st["accounts"][acc_a["account"]]["progress"]["sent"], 1)
                self.assertEqual(st["accounts"][acc_b["account"]]["progress"]["sent"], 1)
                self.assertTrue(
                    any("S9自动运行正文" in (m.get("content") or "") for m in srv.read_account_messages(acc_a["account"], "grp_A_1@chatroom"))
                )
                self.assertTrue(
                    any("S9自动运行正文" in (m.get("content") or "") for m in srv.read_account_messages(acc_b["account"], "grp_B_1@chatroom"))
                )
                self.assertEqual(srv.get_violations(), [])
                assert_clean_page(page)
            finally:
                page.close()


if __name__ == "__main__":
    unittest.main()
