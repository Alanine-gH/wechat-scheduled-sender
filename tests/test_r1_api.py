# -*- coding: utf-8 -*-
"""R1 / F2 HTTP 接口集成测试：真实 ThreadingHTTPServer + 真实临时 SQLite contact/session DB。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
TESTS = os.path.dirname(os.path.abspath(__file__))
for p in (BACKEND, TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)

import autorun as autorun_mod  # noqa: E402
import contacts as contacts_mod  # noqa: E402
import sender as sender_mod  # noqa: E402
import server as server_mod  # noqa: E402
from test_r1_findability import FakeWeChatDB, _create_account_dbs  # noqa: E402


class TestR1ApiEndpoints(unittest.TestCase):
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
            f.write("第一条测试文案\n第二条测试文案\n")
        cls.campaign_file = os.path.join(cls.data_dir, "campaign.txt")
        with open(cls.campaign_file, "w", encoding="utf-8") as f:
            f.write("[body]\n周常正文\n")

        cls.db_dir = os.path.join(cls.root, "wxdb")
        cls.acc_a = "wxid_api_a_1111"
        c_rows = [
            (1, "wxid_api_a", "我自己", "", "", 1, 0),
            (2, "wxid_ok1", "正常好友一", "", "", 1, 0),
            (3, "wxid_nosess", "未在会话", "", "", 1, 0),
            (4, "wxid_noname", "", "", "", 1, 0),
            (5, "wxid_dup1", "张三", "", "", 1, 0),
            (6, "wxid_dup2", "张三", "", "", 1, 0),
            (7, "2001@chatroom", "正常群一", "", "", 2, 0),
            (8, "wxid_alt", "小王昵称", "小王备注", "", 1, 0),
        ]
        sess = [
            ("wxid_ok1", 1000, 0, 1000),
            ("wxid_noname", 999, 0, 999),
            ("wxid_dup1", 998, 0, 998),
            ("wxid_dup2", 997, 0, 997),
            ("2001@chatroom", 996, 0, 996),
            ("wxid_alt", 995, 0, 995),
        ]
        _create_account_dbs(
            cls.db_dir, cls.acc_a, c_rows,
            [(1, "2001@chatroom", "wxid_api_a")],
            [(1, 1), (1, 2)],
            sess,
        )
        cls.fake_db = FakeWeChatDB(cls.db_dir, cls.acc_a)
        cls.accounts = [
            {"account": cls.acc_a, "wxid": "wxid_api_a", "path": os.path.join(cls.db_dir, cls.acc_a), "last_activity": 2000, "is_current": True},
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
        server_mod.RT.running = False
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
            mock.patch.object(contacts_mod, "get_db", return_value=self.fake_db),
            mock.patch.object(contacts_mod, "list_local_accounts", return_value=list(self.accounts)),
            # bind_wechat_instances 是 PID 级密码学探测（真机有微信时会真跑
            # PBKDF2，秒级）。单测里固定返回绑定好的伪实例，隔离真机状态。
            mock.patch.object(contacts_mod, "bind_wechat_instances", return_value=[
                {"hwnd": 99999, "pid": 4242, "title": "微信",
                 "account": self.acc_a, "wxid": "wxid_api_a",
                 "nickname": "我自己", "bind_source": "test",
                 "bound": True},
            ]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _req(self, method: str, path: str, payload=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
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

    def test_get_contacts_and_validate_endpoint(self):
        st, d = self._req("GET", f"/api/contacts?account={self.acc_a}")
        self.assertEqual(st, 200)
        by_u = {x["username"]: x for x in d["groups"] + d["friends"]}
        self.assertTrue(by_u["wxid_ok1"]["findable"])
        self.assertFalse(by_u["wxid_nosess"]["findable"])
        self.assertTrue(by_u["wxid_dup1"]["duplicate_name"])

        # check_live=1 透传给 get_live_session_snapshot
        with mock.patch.object(
            sender_mod, "get_live_session_snapshot",
            return_value={"available": True, "usernames": {"wxid_nosess"}, "names": set()},
        ):
            st2, d2 = self._req("GET", f"/api/contacts?account={self.acc_a}&check_live=1")
            self.assertEqual(st2, 200)
            by_u2 = {x["username"]: x for x in d2["friends"]}
            self.assertTrue(by_u2["wxid_nosess"]["findable"])

        # POST /api/contacts/validate
        st3, val = self._req("POST", "/api/contacts/validate", {
            "account": self.acc_a,
            "targets": [
                {"name": "正常好友一", "username": "wxid_ok1"},
                {"name": "未在会话", "username": "wxid_nosess"},
                "张三",
            ],
        })
        self.assertEqual(st3, 200)
        self.assertFalse(val["ok"])
        self.assertEqual(len(val["valid"]), 1)
        self.assertEqual([x["code"] for x in val["invalid"]], ["NOT_IN_SESSION_LIST", "DUPLICATE_NAME_NO_USERNAME"])

    def test_plan_preflight_blocks_filters_and_preserves_duplicate_usernames(self):
        # 1) 严格模式拦下不可定位目标
        st, bad = self._req("POST", "/api/plan", {
            "account": self.acc_a,
            "targets": [
                {"name": "正常好友一", "username": "wxid_ok1"},
                {"name": "未在会话", "username": "wxid_nosess"},
            ],
        })
        self.assertEqual(st, 400)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["invalid"][0]["code"], "NOT_IN_SESSION_LIST")

        # 2) filter_invalid=true 过滤无效目标后生成计划
        st2, ok_filt = self._req("POST", "/api/plan", {
            "account": self.acc_a,
            "filter_invalid": True,
            "targets": [
                {"name": "正常好友一", "username": "wxid_ok1"},
                {"name": "未在会话", "username": "wxid_nosess"},
            ],
        })
        self.assertEqual(st2, 200)
        self.assertTrue(ok_filt["ok"])
        self.assertEqual(len(ok_filt["filtered_out"]), 1)
        self.assertEqual(ok_filt["plan"]["target_count"], 1)

        # 3) 全部被过滤时返回 400
        st3, empty_filt = self._req("POST", "/api/plan", {
            "account": self.acc_a,
            "filter_invalid": True,
            "targets": [{"name": "未在会话", "username": "wxid_nosess"}],
        })
        self.assertEqual(st3, 400)
        self.assertFalse(empty_filt["ok"])

        # 4) 同名联系人分别携带不同 username（普通 + 编排模式）
        dup_targets = [
            {"name": "张三", "username": "wxid_dup1", "kind": "friend"},
            {"name": "张三", "username": "wxid_dup2", "kind": "friend"},
        ]
        st4, p_std = self._req("POST", "/api/plan", {"account": self.acc_a, "targets": dup_targets})
        self.assertEqual(st4, 200)
        self.assertEqual({p["username"] for p in p_std["plan"]["assignments"][0]["pairs"]}, {"wxid_dup1", "wxid_dup2"})

        st5, p_cmp = self._req("POST", "/api/plan", {
            "account": self.acc_a,
            "campaign": True,
            "targets": dup_targets,
        })
        self.assertEqual(st5, 200)
        self.assertEqual([e["username"] for e in p_cmp["plan"]["events"]], ["wxid_dup1", "wxid_dup2"])

    def test_start_preflight_blocks_before_window_check_and_supports_filter_invalid(self):
        bad_plan = {
            "assignments": [{
                "index": 1,
                "pairs": [
                    {"target": "正常好友一", "username": "wxid_ok1", "text": "hi"},
                    {"target": "未在会话", "username": "wxid_nosess", "text": "hi"},
                ],
            }],
        }
        # 即使没有微信窗口，也先被预检拦下返回 400 + invalid
        with mock.patch.object(server_mod, "find_wechat_window", return_value=None):
            st, r = self._req("POST", "/api/start", {"account": self.acc_a, "plan": bad_plan})
            self.assertEqual(st, 400)
            self.assertFalse(r["ok"])
            self.assertEqual(r["invalid"][0]["code"], "NOT_IN_SESSION_LIST")

        # filter_invalid=true 剥离无效条目后再跑
        started_plans = []
        with mock.patch.object(server_mod, "find_wechat_window", return_value=99999), \
                mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started_plans.append(pl)):
            st2, r2 = self._req("POST", "/api/start", {
                "account": self.acc_a,
                "filter_invalid": True,
                "plan": bad_plan,
            })
            self.assertEqual(st2, 200)
            self.assertTrue(r2["ok"])
            self.assertEqual(len(r2["filtered_out"]), 1)
            # 等线程回调落入 started_plans
            for _ in range(20):
                if started_plans:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(len(started_plans), 1)
            self.assertEqual(len(started_plans[0]["assignments"][0]["pairs"]), 1)
            self.assertEqual(started_plans[0]["assignments"][0]["pairs"][0]["username"], "wxid_ok1")

    def test_auto_targets_validation_and_run_events_username_precedence(self):
        st, bad = self._req("POST", "/api/auto/targets", {
            "account": self.acc_a,
            "targets": [{"name": "未在会话", "username": "wxid_nosess"}],
        })
        self.assertEqual(st, 400)
        self.assertFalse(bad["ok"])

        st2, ok_res = self._req("POST", "/api/auto/targets", {
            "account": self.acc_a,
            "filter_invalid": True,
            "targets": [
                {"name": "张三", "username": "wxid_dup1"},
                {"name": "张三", "username": "wxid_dup2"},
                {"name": "未在会话", "username": "wxid_nosess"},
            ],
        })
        self.assertEqual(st2, 200)
        self.assertEqual(ok_res["saved"], 2)
        saved_task = autorun_mod.load_task(self.data_dir)
        self.assertEqual([t["username"] for t in saved_task["targets"]], ["wxid_dup1", "wxid_dup2"])

        # _run_events 必须优先使用 ev.get("username") 而非被重名覆盖的 username_of
        sent_wxids = []

        class _StubEngine:
            def send_to(self, target, text, display=None, username=None, **_kw):
                sent_wxids.append((display, username))
                return {"ok": True}

        server_mod.RT.running = True
        try:
            plan = {
                "mode": "campaign",
                "start_at": "00:00",
                "username_of": {"张三": "wxid_dup2"},
                "events": [
                    {"at": "2020-01-01T00:00:00", "target": "张三", "username": "wxid_dup1", "kind": "main", "text": "hi"},
                    {"at": "2020-01-01T00:00:00", "target": "张三", "username": "wxid_dup2", "kind": "main", "text": "hi"},
                ],
            }
            with mock.patch.object(server_mod.time, "sleep"):
                server_mod._run_events(_StubEngine(), plan)
            self.assertEqual(sent_wxids, [("张三", "wxid_dup1"), ("张三", "wxid_dup2")])
        finally:
            server_mod.RT.running = False

    def test_start_with_alt_nick_name_and_missing_username(self):
        # 1) 经典模式：target 用 nick_name「小王昵称」且不传 username，/api/start 必须保留并补全为「小王备注」+ wxid_alt
        started = []
        alt_plan = {
            "assignments": [{
                "index": 1,
                "pairs": [
                    {"target": "小王昵称", "text": "hi"},
                    {"target": "未在会话", "username": "wxid_nosess", "text": "skip"},
                ],
            }],
        }
        with mock.patch.object(server_mod, "find_wechat_window", return_value=99999), \
                mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started.append(pl)):
            st, res = self._req("POST", "/api/start", {
                "account": self.acc_a,
                "filter_invalid": True,
                "plan": alt_plan,
            })
            self.assertEqual(st, 200)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["filtered_out"]), 1)
            for _ in range(20):
                if started:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(len(started), 1)
            pairs = started[0]["assignments"][0]["pairs"]
            self.assertEqual(len(pairs), 1)
            self.assertEqual(pairs[0]["target"], "小王备注")
            self.assertEqual(pairs[0]["username"], "wxid_alt")

        # 2) 编排模式：target 用 nick_name 且携带 username，同样不得被过滤成空计划
        started_cmp = []
        cmp_plan = {
            "mode": "campaign",
            "events": [
                {"at": "2026-11-30T20:00:00", "target": "小王昵称", "username": "wxid_alt", "kind": "main", "text": "hi"},
            ],
        }
        with mock.patch.object(server_mod, "find_wechat_window", return_value=99999), \
                mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started_cmp.append(pl)):
            st2, res2 = self._req("POST", "/api/start", {
                "account": self.acc_a,
                "plan": cmp_plan,
            })
            self.assertEqual(st2, 200)
            self.assertTrue(res2["ok"])
            for _ in range(20):
                if started_cmp:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(len(started_cmp), 1)
            ev0 = started_cmp[0]["events"][0]
            self.assertEqual(ev0["target"], "小王备注")
            self.assertEqual(ev0["username"], "wxid_alt")

    def test_non_list_targets_rejected_with_400_and_preserves_auto_task(self):
        # 先保存合法名单到 auto_task.json
        st_init, _ = self._req("POST", "/api/auto/targets", {
            "account": self.acc_a,
            "targets": [{"name": "正常好友一", "username": "wxid_ok1"}],
        })
        self.assertEqual(st_init, 200)
        before_targets = autorun_mod.load_task(self.data_dir)["targets"]
        self.assertEqual([t["username"] for t in before_targets], ["wxid_ok1"])

        # 非 list 的 targets（字符串、空串、字典、空字典）一律被 /api/plan、/api/auto/targets 拒绝 400
        for bad_targets in ("小王备注", "", {"name": "正常好友一"}, {}):
            st_p, res_p = self._req("POST", "/api/plan", {
                "account": self.acc_a,
                "targets": bad_targets,
            })
            self.assertEqual(st_p, 400, f"/api/plan should 400 for {bad_targets!r}")
            self.assertFalse(res_p["ok"])
            self.assertTrue(len(res_p.get("invalid") or []) >= 1)

            for filt in (False, True):
                st_a, res_a = self._req("POST", "/api/auto/targets", {
                    "account": self.acc_a,
                    "filter_invalid": filt,
                    "targets": bad_targets,
                })
                self.assertEqual(st_a, 400, f"/api/auto/targets should 400 for {bad_targets!r}")
                self.assertFalse(res_a["ok"])

            st_v, res_v = self._req("POST", "/api/contacts/validate", {
                "account": self.acc_a,
                "targets": bad_targets,
            })
            self.assertEqual(st_v, 200)
            self.assertFalse(res_v["ok"])
            self.assertEqual(res_v["valid"], [])
            self.assertTrue(len(res_v["invalid"]) >= 1)

        # 确认 auto_task.json 原有合法 targets 未被清空或覆盖
        after_targets = autorun_mod.load_task(self.data_dir)["targets"]
        self.assertEqual(after_targets, before_targets)

    def test_start_filter_invalid_does_not_misdeliver_shared_nick_or_remark(self):
        # 构造共享 nick_name / remark 的场景：
        # - wxid_share_a: remark="张三", nick_name="共同昵称", in_session=True (valid)
        # - wxid_share_b: remark="", nick_name="共同昵称", in_session=False (invalid: NOT_IN_SESSION_LIST)
        # - wxid_share_d: remark="李四", nick_name="共同昵称2", in_session=True (valid)
        # - wxid_share_c: remark="共同昵称2", nick_name="别的昵称", in_session=False (invalid: NOT_IN_SESSION_LIST)
        with tempfile.TemporaryDirectory() as tmp_sub:
            acc = "wxid_share_self_4444"
            c_rows = [
                (1, "wxid_share_self", "我自己S", "", "", 1, 0),
                (2, "wxid_share_a", "共同昵称", "张三", "", 1, 0),
                (3, "wxid_share_b", "共同昵称", "", "", 1, 0),
                (4, "wxid_share_d", "共同昵称2", "李四", "", 1, 0),
                (5, "wxid_share_c", "别的昵称", "共同昵称2", "", 1, 0),
            ]
            sess = [
                ("wxid_share_a", 1000, 0, 1000),
                ("wxid_share_d", 999, 0, 999),
            ]
            _create_account_dbs(tmp_sub, acc, c_rows, [], [], sess)
            fake_db = FakeWeChatDB(tmp_sub, acc)
            accs = [{
                "account": acc, "wxid": "wxid_share_self",
                "path": os.path.join(tmp_sub, acc),
                "last_activity": 3000, "is_current": True,
            }]

            with mock.patch.object(contacts_mod, "get_db", return_value=fake_db), \
                    mock.patch.object(contacts_mod, "list_local_accounts", return_value=accs), \
                    mock.patch.object(server_mod, "find_wechat_window", return_value=99999):

                # 变体 1A：有效项用 remark="张三"+username，无效项用共享 nick_name="共同昵称"（无 username）
                started_1a = []
                with mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started_1a.append(pl)):
                    st, res = self._req("POST", "/api/start", {
                        "account": acc,
                        "filter_invalid": True,
                        "plan": {
                            "assignments": [{
                                "index": 1,
                                "pairs": [
                                    {"target": "张三", "username": "wxid_share_a", "text": "to_A"},
                                    {"target": "共同昵称", "text": "to_B"},
                                ],
                            }],
                        },
                    })
                    self.assertEqual(st, 200)
                    self.assertTrue(res["ok"])
                    self.assertEqual([x["username"] for x in res["filtered_out"]], ["wxid_share_b"])
                    for _ in range(20):
                        if started_1a:
                            break
                        threading.Event().wait(0.05)
                    self.assertEqual(len(started_1a), 1)
                    pairs_1a = started_1a[0]["assignments"][0]["pairs"]
                    self.assertEqual(len(pairs_1a), 1)
                    self.assertEqual(pairs_1a[0]["username"], "wxid_share_a")
                    self.assertEqual(pairs_1a[0]["target"], "张三")
                    self.assertEqual(pairs_1a[0]["text"], "to_A")

                # 变体 1B：有效项直接用 nick_name="共同昵称"+username，无效项用共享 nick_name="共同昵称"（无 username）
                started_1b = []
                with mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started_1b.append(pl)):
                    st, res = self._req("POST", "/api/start", {
                        "account": acc,
                        "filter_invalid": True,
                        "plan": {
                            "assignments": [{
                                "index": 1,
                                "pairs": [
                                    {"target": "共同昵称", "username": "wxid_share_a", "text": "to_A"},
                                    {"target": "共同昵称", "text": "to_B"},
                                ],
                            }],
                        },
                    })
                    self.assertEqual(st, 200)
                    self.assertTrue(res["ok"])
                    self.assertEqual([x["username"] for x in res["filtered_out"]], ["wxid_share_b"])
                    for _ in range(20):
                        if started_1b:
                            break
                        threading.Event().wait(0.05)
                    self.assertEqual(len(started_1b), 1)
                    pairs_1b = started_1b[0]["assignments"][0]["pairs"]
                    self.assertEqual(len(pairs_1b), 1)
                    self.assertEqual(pairs_1b[0]["username"], "wxid_share_a")
                    self.assertEqual(pairs_1b[0]["target"], "张三")
                    self.assertEqual(pairs_1b[0]["text"], "to_A")

                # 变体 2：共享 remark/nick_name（wxid_share_d 有效，wxid_share_c remark="共同昵称2" 无效）
                started_2 = []
                with mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started_2.append(pl)):
                    st, res = self._req("POST", "/api/start", {
                        "account": acc,
                        "filter_invalid": True,
                        "plan": {
                            "assignments": [{
                                "index": 1,
                                "pairs": [
                                    {"target": "李四", "username": "wxid_share_d", "text": "to_D"},
                                    {"target": "共同昵称2", "text": "to_C"},
                                ],
                            }],
                        },
                    })
                    self.assertEqual(st, 200)
                    self.assertTrue(res["ok"])
                    self.assertEqual([x["username"] for x in res["filtered_out"]], ["wxid_share_c"])
                    for _ in range(20):
                        if started_2:
                            break
                        threading.Event().wait(0.05)
                    self.assertEqual(len(started_2), 1)
                    pairs_2 = started_2[0]["assignments"][0]["pairs"]
                    self.assertEqual(len(pairs_2), 1)
                    self.assertEqual(pairs_2[0]["username"], "wxid_share_d")
                    self.assertEqual(pairs_2[0]["target"], "李四")
                    self.assertEqual(pairs_2[0]["text"], "to_D")

                # 变体 3：编排模式（events）同样覆盖上述两个场景
                started_cmp = []
                with mock.patch.object(server_mod, "_run_plan", side_effect=lambda pl, account=None: started_cmp.append(pl)):
                    st, res = self._req("POST", "/api/start", {
                        "account": acc,
                        "filter_invalid": True,
                        "plan": {
                            "mode": "campaign",
                            "events": [
                                {"at": "2026-11-30T20:00:00", "target": "共同昵称", "username": "wxid_share_a", "kind": "main", "text": "to_A"},
                                {"at": "2026-11-30T20:01:00", "target": "共同昵称", "kind": "main", "text": "to_B"},
                                {"at": "2026-11-30T20:02:00", "target": "李四", "username": "wxid_share_d", "kind": "main", "text": "to_D"},
                                {"at": "2026-11-30T20:03:00", "target": "共同昵称2", "kind": "main", "text": "to_C"},
                            ],
                        },
                    })
                    self.assertEqual(st, 200)
                    self.assertTrue(res["ok"])
                    self.assertEqual([x["username"] for x in res["filtered_out"]], ["wxid_share_b", "wxid_share_c"])
                    for _ in range(20):
                        if started_cmp:
                            break
                        threading.Event().wait(0.05)
                    self.assertEqual(len(started_cmp), 1)
                    evs = started_cmp[0]["events"]
                    self.assertEqual([(e["target"], e["username"], e["text"]) for e in evs], [
                        ("张三", "wxid_share_a", "to_A"),
                        ("李四", "wxid_share_d", "to_D"),
                    ])

    def test_r2_schedule_settings_and_plan_integer_seconds_validation(self):
        settings_path = os.path.join(self.data_dir, "settings.json")
        if os.path.exists(settings_path):
            os.remove(settings_path)
        try:
            # 1) 默认 /api/schedule 返回整数秒 180 / 300
            st0, sc0 = self._req("GET", "/api/schedule")
            self.assertEqual(st0, 200)
            self.assertEqual(sc0["interval_min"], 180)
            self.assertEqual(sc0["interval_max"], 300)

            # 2) POST /api/schedule 接受合法整数秒并持久化
            st_ok, sc_ok = self._req("POST", "/api/schedule", {
                "interval_min": 5,
                "interval_max": 12,
            })
            self.assertEqual(st_ok, 200)
            self.assertEqual(sc_ok["interval_min"], 5)
            self.assertEqual(sc_ok["interval_max"], 12)
            with open(settings_path, "r", encoding="utf-8") as f:
                saved_before = f.read()

            # 3) POST /api/schedule 拒绝小数/字符串小数/0/越界/倒挂/改单位，且不覆盖磁盘
            for bad_payload in (
                {"interval_min": 3.5, "interval_max": 10},
                {"interval_min": "5.0", "interval_max": 10},
                {"interval_min": "1e2", "interval_max": 200},
                {"interval_min": 0, "interval_max": 10},
                {"interval_min": 1, "interval_max": 36001},
                {"interval_min": True, "interval_max": 10},
                {"interval_min": 20, "interval_max": 10},
                {"interval_unit": "minutes", "interval_min": 5},
            ):
                st_bad, res_bad = self._req("POST", "/api/schedule", bad_payload)
                self.assertEqual(st_bad, 400, f"/api/schedule should 400 for {bad_payload!r}")
                self.assertFalse(res_bad["ok"])
                with open(settings_path, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), saved_before)

            # 4) POST /api/settings 锁定 interval_unit，拒绝非法值且不写盘
            st_set_bad, res_set_bad = self._req("POST", "/api/settings", {
                "interval_unit": "minutes",
                "interval_min": 8,
            })
            self.assertEqual(st_set_bad, 400)
            self.assertFalse(res_set_bad["ok"])
            with open(settings_path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), saved_before)

            # 5) POST /api/plan（普通 + 编排）按整数秒生成并严格校验
            targets = [
                {"name": "正常好友一", "username": "wxid_ok1"},
                {"name": "正常群一", "username": "2001@chatroom"},
            ]
            st_p, res_p = self._req("POST", "/api/plan", {
                "account": self.acc_a,
                "targets": targets,
                "interval_min": 2,
                "interval_max": 3,
            })
            self.assertEqual(st_p, 200)
            pairs = res_p["plan"]["assignments"][0]["pairs"]
            self.assertEqual(pairs[0]["delay_seconds"], 0)
            self.assertIn(pairs[1]["delay_seconds"], (2, 3))
            self.assertIs(type(res_p["plan"]["estimated_seconds"]), int)
            self.assertIn(res_p["plan"]["estimated_seconds"], (2, 3))

            st_cp, res_cp = self._req("POST", "/api/plan", {
                "account": self.acc_a,
                "targets": targets,
                "campaign": True,
                "interval_min": 2,
                "interval_max": 3,
            })
            self.assertEqual(st_cp, 200)
            self.assertIs(type(res_cp["plan"]["span_seconds"]), int)
            self.assertIs(type(res_cp["plan"]["estimated_seconds"]), int)

            for camp_flag in (False, True):
                for bad_iv in (
                    {"interval_min": 0, "interval_max": 3},
                    {"interval_min": 3.5, "interval_max": 5},
                    {"interval_min": "5.0", "interval_max": 10},
                    {"interval_min": "1e2", "interval_max": 200},
                    {"interval_min": 1, "interval_max": 36001},
                    {"interval_min": 10, "interval_max": 5},
                ):
                    payload = {"account": self.acc_a, "targets": targets, **bad_iv}
                    if camp_flag:
                        payload["campaign"] = True
                    st_b, r_b = self._req("POST", "/api/plan", payload)
                    self.assertEqual(st_b, 400, f"/api/plan(campaign={camp_flag}) should 400 for {bad_iv!r}")
                    self.assertFalse(r_b["ok"])
        finally:
            if os.path.exists(settings_path):
                os.remove(settings_path)

    def test_r2_execute_plan_logs_integer_seconds(self):
        class _StubEngine:
            account = "stub"

            def send_to(self, target, text, display=None, username=None, **_kw):
                return {"ok": True, "verified": True}

        st_slot = server_mod.RT.bind_thread(None)
        try:
            plan = {
                "_slot": st_slot,
                "assignments": [{
                    "index": 1,
                    "pairs": [
                        {"target": "正常好友一", "username": "wxid_ok1", "text": "第一条", "delay_seconds": 0},
                        {"target": "正常群一", "username": "2001@chatroom", "text": "第二条", "delay_seconds": 3},
                    ],
                }],
            }
            with mock.patch.object(server_mod.time, "sleep"):
                server_mod._execute_plan(_StubEngine(), plan)
            log_msgs = [item["msg"] for item in server_mod.RT.logs]
            self.assertTrue(
                any("等待 3 秒后发送 -> 正常群一" in m for m in log_msgs),
                f"Expected '等待 3 秒后发送 -> 正常群一' in {log_msgs!r}",
            )
            self.assertFalse(any("分钟后发送" in m for m in log_msgs))
        finally:
            server_mod.RT.unbind_thread()

    def test_r3_app_version_default_override_and_manual_endpoints(self):
        # 1) 默认 /api/app 返回 2.3.0，显式覆写 APP_VERSION 时原样保留
        st_app, d_app = self._req("GET", "/api/app")
        self.assertEqual(st_app, 200)
        self.assertEqual(d_app["version"], "2.3.0")

        with mock.patch.object(server_mod, "APP_VERSION", "2.0.6"):
            st_ov, d_ov = self._req("GET", "/api/app")
            self.assertEqual(st_ov, 200)
            self.assertEqual(d_ov["version"], "2.0.6")

        # 2) GET /api/manual 读取真实 docs/使用说明-给使用者.md
        st_man, d_man = self._req("GET", "/api/manual")
        self.assertEqual(st_man, 200)
        self.assertTrue(d_man["ok"])
        self.assertTrue(len(d_man["markdown"]) > 50)
        self.assertIsInstance(d_man["has_pdf"], bool)
        self.assertEqual(d_man["version"], "2.3.0")

        # 3) GET /api/manual/pdf（若存在 PDF 返回 application/pdf；缺失时返回 404 JSON）
        url_pdf = f"http://127.0.0.1:{self.port}/api/manual/pdf"
        if d_man["has_pdf"]:
            with urllib.request.urlopen(url_pdf, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("application/pdf", resp.headers.get("Content-Type", ""))
                self.assertTrue(resp.read(8).startswith(b"%PDF-"))

        with tempfile.TemporaryDirectory() as empty_docs:
            with mock.patch.object(server_mod, "DOCS_DIR", empty_docs):
                st_m404, r_m404 = self._req("GET", "/api/manual")
                self.assertEqual(st_m404, 404)
                self.assertFalse(r_m404["ok"])
                st_p404, r_p404 = self._req("GET", "/api/manual/pdf")
                self.assertEqual(st_p404, 404)
                self.assertFalse(r_p404["ok"])


if __name__ == "__main__":
    unittest.main()
