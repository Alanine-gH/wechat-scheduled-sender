# -*- coding: utf-8 -*-
"""R1 / F2 后端单元测试：联系人可查性、预检、重名 disambiguation、SendEngine.open_chat。

使用真实临时 SQLite 数据库（contact.db 与 session.db，表结构与 wechatauto 一致），
直接执行 contacts.py、planner.py、sender.py 与 myhistory.py 的真实业务逻辑。
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

from wechatauto import WeChatDB  # noqa: E402
import contacts as contacts_mod  # noqa: E402
import myhistory as myhistory_mod  # noqa: E402
import planner as planner_mod  # noqa: E402
import sender as sender_mod  # noqa: E402


class FakeWeChatDB(WeChatDB):
    """基于真实临时 SQLite 文件的 WeChatDB 测试替身（跳过 SQLCipher 解密，保留真实 SQL）。"""

    def __init__(self, db_dir: str, account: str, omit_session_db: bool = False):
        self.db_dir = db_dir
        self.account = account
        self.account_dir = os.path.join(db_dir, account)
        self.storage_dir = os.path.join(self.account_dir, "db_storage")
        self._db_files = []
        for root, _, names in os.walk(self.storage_dir):
            for name in sorted(names):
                if not name.endswith(".db"):
                    continue
                if omit_session_db and name == "session.db":
                    continue
                full = os.path.join(root, name)
                rel = os.path.relpath(full, self.storage_dir)
                self._db_files.append((rel, full, os.path.getsize(full)))
        self._keys = {}

    @property
    def wxid(self) -> str:
        return re.sub(r"_\w{4}$", "", self.account)

    def _open(self, rel: str) -> sqlite3.Connection:
        full = os.path.join(self.storage_dir, rel)
        conn = sqlite3.connect(full)
        conn.row_factory = sqlite3.Row
        return conn


def _create_account_dbs(
    base_dir: str,
    account: str,
    contacts_rows: list,
    chat_rooms: list,
    room_members: list,
    sessions: list,
):
    storage = os.path.join(base_dir, account, "db_storage")
    os.makedirs(storage, exist_ok=True)
    contact_path = os.path.join(storage, "contact.db")
    session_path = os.path.join(storage, "session.db")

    cc = sqlite3.connect(contact_path)
    cc.execute(
        "CREATE TABLE contact ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "username TEXT UNIQUE, nick_name TEXT, remark TEXT, alias TEXT, "
        "local_type INTEGER DEFAULT 1, delete_flag INTEGER DEFAULT 0)"
    )
    cc.execute(
        "CREATE TABLE chat_room ("
        "id INTEGER PRIMARY KEY, username TEXT UNIQUE, owner TEXT)"
    )
    cc.execute(
        "CREATE TABLE chatroom_member ("
        "room_id INTEGER, member_id INTEGER)"
    )
    for row in contacts_rows:
        cc.execute(
            "INSERT INTO contact(id, username, nick_name, remark, alias, local_type, delete_flag) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    for r in chat_rooms:
        cc.execute("INSERT INTO chat_room(id, username, owner) VALUES (?, ?, ?)", r)
    for m in room_members:
        cc.execute("INSERT INTO chatroom_member(room_id, member_id) VALUES (?, ?)", m)
    cc.commit()
    cc.close()

    sc = sqlite3.connect(session_path)
    sc.execute(
        "CREATE TABLE SessionTable ("
        "username TEXT PRIMARY KEY, unread_count INTEGER DEFAULT 0, "
        "summary TEXT DEFAULT '', last_timestamp INTEGER DEFAULT 0, "
        "last_msg_sender TEXT DEFAULT '', last_sender_display_name TEXT DEFAULT '', "
        "is_hidden INTEGER DEFAULT 0, sort_timestamp INTEGER DEFAULT 0)"
    )
    for s in sessions:
        sc.execute(
            "INSERT INTO SessionTable("
            "username, unread_count, summary, last_timestamp, "
            "last_msg_sender, last_sender_display_name, is_hidden, sort_timestamp) "
            "VALUES (?, 0, '', ?, '', '', ?, ?)",
            s,
        )
    sc.commit()
    sc.close()


class TestContactFindabilityAndValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_dir = self.tmp.name
        self.acc_a = "wxid_self_a_1111"
        self.acc_b = "wxid_self_b_2222"

        # 账号 A：覆盖正常好友/群、隐藏会话、缺省会话、无显示名、重名、群与好友跨类型重名、已删除、非好友(local_type=3)、>100 会话
        c_rows_a = [
            (1, "wxid_self_a", "我自己A", "", "self_a", 1, 0),
            (2, "wxid_good1", "李四昵称", "李四备注", "lisi_alias", 1, 0),
            (3, "wxid_hidden", "隐藏好友", "", "", 1, 0),
            (4, "wxid_nosess", "未在会话好友", "", "", 1, 0),
            (5, "wxid_noname", "", "", "", 1, 0),
            (6, "wxid_rawname", "wxid_rawname", "", "", 1, 0),
            (7, "wxid_dup1", "张三", "", "", 1, 0),
            (8, "wxid_dup2", "张三", "", "", 1, 0),
            (9, "wxid_vip_friend", "VIP", "", "", 1, 0),
            (10, "wxid_deleted", "已删好友", "", "", 1, 1),
            (11, "wxid_nonfriend", "群陌生人", "", "", 3, 0),
            (12, "1001@chatroom", "产品讨论群", "", "", 2, 0),
            (13, "1002@chatroom", "VIP", "", "", 2, 0),
            (14, "1003@chatroom", "", "", "", 2, 0),
            (15, "1004@chatroom", "不在会话群", "", "", 2, 0),
        ]
        # 额外造 115 个处于会话列表末尾的联系人，测试 >100 会话不截断
        sess_a = [
            ("wxid_good1", 1000, 0, 1000),
            ("wxid_hidden", 999, 1, 999),  # is_hidden=1 -> 不应算活跃会话
            ("wxid_noname", 998, 0, 998),
            ("wxid_rawname", 997, 0, 997),
            ("wxid_dup1", 996, 0, 996),
            ("wxid_dup2", 995, 0, 995),
            ("wxid_vip_friend", 994, 0, 994),
            ("1001@chatroom", 993, 0, 993),
            ("1002@chatroom", 992, 0, 992),
            ("1003@chatroom", 991, 0, 991),
        ]
        for idx in range(120):
            uid = f"wxid_bulk_{idx:03d}"
            cid = 100 + idx
            c_rows_a.append((cid, uid, f"批量好友{idx:03d}", "", "", 1, 0))
            sess_a.append((uid, 900 - idx, 0, 900 - idx))

        rooms_a = [
            (1, "1001@chatroom", "wxid_self_a"),
            (2, "1002@chatroom", "wxid_self_a"),
            (3, "1003@chatroom", "wxid_self_a"),
            (4, "1004@chatroom", "wxid_self_a"),
        ]
        members_a = [(1, 1), (1, 2), (2, 1), (3, 1), (4, 1)]
        _create_account_dbs(self.db_dir, self.acc_a, c_rows_a, rooms_a, members_a, sess_a)

        # 账号 B：非当前登录账号
        c_rows_b = [
            (1, "wxid_self_b", "我自己B", "", "", 1, 0),
            (2, "wxid_b1", "账号B好友", "", "", 1, 0),
        ]
        sess_b = [("wxid_b1", 500, 0, 500)]
        _create_account_dbs(self.db_dir, self.acc_b, c_rows_b, [], [], sess_b)

        self.dbs = {
            self.acc_a: FakeWeChatDB(self.db_dir, self.acc_a),
            self.acc_b: FakeWeChatDB(self.db_dir, self.acc_b),
        }
        self.accounts = [
            {"account": self.acc_a, "wxid": "wxid_self_a", "path": os.path.join(self.db_dir, self.acc_a), "last_activity": 2000, "is_current": True},
            {"account": self.acc_b, "wxid": "wxid_self_b", "path": os.path.join(self.db_dir, self.acc_b), "last_activity": 1000, "is_current": False},
        ]

        self.p1 = mock.patch.object(
            contacts_mod, "get_db",
            side_effect=lambda acc=None: self.dbs[acc or self.acc_a],
        )
        self.p2 = mock.patch.object(
            contacts_mod, "list_local_accounts",
            side_effect=lambda: list(self.accounts),
        )
        self.p1.start()
        self.p2.start()

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()
        self.tmp.cleanup()

    def test_get_contacts_enrichment_and_over_100_sessions(self):
        res = contacts_mod.get_contacts(self.acc_a)
        self.assertTrue(res["is_current_login"])
        self.assertTrue(res["session_available"])
        self.assertGreater(res["session_count"], 120)

        by_u = {x["username"]: x for x in res["groups"] + res["friends"]}

        # 正常好友
        good = by_u["wxid_good1"]
        self.assertTrue(good["findable"])
        self.assertTrue(good["in_session"])
        self.assertTrue(good["has_display_name"])
        self.assertFalse(good["duplicate_name"])
        self.assertEqual(good["findable_reason"], "")

        # 正常群（含 nick_name / remark / member_count）
        grp = by_u["1001@chatroom"]
        self.assertTrue(grp["findable"])
        self.assertEqual(grp["nick_name"], "产品讨论群")
        self.assertEqual(grp["remark"], "")
        self.assertEqual(grp["member_count"], 2)

        # is_hidden=1 与未在 session.db 中的联系人：虽不在会话列表（in_session=False），
        # 但有可用显示名，v2.3.0+ 走微信原生搜索仍可定位（findable=True）
        self.assertFalse(by_u["wxid_hidden"]["in_session"])
        self.assertTrue(by_u["wxid_hidden"]["findable"])
        self.assertEqual(by_u["wxid_hidden"]["findable_reason"], "")

        self.assertFalse(by_u["wxid_nosess"]["in_session"])
        self.assertTrue(by_u["wxid_nosess"]["findable"])
        self.assertFalse(by_u["1004@chatroom"]["in_session"])
        self.assertTrue(by_u["1004@chatroom"]["findable"])

        # 无显示名或原始 ID 显示名
        self.assertFalse(by_u["wxid_noname"]["has_display_name"])
        self.assertFalse(by_u["wxid_noname"]["findable"])
        self.assertFalse(by_u["wxid_rawname"]["has_display_name"])
        self.assertFalse(by_u["wxid_rawname"]["findable"])
        self.assertFalse(by_u["1003@chatroom"]["has_display_name"])
        self.assertFalse(by_u["1003@chatroom"]["findable"])

        # 重名检测（好友与好友、好友与群跨类型）
        self.assertTrue(by_u["wxid_dup1"]["duplicate_name"])
        self.assertTrue(by_u["wxid_dup2"]["duplicate_name"])
        self.assertTrue(by_u["wxid_dup1"]["findable"])
        self.assertTrue(by_u["wxid_vip_friend"]["duplicate_name"])
        self.assertTrue(by_u["1002@chatroom"]["duplicate_name"])

        # 超过 100 条的第 120 条活跃会话依然可查
        self.assertTrue(by_u["wxid_bulk_119"]["in_session"])
        self.assertTrue(by_u["wxid_bulk_119"]["findable"])

        # 已删除/非好友不出现在列表中
        self.assertNotIn("wxid_deleted", by_u)
        self.assertNotIn("wxid_nonfriend", by_u)

    def test_get_contacts_session_db_missing_or_error_graceful(self):
        # 1) session.db 缺失：不影响有显示名的联系人通过原生搜索定位
        no_sess_db = FakeWeChatDB(self.db_dir, self.acc_a, omit_session_db=True)
        with mock.patch.object(contacts_mod, "get_db", return_value=no_sess_db):
            res = contacts_mod.get_contacts(self.acc_a)
            self.assertFalse(res["session_available"])
            self.assertGreater(res["findable_friend_count"], 0)
            self.assertGreater(res["findable_group_count"], 0)

        # 2) get_sessions 抛异常（例如无密钥或库损坏）
        err_db = FakeWeChatDB(self.db_dir, self.acc_a)
        with mock.patch.object(err_db, "get_sessions", side_effect=RuntimeError("数据库无可用密钥")):
            with mock.patch.object(contacts_mod, "get_db", return_value=err_db):
                res = contacts_mod.get_contacts(self.acc_a)
                self.assertFalse(res["session_available"])
                self.assertIn("数据库无可用密钥", res["session_error"])
                self.assertGreater(res["findable_friend_count"], 0)

    def test_get_contacts_live_uia_snapshot_fallback(self):
        # wxid_nosess 不在 session.db，但出现在实时 UIA 会话列表中
        res = contacts_mod.get_contacts(
            self.acc_a,
            live_sessions={"available": True, "usernames": ["wxid_nosess"], "names": []},
        )
        by_u = {x["username"]: x for x in res["friends"]}
        self.assertTrue(by_u["wxid_nosess"]["in_session"])
        self.assertTrue(by_u["wxid_nosess"]["findable"])

        # check_live_uia=True 调用 sender.get_live_session_snapshot()
        with mock.patch.object(
            sender_mod, "get_live_session_snapshot",
            return_value={"available": True, "usernames": {"1004@chatroom"}, "names": set()},
        ):
            res2 = contacts_mod.get_contacts(self.acc_a, check_live_uia=True)
            grp = next(g for g in res2["groups"] if g["username"] == "1004@chatroom")
            self.assertTrue(grp["findable"])

    def test_validate_contacts_all_five_error_codes_and_valid_cases(self):
        # 1) 有效目标（字符串 + 携带 username 的重名目标 + 群 + 不在会话列表但有显示名的隐藏好友）
        ok_res = contacts_mod.validate_contacts(
            self.acc_a,
            [
                "李四备注",
                {"name": "张三", "username": "wxid_dup2"},
                {"name": "产品讨论群", "username": "1001@chatroom", "kind": "group"},
                "隐藏好友",
            ],
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(len(ok_res["valid"]), 4)
        self.assertEqual(ok_res["valid"][1]["username"], "wxid_dup2")
        self.assertEqual(ok_res["invalid"], [])

        # 2) 混合 4 类无效错误码（原生搜索后不再因不在会话列表拒发）
        bad_res = contacts_mod.validate_contacts(
            self.acc_a,
            [
                "",
                "wxid_abc",
                "123@chatroom",
                "gh_xyz",
                {"name": "未命名联系人", "username": "wxid_noname"},
                "不存在的好友",
                {"name": "已删好友", "username": "wxid_deleted"},
                "张三",  # 重名未携带 username
                {"name": "李四备注", "username": "wxid_good1", "account": self.acc_b},
            ],
        )
        self.assertFalse(bad_res["ok"])
        codes = [it["code"] for it in bad_res["invalid"]]
        self.assertEqual(codes[0], "MISSING_DISPLAY_NAME")
        self.assertEqual(codes[1], "MISSING_DISPLAY_NAME")
        self.assertEqual(codes[2], "MISSING_DISPLAY_NAME")
        self.assertEqual(codes[3], "MISSING_DISPLAY_NAME")
        self.assertEqual(codes[4], "MISSING_DISPLAY_NAME")
        self.assertEqual(codes[5], "NOT_IN_CONTACT_DB")
        self.assertEqual(codes[6], "NOT_IN_CONTACT_DB")
        self.assertEqual(codes[7], "DUPLICATE_NAME_NO_USERNAME")
        self.assertEqual(codes[8], "WRONG_ACCOUNT")

        # 3) 选择非当前登录账号 -> WRONG_ACCOUNT
        wrong_acc = contacts_mod.validate_contacts(self.acc_b, [{"name": "账号B好友", "username": "wxid_b1"}])
        self.assertFalse(wrong_acc["ok"])
        self.assertEqual(wrong_acc["invalid"][0]["code"], "WRONG_ACCOUNT")

        # 4) 未知账号目录不崩溃 -> WRONG_ACCOUNT
        with mock.patch.object(contacts_mod, "get_db", side_effect=RuntimeError("no dir")):
            unk_res = contacts_mod.validate_contacts("nonexistent_acc_9999", ["李四备注"])
            self.assertFalse(unk_res["ok"])
            self.assertEqual(unk_res["invalid"][0]["code"], "WRONG_ACCOUNT")

    def test_zero_width_display_name_multiline_live_session_and_non_list_targets(self):
        # 1) 纯零宽字符与「零宽字符+wxid_」均视为无可用显示名
        self.assertFalse(contacts_mod._has_valid_display_name("\u200b\u200c\u200d\ufeff"))
        self.assertFalse(contacts_mod._has_valid_display_name("\u200bwxid_zw1"))
        self.assertTrue(contacts_mod._has_valid_display_name("\u200b李四备注"))

        zw_bad = contacts_mod.validate_contacts(
            self.acc_a,
            ["\u200b\u200c", "\u200bwxid_zw1"],
        )
        self.assertFalse(zw_bad["ok"])
        self.assertEqual(
            [x["code"] for x in zw_bad["invalid"]],
            ["MISSING_DISPLAY_NAME", "MISSING_DISPLAY_NAME"],
        )

        # 2) 非 list/tuple 的 targets 不得静默返回 ok=True
        for malformed in ("李四备注", "", {"name": "李四备注"}, {}, 123):
            res_bad = contacts_mod.validate_contacts(self.acc_a, malformed)
            self.assertFalse(res_bad["ok"], f"expected ok=False for {malformed!r}")
            self.assertEqual(res_bad["valid"], [])
            self.assertTrue(len(res_bad["invalid"]) >= 1)

        # 3) 多行显示名与普通 Name\n10:00 的实时 UIA 会话快照均能匹配
        c_rows_multi = [
            (1, "wxid_self_m", "我自己M", "", "", 1, 0),
            (2, "wxid_multi", "第一行\n第二行", "", "", 1, 0),
            (3, "wxid_normal", "普通好友", "", "", 1, 0),
        ]
        _create_account_dbs(self.db_dir, "wxid_self_m_3333", c_rows_multi, [], [], [])
        db_m = FakeWeChatDB(self.db_dir, "wxid_self_m_3333")
        with mock.patch.object(contacts_mod, "get_db", return_value=db_m), \
                mock.patch.object(
                    contacts_mod, "list_local_accounts",
                    return_value=[{"account": "wxid_self_m_3333", "wxid": "wxid_self_m", "is_current": True}],
                ):
            res_m = contacts_mod.get_contacts(
                "wxid_self_m_3333",
                live_sessions={
                    "available": True,
                    "usernames": [],
                    "items": [
                        {"name": "第一行\n第二行"},
                        {"name": "普通好友\n10:00"},
                    ],
                },
            )
            by_u = {x["username"]: x for x in res_m["friends"]}
            self.assertTrue(by_u["wxid_multi"]["in_session"])
            self.assertTrue(by_u["wxid_multi"]["findable"])
            self.assertTrue(by_u["wxid_normal"]["in_session"])
            self.assertTrue(by_u["wxid_normal"]["findable"])

        # get_live_session_snapshot 同样保留完整多行文本与首行
        it_multi = _FakeSessionItem("", "第一行\n第二行")
        it_norm = _FakeSessionItem("", "普通好友\n10:00")
        lst = _FakeSessionList([it_multi, it_norm])
        root = _FakeRoot(lst)
        with mock.patch.object(sender_mod, "init_com"), \
                mock.patch.object(sender_mod, "find_wechat_window", return_value=12345), \
                mock.patch.object(sender_mod.auto, "ControlFromHandle", return_value=root):
            snap = sender_mod.get_live_session_snapshot()
            self.assertTrue(snap["available"])
            self.assertIn("第一行\n第二行", snap["names"])
            self.assertIn("普通好友", snap["names"])


class _FakeRect:
    def __init__(self, left=10, top=10, right=200, bottom=38):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class _FakeSearchItem:
    ControlTypeName = "ListItemControl"

    def __init__(self, aid: str, name: str, on_click=None):
        self.AutomationId = aid
        self.Name = name
        self.clicked = 0
        self._on_click = on_click

    def Click(self):
        self.clicked += 1
        if self._on_click:
            self._on_click(self)


class _FakeSearchValuePattern:
    def __init__(self, box):
        self._box = box

    @property
    def Value(self):
        return self._box.query

    def SetValue(self, val: str):
        self._box.query = str(val or "")
        self._box.root.search_open = bool(self._box.query)
        self._box.set_history.append(self._box.query)


class _FakeSearchBox:
    ControlTypeName = "EditControl"
    AutomationId = "search_input"
    ClassName = "mmui::XValidatorTextEdit"
    Name = "搜索"

    def __init__(self, root, width: int = 180):
        self.root = root
        self.query = ""
        self.width = width
        self.focused = False
        self.set_history = []

    @property
    def BoundingRectangle(self):
        return _FakeRect(20, 14, 20 + self.width, 40)

    def Exists(self, _t=0.3):
        return self.width >= 1

    def Click(self):
        self.focused = True

    def GetValuePattern(self):
        return _FakeSearchValuePattern(self)


class _FakeSearchList:
    ControlTypeName = "ListControl"
    AutomationId = "search_list"

    def __init__(self, root, resolver):
        self.root = root
        self._resolver = resolver

    def Exists(self, _t=0.3):
        return bool(self.root.search_open and self.root.search_box.query)

    def GetChildren(self):
        if not self.Exists():
            return []
        return list(self._resolver(self.root.search_box.query))


class _FakeSessionItem:
    def __init__(self, aid: str, name: str):
        self.AutomationId = aid
        self.Name = name
        self.clicked = 0

    def Click(self):
        self.clicked += 1


class _FakeSessionList:
    def __init__(self, items):
        self._items = items

    def Exists(self, _t=0.3):
        return True

    def SetFocus(self):
        return None

    def GetChildren(self):
        return list(self._items)


class _FakeEdit:
    def __init__(self, name: str, cls: str = "mmui::ChatInputField"):
        self.Name = name
        self.ClassName = cls

    def Exists(self, _t=0.3):
        return True


class _FakeNull:
    def Exists(self, _t=0.3):
        return False


class _FakeRoot:
    def __init__(self, session_list=None, chat_name="", search_resolver=None, box_width: int = 180):
        self._session_list = session_list
        self.chat_name = chat_name
        self.search_open = False
        self.search_box = _FakeSearchBox(self, width=box_width)
        self._search_list = _FakeSearchList(self, search_resolver or (lambda _q: []))

    def ListControl(self, AutomationId="", **_kw):
        if AutomationId == "search_list":
            return self._search_list
        if AutomationId == "session_list":
            return self._session_list or _FakeNull()
        return _FakeNull()

    def EditControl(self, AutomationId="", ClassName="", Name="", **_kw):
        if (
            AutomationId in ("search_input", "search_field", "search_edit")
            or ClassName == "mmui::XValidatorTextEdit"
            or Name in ("搜索", "Search")
        ):
            return self.search_box
        if ClassName == "mmui::ChatInputField":
            return _FakeEdit(self.chat_name)
        return _FakeNull()

    def GroupControl(self, **_kw):
        return _FakeNull()

    def ButtonControl(self, **_kw):
        return _FakeNull()


class TestSenderOpenChatAndPlanner(unittest.TestCase):
    def _make_bare_engine(self, root=None):
        eng = sender_mod.SendEngine.__new__(sender_mod.SendEngine)
        eng.hwnd = 12345
        eng.root = root
        eng.last_open_error = None
        eng.last_open_reason = None
        eng.last_session_error = None
        eng._last_opened_username = None
        eng.should_stop = lambda: False
        eng.ensure_alive = lambda: True
        return eng

    def _run_sendkeys_for_root(self, root, sent_keys: list):
        def _fake_send_keys(keys, **_kw):
            sent_keys.append(keys)
            if "{Ctrl}f" in keys:
                root.search_box.width = 180
                root.search_box.focused = True
                root.search_open = True
            if "{Ctrl}a" in keys and "{BackSpace}" in keys:
                root.search_box.query = ""
            if "{Esc}" in keys:
                root.search_open = False
                root.search_box.query = ""
        return _fake_send_keys

    def test_null_root_guards_and_unfindable_open_chat(self):
        eng = self._make_bare_engine(root=None)
        self.assertIsNone(eng._session_list())
        self.assertIsNone(eng._search_list())
        self.assertIsNone(eng._input_field())
        self.assertIsNone(eng._send_button())
        self.assertIsNone(eng._search_box())

        ok, err = eng.open_chat("wxid_only_raw")
        self.assertFalse(ok)
        self.assertIn("没有可用显示名", err)

        ok_openim, err_openim = eng.open_chat("7881299@openim")
        self.assertFalse(ok_openim)
        self.assertIn("没有可用显示名", err_openim)

        ok_zw_id, err_zw_id = eng.open_chat("\u200bwxid_abc")
        self.assertFalse(ok_zw_id)
        self.assertIn("没有可用显示名", err_zw_id)

        ok_zw_empty, err_zw_empty = eng.open_chat("\u200b\ufeff")
        self.assertFalse(ok_zw_empty)
        self.assertIn("目标为空", err_zw_empty)

        ok2, err2 = eng.open_chat("不存在的群", timeout=0.2)
        self.assertFalse(ok2)
        self.assertTrue(len(err2) > 0)

        # 异常也不能向外抛
        eng.ensure_alive = mock.Mock(side_effect=RuntimeError("UIA 断开"))
        ok3, err3 = eng.open_chat("产品讨论群")
        self.assertFalse(ok3)
        self.assertIn("UIA 断开", err3)

    def test_native_search_duplicate_name_clicks_exact_search_item_and_switches_sequentially(self):
        net_item = _FakeSearchItem("search_network_item", "搜索网络结果 张三")
        it1 = _FakeSearchItem("search_item_wxid_dup1", "张三\n10:00", on_click=lambda _c: setattr(root, "chat_name", "张三"))
        it2 = _FakeSearchItem("search_item_wxid_dup2", "张三\n09:50", on_click=lambda _c: setattr(root, "chat_name", "张三"))
        root = _FakeRoot(search_resolver=lambda q: [it1, it2, net_item] if "张三" in q else [], chat_name="")
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            # 1) 指定 dup2 时必须点中 search_item_wxid_dup2，绝不点 it1 或网络项
            ok, err = eng.open_chat("张三", display="张三", username="wxid_dup2")
            self.assertTrue(ok, err)
            self.assertEqual(err, "")
            self.assertEqual(it1.clicked, 0)
            self.assertEqual(it2.clicked, 1)
            self.assertEqual(net_item.clicked, 0)
            self.assertEqual(eng._last_opened_username, "wxid_dup2")
            self.assertNotIn("{Home}", sent_keys)
            self.assertNotIn("{PageDown}", sent_keys)

            # 2) 连续给同名的 dup1 发送：虽然 current_chat_name() == "张三"，
            # 但 _last_opened_username != "wxid_dup1"，不能跳过切换
            self.assertFalse(eng._already_in_chat("张三", "张三", username="wxid_dup1"))
            ok2, err2 = eng.open_chat("张三", display="张三", username="wxid_dup1")
            self.assertTrue(ok2, err2)
            self.assertEqual(it1.clicked, 1)
            self.assertEqual(eng._last_opened_username, "wxid_dup1")

            # 3) 若指定了不存在的 dup3，即使列表里有同名 search_item_wxid_dup1/2 也绝不误点
            ok3, err3 = eng.open_chat("张三", display="张三", username="wxid_dup3", timeout=0.5)
            self.assertFalse(ok3)
            self.assertTrue(len(err3) > 0)
            self.assertEqual(it1.clicked, 1)
            self.assertEqual(it2.clicked, 1)
            self.assertEqual(net_item.clicked, 0)

            # 4) 若点击成功但聊天标题未切换过去（_verify_chat 失败），不得写入目标 username
            it2_bad = _FakeSearchItem("search_item_wxid_dup2", "张三\n09:50", on_click=lambda _c: setattr(root, "chat_name", "其他群"))
            root._search_list._resolver = lambda _q: [it2_bad]
            root.chat_name = ""
            ok4, err4 = eng.open_chat("张三", display="张三", username="wxid_dup2", timeout=0.5)
            self.assertFalse(ok4)
            self.assertEqual(err4, "search_header_mismatch")
            self.assertIsNone(eng._last_opened_username)

    def test_username_strict_rejects_empty_or_non_id_automation_id_homonym(self):
        it_no_aid = _FakeSearchItem("", "张三\n10:00", on_click=lambda _c: setattr(root, "chat_name", "张三"))
        it_other_aid = _FakeSearchItem("other_ctrl", "张三\n09:45", on_click=lambda _c: setattr(root, "chat_name", "张三"))
        it_b = _FakeSearchItem("search_item_wxid_b", "张三\n09:30", on_click=lambda _c: setattr(root, "chat_name", "张三"))
        root = _FakeRoot(search_resolver=lambda _q: [it_no_aid, it_other_aid, it_b], chat_name="")
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            # 1) 无 AutomationId 的同名行排在前面时，必须跳过它并点中 search_item_wxid_b
            ok, err = eng.open_chat("张三", display="张三", username="wxid_b")
            self.assertTrue(ok, err)
            self.assertEqual(err, "")
            self.assertEqual(it_no_aid.clicked, 0)
            self.assertEqual(it_other_aid.clicked, 0)
            self.assertEqual(it_b.clicked, 1)

            # 2) 指定不存在的 wxid_nonexistent 时，绝不回退点无 AutomationId 的同名行
            root.chat_name = ""
            ok2, err2 = eng.open_chat("张三", display="张三", username="wxid_nonexistent", timeout=0.5)
            self.assertFalse(ok2)
            self.assertEqual(err2, "search_not_found")
            self.assertEqual(it_no_aid.clicked, 0)
            self.assertEqual(it_other_aid.clicked, 0)
            self.assertEqual(it_b.clicked, 1)

    def test_progressive_search_keys_and_symbol_emoji_fallback_avoids_homonym(self):
        keys = sender_mod.search_keys("╰‿╯山西☜☞陕西-物流信息群")
        self.assertLessEqual(len(keys), 5)
        self.assertEqual(keys[0], "╰‿╯山西☜☞陕西-物流信息群")
        self.assertIn("山西 陕西-物流信息群", keys)
        self.assertIn("物流信息群", keys)

        it_wrong = _FakeSearchItem("search_item_wrong@chatroom", "山西旅游群\n10:00", on_click=lambda _c: setattr(root, "chat_name", "山西旅游群"))
        it_right = _FakeSearchItem("search_item_right@chatroom", "╰‿╯山西☜☞陕西-物流信息群\n09:30", on_click=lambda _c: setattr(root, "chat_name", "╰‿╯山西☜☞陕西-物流信息群"))
        net_item = _FakeSearchItem("search_network_item", "搜索网络结果")

        def resolver(q: str):
            # 模拟完整符号名和空格核心都只出「搜索网络结果」，仅缩短关键词「物流信息群」/「山西」命中本地群
            if q in ("╰‿╯山西☜☞陕西-物流信息群", "山西 陕西-物流信息群"):
                return [net_item]
            if q in ("物流信息群", "山西"):
                return [it_wrong, it_right, net_item]
            return []

        root = _FakeRoot(search_resolver=resolver, chat_name="")
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            ok, err = eng.open_chat("╰‿╯山西☜☞陕西-物流信息群")
            self.assertTrue(ok, err)
            self.assertEqual(it_wrong.clicked, 0)
            self.assertEqual(it_right.clicked, 1)
            self.assertEqual(net_item.clicked, 0)

    def test_member_count_suffix_stripping_and_literal_count_protection(self):
        it_test = _FakeSearchItem("search_item_g_test@chatroom", "测试\n10:00", on_click=lambda _c: setattr(root, "chat_name", "测试 (3)按住鼠标 语音输入"))
        root = _FakeRoot(search_resolver=lambda q: [it_test] if "测试" in q else [], chat_name="")
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            ok, err = eng.open_chat("测试")
            self.assertTrue(ok, err)
            self.assertEqual(it_test.clicked, 1)
            # 测试 (4) 也能被 _already_in_chat 识别
            root.chat_name = "测试 (4)"
            self.assertTrue(eng._already_in_chat("测试", None))

            # 目标本身字面带 (1) 时，不能与 (2) 误匹配
            self.assertEqual(sender_mod._titles_match("测试群(2)", ["测试群(1)"]), 0)
            self.assertEqual(sender_mod._titles_match("测试群(1)", ["测试群(1)"]), 3)

    def test_network_only_cleans_search_ui_with_ctrl_a_backspace_and_esc(self):
        net_item = _FakeSearchItem("search_network_item", "搜索网络结果 未知群")
        root = _FakeRoot(search_resolver=lambda _q: [net_item], chat_name="")
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            ok, err = eng.open_chat("未知群", timeout=0.5)
            self.assertFalse(ok)
            self.assertEqual(err, "search_network_only")
            self.assertEqual(net_item.clicked, 0)
            self.assertEqual(root.search_box.query, "")
            self.assertFalse(root.search_open)
            self.assertTrue(any("{Ctrl}a{BackSpace}" in k for k in sent_keys))
            self.assertIn("{Esc}", sent_keys)

    def test_narrow_collapsed_search_recovers_via_ctrl_f(self):
        it_target = _FakeSearchItem("search_item_narrow@chatroom", "窄屏测试群\n10:00", on_click=lambda _c: setattr(root, "chat_name", "窄屏测试群 (3)"))
        root = _FakeRoot(search_resolver=lambda q: [it_target] if "窄屏测试群" in q else [], chat_name="", box_width=0)
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            ok, err = eng.open_chat("窄屏测试群")
            self.assertTrue(ok, err)
            self.assertIn("{Ctrl}f", sent_keys)
            self.assertEqual(it_target.clicked, 1)

    def test_send_to_passes_username_and_myhistory_unpacks_tuple(self):
        eng = self._make_bare_engine(root=None)
        with mock.patch.object(eng, "open_chat", return_value=(False, "search_not_found")) as m_open:
            res = eng.send_to("wxid_dup2", "你好", display="张三", username="wxid_dup2")
            m_open.assert_called_once_with("wxid_dup2", display="张三", username="wxid_dup2")
            self.assertFalse(res["ok"])
            self.assertIn("search_not_found", res["error"])

        # myhistory._ui_one 必须能解包 (False, reason)，不能把非空 tuple 误判成 True
        fake_eng = mock.Mock()
        fake_eng.open_chat.return_value = (False, "未找到该群")
        fake_eng.last_open_error = "未找到该群"
        with mock.patch.object(myhistory_mod, "wechat_windows", return_value=[]):
            out = myhistory_mod._ui_one(fake_eng, "不存在群", [], 1, ".", ".")
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"], "未找到该群")

    def test_planner_preserves_duplicate_usernames_in_assignments_and_campaign(self):
        entries = [
            {"name": "张三", "username": "wxid_dup1", "kind": "friend"},
            {"name": "张三", "username": "wxid_dup2", "kind": "friend"},
        ]
        plan = planner_mod.build_plan(["消息A", "消息B"], entries, seed_date="2026-11-30")
        pair_usernames = {p["username"] for p in plan["assignments"][0]["pairs"]}
        self.assertEqual(pair_usernames, {"wxid_dup1", "wxid_dup2"})

        class _StubCampaign:
            def compose(self, _d):
                return "主文案内容"

            def hook(self, _d):
                return "钩子内容"

            def to_dict(self):
                return {}

        day = dt.date(2026, 11, 30)
        now = dt.datetime(2026, 11, 30, 8, 0, 0)
        cplan = planner_mod.build_campaign_plan(
            entries,
            _StubCampaign(),
            day=day,
            start_at="20:00",
            interval_min=5.0,
            interval_max=5.0,
            hook_delay_min=30.0,
            hook_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
            now=now,
        )
        main_usernames = [e["username"] for e in cplan["events"] if e["kind"] == "main"]
        hook_usernames = [e["username"] for e in cplan["events"] if e["kind"] == "hook"]
        self.assertEqual(main_usernames, ["wxid_dup1", "wxid_dup2"])
        self.assertEqual(hook_usernames, ["wxid_dup1", "wxid_dup2"])

    def test_display_name_aid_matches_and_pinned_prefix_without_scrolling(self):
        # 微信 4.2.x 实测：aid 为 search_item_<显示名>，而非 search_item_<@chatroom/wxid_>
        it_other = _FakeSearchItem("", "普通群\n10:00", on_click=lambda _c: setattr(root, "chat_name", "普通群"))
        it_pinned = _FakeSearchItem("", "置顶\n文件传输助手\n09:40", on_click=lambda _c: setattr(root, "chat_name", "文件传输助手"))
        it_grp = _FakeSearchItem("search_item_测试群5", "测试群5\n09:50", on_click=lambda _c: setattr(root, "chat_name", "测试群5"))
        root = _FakeRoot(
            search_resolver=lambda q: [it_other, it_pinned] if "文件" in q else ([it_grp] if "测试群5" in q else []),
            chat_name="",
        )
        eng = self._make_bare_engine(root=root)
        sent_keys = []

        with mock.patch.object(sender_mod.auto, "SendKeys", side_effect=self._run_sendkeys_for_root(root, sent_keys)), \
             mock.patch.object(sender_mod.time, "sleep"):
            ok, err = eng.open_chat("文件传输助手", display="文件传输助手", username="filehelper")
            self.assertTrue(ok, err)
            self.assertEqual(it_other.clicked, 0)
            self.assertEqual(it_pinned.clicked, 1)

            ok2, err2 = eng.open_chat("测试群5", display="测试群5", username="55213456789@chatroom")
            self.assertTrue(ok2, err2)
            self.assertEqual(it_grp.clicked, 1)
            self.assertNotIn("{Home}", sent_keys)
            self.assertNotIn("{PageDown}", sent_keys)


if __name__ == "__main__":
    unittest.main()
