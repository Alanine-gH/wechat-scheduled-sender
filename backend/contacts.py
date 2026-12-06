# -*- coding: utf-8 -*-
"""账号与联系人枚举：自动发现本机所有微信账号，并列出该账号下的群聊与好友。

关键实现要点（均经实测确认）：
- 群聊**自己查** chat_room / chatroom_member / contact（见 list_groups）。
  为什么不走第三方库的 ``db.get_groups()``：它内部用
  ``WHERE room_id IN (…)``（占位符数 = 群数）和 ``WHERE id IN (…)``
  （占位符数 = **全部群成员总数**）。成员总数一旦超过 SQLite 参数上限
  （老版本 999 / 新版 32766），直接报 ``too many SQL variables``，
  界面表现就是「读取失败：too many SQL variables」。
  测试机 29 个群约 1.3 万成员没触发；用户机器群多、成员多就炸了。
- 好友用 ``db._contact_conn()`` 直接查 contact.db，**必须带 local_type=1**
  （仅按 username 后缀过滤会混入系统号/公众号）。
- 群与好友靠 local_type（2=群 / 3=好友成员）+ username 后缀双信号区分，两者零冲突。
  （注意：群里能看到但没加好友的人 local_type=3；真实好友是 local_type=1，
  与微信「通讯录」界面一致 —— 见下方 _FRIEND_SQL 的注释。）
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import wxdir

# 好友查询：微信「通讯录」里的真实好友 = local_type=1，排除群/公众号/企微/自己。
#
# 实测依据（务必保留这段说明，避免后人再踩坑）：
#   * local_type=3 是「群成员」——从群里能看到但**没有加好友**的人。本机 8089 行里
#     有 8088 行同时出现在 chatroom_member 表中。把这些列成好友是错的。
#   * 真实好友在 local_type=1：big / s_big / 齐点 / 收粮人的财税课 / 晚风叙旧 都在这里，
#     与微信「通讯录」界面显示的分组「联系人 8」一一对应。
#   * 需要再排除：自己的账号、以及只在会话里出现但不在通讯录的系统通知号
#     （fmessage 朋友推荐消息、medianote 语音记事本）。
_FRIEND_SQL = """
SELECT username, nick_name, remark, alias
FROM contact
WHERE local_type = 1
  AND username IS NOT NULL AND username != ''
  AND username NOT LIKE '%@chatroom'
  AND username NOT LIKE '%@openim'
  AND username NOT LIKE 'gh_%'
  AND delete_flag = 0
"""

# 不出现在通讯录的系统通知号（会话类，不是好友）
_SYSTEM_ACCOUNTS = {
    "fmessage",           # 朋友推荐消息
    "medianote",          # 语音记事本
    "notifymessage",      # 服务通知
    "qqmail", "qqsafe", "floatbottle", "newsapp",
    "masssend", "voipnotify", "voipinvitemsg", "lockmicromsg",
    "brandsessionholder", "brandservicesessionholder",
    "opencustomerservicemsg", "tmessage", "qmessage", "weapp",
    "xwechat", "weclaw",
}

_lock = threading.Lock()
_db_cache: Dict[Any, Any] = {}
_binding_master_keys: Dict[str, str] = {}

# SQLite 参数上限：老版本 999，3.32+ 是 32766。按 900 分批，两头都安全。
_CHUNK = 900


def _query_in(conn: sqlite3.Connection, sql: str, ids: Iterable[int]) -> list:
    """分批执行 ``… WHERE id IN (%s)`` 查询。

    ids 数量再多也不会触发 ``too many SQL variables``。
    sql 里必须正好有一个 ``%s`` 占位符用来填 ``?,?…``。
    """
    out: list = []
    ids = list(ids)
    for i in range(0, len(ids), _CHUNK):
        part = ids[i:i + _CHUNK]
        if not part:
            continue
        ph = ",".join("?" * len(part))
        out.extend(conn.execute(sql % ph, tuple(part)).fetchall())
    return out


def _enumerate_groups(conn: sqlite3.Connection, with_members: bool = False) -> List[Dict[str, Any]]:
    """枚举全部群聊。conn 是已解密的 contact.db 连接（row_factory=Row）。

    设计：
    - 成员**计数**用 GROUP BY，一次查询拿所有群的成员数，完全不碰 IN；
    - 成员**详情**（只有 with_members=True 才查）先拉全量 room_id/member_id
      映射（无 IN），再对去重后的成员 id 按 900 一批分片查 contact。
    这样群再多、成员再多都不会撞参数上限。
    """
    rooms = conn.execute("SELECT id, username, owner FROM chat_room").fetchall()
    room_meta: Dict[str, Tuple[str, str]] = {}
    for r in conn.execute(
        "SELECT username, nick_name, remark FROM contact "
        "WHERE username LIKE '%@chatroom'"
    ).fetchall():
        room_meta[r["username"]] = (r["nick_name"] or "", r["remark"] or "")
    counts = {
        int(r["room_id"]): int(r["n"])
        for r in conn.execute(
            "SELECT room_id, COUNT(*) AS n FROM chatroom_member GROUP BY room_id")
    }

    members_by_room: Dict[int, List[Dict[str, Any]]] = {}
    if with_members:
        all_members = conn.execute(
            "SELECT room_id, member_id FROM chatroom_member").fetchall()
        by_room: Dict[int, List[int]] = {}
        for m in all_members:
            by_room.setdefault(int(m["room_id"]), []).append(int(m["member_id"]))
        contact = {
            int(r["id"]): r
            for r in _query_in(
                conn,
                "SELECT id, username, nick_name, remark FROM contact "
                "WHERE id IN (%s)",
                sorted({int(m["member_id"]) for m in all_members}),
            )
        }
        room_owner = {int(r["id"]): (r["owner"] or "") for r in rooms}
        for rid, ids in by_room.items():
            owner = room_owner.get(rid, "")
            lst: List[Dict[str, Any]] = []
            for mid in ids:
                c = contact.get(mid)
                if c is None:
                    continue
                lst.append({
                    "username": c["username"],
                    "nick_name": c["nick_name"],
                    "remark": c["remark"],
                    "is_owner": c["username"] == owner,
                })
            members_by_room[rid] = lst

    out: List[Dict[str, Any]] = []
    for room in rooms:
        rid = int(room["id"])
        uname = room["username"] or ""
        nick, remark = room_meta.get(uname, ("", ""))
        disp = remark.strip() or nick.strip() or uname
        item: Dict[str, Any] = {
            "kind": "group",
            "username": uname,
            "name": disp,
            "nick_name": nick,
            "remark": remark,
            "owner": room["owner"],
            # 没要详情时用 GROUP BY 的真实成员数；要详情时以能对上 contact 的为准，
            # 与旧实现（只数查得到资料的成员）保持一致。
            "member_count": counts.get(rid, 0) if not with_members else len(
                members_by_room.get(rid) or []),
        }
        if with_members:
            item["members"] = members_by_room.get(rid) or []
        out.append(item)
    out.sort(key=lambda x: (-(x.get("member_count") or 0), x.get("name") or ""))
    return out


def _import_wechatauto():
    try:
        from wechatauto import WeChatDB, list_accounts  # noqa: WPS433
        return WeChatDB, list_accounts
    except Exception as exc:  # pragma: no cover
        msg = str(exc)
        if "DLL load failed" in msg:
            # win32ui.pyd 依赖 mfc140u.dll（pywin32 wheel 不随带，包内也无副本），
            # 目标机没装 VC++ 2015-2022 运行库时就是这条错。给可操作的指引，
            # 不要再指向不存在的 install.bat。
            raise RuntimeError(
                "微信绑定依赖加载失败（缺 mfc140u.dll）：请在目标电脑安装 VC++ "
                "2015-2022 x64 运行库（https://aka.ms/vs/17/release/vc_redist.x64.exe）"
                "后重启本程序。原始错误: %s" % exc
            )
        raise RuntimeError(
            "缺少依赖 wechatauto-replica，请安装到打包所用 Python（vendor\\python）。"
            "原始错误: %s" % exc
        )


def _resolve_db_dir() -> Optional[str]:
    """定位微信数据目录。

    用自己的 wxdir（手动指定 > 库的自动探测 > 全盘常见目录扫描），
    因为库自带的探测在「微信文件改到别的盘 / 绿色版 / 中文目录名」的机器上
    找不到，用户看到的就是「读不到登录的微信」。
    """
    manual = ""
    try:
        import settings as _settings_mod       # 延迟导入，避免模块级循环依赖
        import userdata as _userdata_mod
        data_dir = _userdata_mod.sub(_userdata_mod.DIR_DATA)
        manual = str(_settings_mod.get(data_dir, "wechat_db_dir") or "")
    except Exception:
        manual = ""
    db_dir, _source = wxdir.resolve(manual)
    return db_dir


def _account_db_files(account_dir: str) -> List[Tuple[str, str, int]]:
    """收集账号目录下的 SQLCipher .db 文件，优先 contact.db 与 session.db。"""
    base = os.path.join(account_dir, "db_storage")
    if not os.path.isdir(base):
        return []
    files: List[Tuple[str, str, int]] = []
    for root, _, names in os.walk(base):
        try:
            rel_dir = os.path.normcase(os.path.relpath(root, base))
        except Exception:
            rel_dir = ""
        if rel_dir.startswith("migrate"):
            continue
        for name in names:
            if not name.endswith(".db") or name.endswith("-wal") or name.endswith("-shm"):
                continue
            path = os.path.join(root, name)
            try:
                sz = os.path.getsize(path)
            except OSError:
                sz = 0
            rel = os.path.relpath(path, base)
            files.append((rel, path, sz))

    def _prio(item: Tuple[str, str, int]) -> Tuple[int, str]:
        b = os.path.basename(item[0]).lower()
        if b == "contact.db":
            return (0, item[0])
        if b == "session.db":
            return (1, item[0])
        return (2, item[0])

    files.sort(key=_prio)
    return files


def _read_page1(path: str, page_sz: int = 4096) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            data = f.read(page_sz)
        return data if len(data) >= page_sz else None
    except OSError:
        return None


_BINDINGS_TTL = 20.0            # 秒；窗口开关/登录登出在 20s 内收敛足够快
_BINDINGS_LOCK = threading.Lock()
_BINDINGS_CACHE: Dict[str, Any] = {"key": None, "at": 0.0, "value": None}
_BINDINGS_INFLIGHT: Dict[str, "threading.Event"] = {}
_BINDINGS_INFLIGHT_VAL: Dict[str, List[Dict[str, Any]]] = {}


def bind_wechat_instances(
    db_dir: Optional[str] = None,
    windows: Optional[List[Dict[str, Any]]] = None,
    restore: bool = True,
    refresh: bool = False,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """把所有在线微信窗口（hwnd, pid）密码学绑定到对应的本地账号。

    绑定顺序（完全不依赖 .db mtime）：
      1. 优先尝试 ``extract_master_key_from_cfg(pid)``，用 PBKDF2 + SQLCipher4 页1 HMAC
         在本地账号目录的 ``db_storage/*.db`` 上验证（优先 contact.db / session.db）。
      2. 若 cfg 返回 None 或在全账号库上 HMAC 均失败（如微信 4.1.13+），回退到按 PID
         独立执行 ``WeChatDB._collect_key_candidates(pid, fresh_seen)``，逐个候选密钥
         用 ``_verify_enc_key`` 对每个本地账号做密码学打分。
      3. 同一 PID 多窗口复用同一次探测结果；不同 PID 冲突时优先匹配度高者并分配
         次优未占用账号（若无次优则保持 unbound）。

    探测是 CPU 密集操作（256k 次 PBKDF2 × 每账号多页 × 每 PID）。双账号
    并发 start 时两个执行线程会**同时**进来，各自全量探测把 CPU 打满、
    两个都要等 7s+；所以带在途去重：第二个线程等第一个算完直接取结果。
    显式传 ``windows``（测试/诊断）或 ``refresh=True``/``force_refresh=True`` 时绕过缓存与去重。
    """
    if windows is None:
        import sender as _sender_mod
        wins = _sender_mod.find_wechat_windows(
            restore=restore,
            include_iconic=not restore,
        )
    else:
        wins = list(windows)

    if not wins:
        return []

    force = bool(refresh or force_refresh)
    resolved_dir = db_dir or _resolve_db_dir()

    try:
        import wechatauto.db as _wxdb  # noqa: WPS433
    except Exception:
        _wxdb = None
    extract_cfg_fn = getattr(_wxdb, "extract_master_key_from_cfg", None) if _wxdb is not None else None

    # 唯一 PID 列表
    unique_pids: List[int] = []
    for w in wins:
        pid = int(w.get("pid") or 0)
        if pid > 0 and pid not in unique_pids:
            unique_pids.append(pid)

    # 轻指纹：预取每个 PID 的 (master_hex, cfg_wxid) 纳入 cache_key。
    # 这样同 PID/hwnd 在 20s 内扫码登录、登出或切换账号时，cache_key 立即变化，
    # 不会命中旧账号缓存；账号未变时则直接命中 20s 缓存，避免重跑 256k PBKDF2。
    prefetched_cfg: Dict[int, Any] = {}
    cfg_fp: List[Tuple[int, str, str]] = []
    if windows is None and callable(extract_cfg_fn):
        for pid in unique_pids:
            try:
                cfg_val = extract_cfg_fn(pid)
            except Exception:
                cfg_val = None
            prefetched_cfg[pid] = cfg_val
            if cfg_val and isinstance(cfg_val, (tuple, list)) and len(cfg_val) >= 1 and cfg_val[0]:
                mh = str(cfg_val[0]).strip()
                cw = str((cfg_val[2] if len(cfg_val) >= 3 else "") or "").strip()
                cfg_fp.append((pid, mh, cw))
            else:
                cfg_fp.append((pid, "", ""))

    # ---- TTL 缓存 + 在途去重（仅 windows=None 的全量探测路径）--------
    cache_key = json.dumps({
        "db_dir": resolved_dir or "",
        "wins": sorted((int(w.get("hwnd") or 0), int(w.get("pid") or 0), str(w.get("title") or ""))
                       for w in wins),
        "cfg": cfg_fp,
    }, ensure_ascii=False)
    inflight_registered = False
    inflight_ev: Optional[threading.Event] = None
    if windows is None and not force:
        while True:
            with _BINDINGS_LOCK:
                if (_BINDINGS_CACHE["key"] == cache_key
                        and _BINDINGS_CACHE["value"] is not None
                        and time.time() - _BINDINGS_CACHE["at"] < _BINDINGS_TTL):
                    return [dict(x) for x in _BINDINGS_CACHE["value"]]
                ev = _BINDINGS_INFLIGHT.get(cache_key)
                if ev is None:
                    # 第一个到达者负责探测
                    _BINDINGS_INFLIGHT_VAL.pop(cache_key, None)
                    inflight_ev = threading.Event()
                    _BINDINGS_INFLIGHT[cache_key] = inflight_ev
                    inflight_registered = True
                    break
            # 后来者等第一个算完
            waited_ok = ev.wait(timeout=30.0)
            with _BINDINGS_LOCK:
                val_entry = _BINDINGS_INFLIGHT_VAL.get(cache_key)
                if val_entry is not None:
                    ts, cached_items = val_entry
                    if time.time() - ts < _BINDINGS_TTL:
                        return [dict(x) for x in cached_items]
                    _BINDINGS_INFLIGHT_VAL.pop(cache_key, None)
                if not waited_ok and _BINDINGS_INFLIGHT.get(cache_key) is ev:
                    _BINDINGS_INFLIGHT.pop(cache_key, None)
        # 走到这里 = 本线程负责探测（_BINDINGS_INFLIGHT 已登记）

    def _publish_and_return(items: List[Dict[str, Any]]):
        """发布结果并唤醒等待线程；未全部绑定的结果不进 20s 持久化缓存。"""
        nonlocal inflight_registered, inflight_ev
        if windows is None:
            now_ts = time.time()
            all_bound = bool(items) and all(bool(x.get("bound")) for x in items)
            with _BINDINGS_LOCK:
                if all_bound:
                    _BINDINGS_CACHE["key"] = cache_key
                    _BINDINGS_CACHE["at"] = now_ts
                    _BINDINGS_CACHE["value"] = [dict(x) for x in items]
                else:
                    if _BINDINGS_CACHE.get("key") == cache_key:
                        _BINDINGS_CACHE["key"] = None
                        _BINDINGS_CACHE["at"] = 0.0
                        _BINDINGS_CACHE["value"] = None
                _BINDINGS_INFLIGHT_VAL[cache_key] = (now_ts, [dict(x) for x in items])
                ev0 = _BINDINGS_INFLIGHT.pop(cache_key, None)
            if ev0 is not None:
                ev0.set()
            inflight_registered = False
            inflight_ev = None
        return items

    try:
        if not resolved_dir or not os.path.isdir(resolved_dir):
            return _publish_and_return([
                {
                    "hwnd": int(w["hwnd"]),
                    "pid": int(w.get("pid") or 0),
                    "title": str(w.get("title") or ""),
                    "account": None,
                    "wxid": None,
                    "nickname": "",
                    "bind_source": "none",
                    "bound": False,
                }
                for w in wins
            ])

        if _wxdb is None:
            return _publish_and_return([
                {
                    "hwnd": int(w["hwnd"]),
                    "pid": int(w.get("pid") or 0),
                    "title": str(w.get("title") or ""),
                    "account": None,
                    "wxid": None,
                    "nickname": "",
                    "bind_source": "none",
                    "bound": False,
                }
                for w in wins
            ])

        WeChatDB = _wxdb.WeChatDB
        page_sz = int(getattr(_wxdb, "PAGE_SZ", 4096))
        kdf_iter = int(getattr(WeChatDB, "KDF_ITER", 256000))
        verify_enc = _wxdb._verify_enc_key
        pbkdf2_fn = _wxdb._pbkdf2
        find_dirs_fn = getattr(_wxdb, "_find_account_dirs", None)

        acct_dirs = find_dirs_fn(resolved_dir) if callable(find_dirs_fn) else wxdir.account_dirs(resolved_dir)
        accounts_meta: List[Dict[str, Any]] = []
        all_db_files: List[Tuple[str, str, int]] = []
        for acct_dir in (acct_dirs or []):
            acct = os.path.basename(acct_dir)
            acct_wxid = re.sub(r"_\w{4}$", "", acct)
            db_files = _account_db_files(acct_dir)
            if not db_files:
                continue
            all_db_files.extend(db_files)
            pages: List[Tuple[str, bytes]] = []
            for rel, path, _sz in db_files:
                p1 = _read_page1(path, page_sz)
                if p1 is not None:
                    pages.append((rel, p1))
                if len(pages) >= 3:
                    break
            if pages:
                accounts_meta.append({
                    "account": acct,
                    "wxid": acct_wxid,
                    "pages": pages,
                })

        if not accounts_meta:
            return _publish_and_return([
                {
                    "hwnd": int(w["hwnd"]),
                    "pid": int(w.get("pid") or 0),
                    "title": str(w.get("title") or ""),
                    "account": None,
                    "wxid": None,
                    "nickname": "",
                    "bind_source": "none",
                    "bound": False,
                }
                for w in wins
            ])

        # 对每个唯一 PID 只探测一次，记录所有通过 HMAC 的候选账号列表
        pid_candidates: Dict[int, List[Dict[str, Any]]] = {pid: [] for pid in unique_pids}

        for pid in unique_pids:
            matches: List[Dict[str, Any]] = []

            # 路径 A：extract_master_key_from_cfg(pid) + PBKDF2 + 页1 HMAC 验证
            if callable(extract_cfg_fn):
                if pid in prefetched_cfg:
                    cfg = prefetched_cfg[pid]
                else:
                    try:
                        cfg = extract_cfg_fn(pid)
                    except Exception:
                        cfg = None
                if cfg and isinstance(cfg, (tuple, list)) and len(cfg) >= 1 and cfg[0]:
                    master_hex = str(cfg[0]).strip()
                    cfg_wxid = str((cfg[2] if len(cfg) >= 3 else "") or "").strip()
                    try:
                        master = bytes.fromhex(master_hex)
                    except ValueError:
                        master = b""
                    if len(master) == 32:
                        for am in accounts_meta:
                            ok_count = 0
                            for _rel, p1 in am["pages"]:
                                try:
                                    derived = pbkdf2_fn(master, p1[:16], kdf_iter)
                                    if verify_enc(derived, p1):
                                        ok_count += 1
                                except Exception:
                                    continue
                            if ok_count > 0:
                                wxid_hit = 1 if (cfg_wxid and cfg_wxid == am["wxid"]) else 0
                                matches.append({
                                    "account": am["account"],
                                    "wxid": am["wxid"] or cfg_wxid,
                                    "bind_source": "cfg_master_key",
                                    "master_key": master_hex,
                                    "ok_count": ok_count,
                                    "wxid_hit": wxid_hit,
                                })

            # 路径 B：cfg 返回 None 或全库校验失败时，回退至单 PID 的 Config.Cipher 内存扫描
            if not matches and hasattr(WeChatDB, "_collect_key_candidates"):
                try:
                    probe = WeChatDB.__new__(WeChatDB)
                    probe.KDF_ITER = kdf_iter
                    probe._db_files = list(all_db_files)
                    fresh_seen: set = set()
                    cands = probe._collect_key_candidates(pid, fresh_seen) or set()
                except Exception:
                    cands = set()
                if cands:
                    for am in accounts_meta:
                        ok_count = 0
                        for _rel, p1 in am["pages"]:
                            matched_db = False
                            for item in cands:
                                if not isinstance(item, (tuple, list)) or len(item) < 1:
                                    continue
                                cand = item[0]
                                salt = item[1] if len(item) > 1 else None
                                try:
                                    if verify_enc(cand, p1):
                                        matched_db = True
                                        break
                                    if salt and verify_enc(cand, p1, salt=salt):
                                        matched_db = True
                                        break
                                except Exception:
                                    continue
                            if matched_db:
                                ok_count += 1
                        if ok_count > 0:
                            matches.append({
                                "account": am["account"],
                                "wxid": am["wxid"],
                                "bind_source": "cipher_scan",
                                "master_key": "",
                                "ok_count": ok_count,
                                "wxid_hit": 0,
                            })

            matches.sort(
                key=lambda m: (-m["ok_count"], -m["wxid_hit"], m["account"])
            )
            pid_candidates[pid] = matches

        # 跨不同 PID 去重冲突解决：高分 PID 优先认领账号
        pid_order = sorted(
            [pid for pid in unique_pids if pid_candidates.get(pid)],
            key=lambda p: (
                -pid_candidates[p][0]["ok_count"],
                -pid_candidates[p][0]["wxid_hit"],
                p,
            ),
        )
        claimed_accounts: Set[str] = set()
        pid_binding: Dict[int, Dict[str, Any]] = {}
        norm_dir = os.path.normcase(os.path.abspath(resolved_dir))
        for pid in pid_order:
            chosen = None
            for m in pid_candidates[pid]:
                if m["account"] not in claimed_accounts:
                    chosen = m
                    break
            if chosen is not None:
                claimed_accounts.add(chosen["account"])
                pid_binding[pid] = chosen
                if chosen.get("master_key"):
                    with _lock:
                        prev_mk = _binding_master_keys.get(chosen["account"])
                        _binding_master_keys[chosen["account"]] = chosen["master_key"]
                        if prev_mk != chosen["master_key"]:
                            _db_cache.pop((norm_dir, chosen["account"]), None)

        # 昵称补充（每个已绑定账号最多查一次，失败不阻断绑定）
        nick_cache: Dict[str, str] = {}
        for pid, chosen in pid_binding.items():
            acct = chosen["account"]
            if acct in nick_cache:
                continue
            nick = ""
            try:
                db = get_db(acct, db_dir=resolved_dir)
                info = db.get_self_info() or {}
                nick = str(info.get("nick_name") or info.get("remark") or "").strip()
            except Exception:
                nick = ""
            nick_cache[acct] = nick

        results: List[Dict[str, Any]] = []
        for w in wins:
            hwnd = int(w["hwnd"])
            pid = int(w.get("pid") or 0)
            title = str(w.get("title") or "")
            chosen = pid_binding.get(pid)
            if chosen:
                acct = chosen["account"]
                results.append({
                    "hwnd": hwnd,
                    "pid": pid,
                    "title": title,
                    "account": acct,
                    "wxid": chosen["wxid"],
                    "nickname": nick_cache.get(acct, ""),
                    "bind_source": chosen["bind_source"],
                    "bound": True,
                })
            else:
                results.append({
                    "hwnd": hwnd,
                    "pid": pid,
                    "title": title,
                    "account": None,
                    "wxid": None,
                    "nickname": "",
                    "bind_source": "none",
                    "bound": False,
                })
        if windows is None:
            return _publish_and_return(results)
        return results
    finally:
        if inflight_registered:
            with _BINDINGS_LOCK:
                if _BINDINGS_INFLIGHT.get(cache_key) is inflight_ev:
                    _BINDINGS_INFLIGHT.pop(cache_key, None)
                _BINDINGS_INFLIGHT_VAL.pop(cache_key, None)
            if inflight_ev is not None:
                inflight_ev.set()


def list_local_accounts(db_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """枚举本机所有存在数据目录的微信账号，并按进程密码学绑定标记全部在线实例。

    返回每项：account(目录名) / wxid / path / last_activity / is_current /
    hwnd / pid / active_instances
    """
    _, list_accounts = _import_wechatauto()
    resolved_dir = db_dir or _resolve_db_dir()
    # 把定位到的目录传给库，避免它自己再猜一次（它猜不到的那批机器正是问题所在）
    raw = list_accounts(db_dir=resolved_dir) if resolved_dir else list_accounts()

    bindings: List[Dict[str, Any]] = []
    if resolved_dir:
        try:
            bindings = bind_wechat_instances(db_dir=resolved_dir, restore=False)
        except Exception:
            bindings = []

    active_by_account: Dict[str, List[Dict[str, Any]]] = {}
    for b in bindings:
        acct = b.get("account")
        if b.get("bound") and acct:
            active_by_account.setdefault(acct, []).append(b)

    out: List[Dict[str, Any]] = []
    for item in raw:
        acct = item.get("account")
        matched = list(active_by_account.get(acct, [])) if acct else []
        out.append({
            "account": acct,
            "wxid": item.get("wxid"),
            "path": item.get("path"),
            "last_activity": item.get("last_activity"),
            "is_current": bool(matched),
            "hwnd": matched[0]["hwnd"] if matched else None,
            "pid": matched[0]["pid"] if matched else None,
            "active_instances": matched,
        })
    return out


def get_db(account: Optional[str] = None, db_dir: Optional[str] = None):
    """取得（并缓存）某账号的 WeChatDB 实例。"""
    WeChatDB, _ = _import_wechatauto()
    resolved_dir = db_dir or _resolve_db_dir()
    if not resolved_dir:
        raise RuntimeError(
            "未找到微信数据目录。请在「设置 → 微信连接」里手动指定微信文件目录"
            "（微信里：设置 → 文件管理 可以看到实际路径）")

    target_account = (account or "").strip() or None
    if target_account is None:
        try:
            bindings = bind_wechat_instances(db_dir=resolved_dir, restore=False)
            for b in bindings:
                if b.get("bound") and b.get("account"):
                    target_account = b["account"]
                    break
        except Exception:
            target_account = None

    norm_dir = os.path.normcase(os.path.abspath(resolved_dir))
    cache_key = (norm_dir, target_account or "__current__")
    with _lock:
        if cache_key in _db_cache:
            return _db_cache[cache_key]
        mk = _binding_master_keys.get(target_account) if target_account else None
        if target_account:
            if mk:
                try:
                    db = WeChatDB(db_dir=resolved_dir, account=target_account, master_key=mk)
                except TypeError:
                    db = WeChatDB(db_dir=resolved_dir, account=target_account)
            else:
                db = WeChatDB(db_dir=resolved_dir, account=target_account)
            if getattr(db, "account", None) != target_account:
                raise RuntimeError(
                    "无法打开账号 %s 的数据库（密钥不匹配或未登录，实际返回 %s）"
                    % (target_account, getattr(db, "account", None))
                )
        else:
            db = WeChatDB(db_dir=resolved_dir)
        if not getattr(db, "unkeyed", None):
            _db_cache[cache_key] = db
        return db


def clear_cache() -> None:
    with _lock:
        _db_cache.clear()
        _binding_master_keys.clear()
    with _BINDINGS_LOCK:
        _BINDINGS_CACHE["key"] = None
        _BINDINGS_CACHE["at"] = 0.0
        _BINDINGS_CACHE["value"] = None
        _BINDINGS_INFLIGHT_VAL.clear()
    try:
        wxdir.clear_cache()
    except Exception:
        pass


def list_groups(account: Optional[str] = None, with_members: bool = False) -> List[Dict[str, Any]]:
    """列出该账号的全部群聊（读 chat_room 表，含很久没说话的群）。

    实现走 ``_enumerate_groups``，不用第三方库的 ``get_groups()``，
    原因见模块头部说明（成员总数超 SQLite 参数上限会炸）。
    """
    db = get_db(account)
    conn = db._contact_conn()
    if conn is None:
        raise RuntimeError("无法打开 contact.db，请确认微信已登录且密钥可获取")
    try:
        return _enumerate_groups(conn, with_members=with_members)
    finally:
        conn.close()


def list_friends(account: Optional[str] = None, limit: int = 0) -> List[Dict[str, Any]]:
    """列出该账号的全部好友（local_type=1，已排除群/公众号/企微/系统号）。"""
    db = get_db(account)
    conn = db._contact_conn()
    if conn is None:
        raise RuntimeError("无法打开 contact.db，请确认微信已登录且密钥可获取")
    try:
        rows = conn.execute(_FRIEND_SQL).fetchall()
    finally:
        conn.close()

    out: List[Dict[str, Any]] = []
    seen = set()
    # 自己的账号不列入好友
    try:
        self_wxid = (getattr(db, "wxid", "") or "").strip()
    except Exception:
        self_wxid = ""
    if not self_wxid:
        try:
            self_wxid = (db.get_self_info() or {}).get("username", "") or ""
        except Exception:
            self_wxid = ""

    for r in rows:
        username = (r["username"] or "").strip()
        if not username or username in seen:
            continue
        low = username.lower()
        if low in _SYSTEM_ACCOUNTS:
            continue
        if self_wxid and username == self_wxid:
            continue
        seen.add(username)
        name = (r["remark"] or "").strip() or (r["nick_name"] or "").strip() or username
        out.append({
            "kind": "friend",
            "username": username,
            "name": name,
            "nick_name": r["nick_name"] or "",
            "remark": r["remark"] or "",
            "alias": r["alias"] or "",
        })
    out.sort(key=lambda x: x["name"])
    if limit and limit > 0:
        return out[:limit]
    return out


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")


def _has_valid_display_name(name: Optional[str]) -> bool:
    """判断显示名是否可用于微信 UIA 会话列表定位。

    微信发送不能用原始 wxid_ / gh_ / @chatroom / @openim 定位（只能用显示名或
    配合 session_item_<username> 的显示名校验），因此无显示名或仅原始 ID 视为不可定位。
    先剥离零宽不可见字符，避免纯零宽字符或「零宽字符+wxid_」逃逸校验。
    """
    s = _ZERO_WIDTH_RE.sub("", name or "").strip()
    if not s:
        return False
    if s.startswith(("wxid_", "gh_")):
        return False
    if s.endswith(("@chatroom", "@openim")):
        return False
    return True


def _normalize_live_sessions(live_sessions: Any) -> Tuple[Set[str], Set[str], bool]:
    """把外部传入或实时采集的会话快照归一化为 (usernames, names, available)。"""
    usernames: Set[str] = set()
    names: Set[str] = set()
    available = False
    if live_sessions is None:
        return usernames, names, False

    def _add_live_name(val: Any) -> None:
        raw = str(val or "").strip()
        if not raw:
            return
        names.add(raw)
        first = raw.split("\n")[0].strip()
        if first:
            names.add(first)

    if isinstance(live_sessions, dict):
        available = bool(live_sessions.get("available", True))
        for u in (live_sessions.get("usernames") or []):
            s = str(u or "").strip()
            if s.startswith("session_item_"):
                s = s[len("session_item_"):].strip()
            if s:
                usernames.add(s)
        for n in (live_sessions.get("names") or []):
            _add_live_name(n)
        for it in (live_sessions.get("items") or []):
            if isinstance(it, dict):
                u = str(it.get("username") or it.get("aid") or "").strip()
                if u.startswith("session_item_"):
                    u = u[len("session_item_"):].strip()
                if u:
                    usernames.add(u)
                _add_live_name(it.get("name"))
        return usernames, names, available

    if isinstance(live_sessions, (list, tuple, set)):
        available = True
        for it in live_sessions:
            if isinstance(it, dict):
                u = str(it.get("username") or it.get("aid") or "").strip()
                if u.startswith("session_item_"):
                    u = u[len("session_item_"):].strip()
                if u:
                    usernames.add(u)
                _add_live_name(it.get("name"))
            else:
                s = str(it or "").strip()
                if s.startswith("session_item_"):
                    usernames.add(s[len("session_item_"):].strip())
                elif s.startswith(("wxid_", "gh_")) or s.endswith(("@chatroom", "@openim")):
                    usernames.add(s)
                elif s:
                    _add_live_name(s)
        return usernames, names, available

    return usernames, names, False


def _get_session_lookup(
    db: Any,
    check_live_uia: bool = False,
    live_sessions: Any = None,
    hwnd: Optional[int] = None,
) -> Tuple[Set[str], Set[str], Set[str], bool, str]:
    """读取 session.db 活跃会话集合与可选实时 UIA 会话快照。

    返回 ``(db_usernames, live_usernames, live_names, session_available, session_error)``。
    当 session.db 缺失、无密钥或损坏时优雅降级，不抛异常中断联系人读取。
    """
    db_usernames: Set[str] = set()
    session_available = False
    session_error = ""

    has_session_file = True
    if hasattr(db, "_db_files"):
        db_files = getattr(db, "_db_files") or []
        has_session_file = any(
            os.path.basename(str(p)) == "session.db"
            for _, p, _ in db_files
        )
        if not has_session_file:
            session_available = False
            session_error = "未找到 session.db"

    if has_session_file and hasattr(db, "get_sessions"):
        try:
            rows = db.get_sessions(limit=10000)
            session_available = True
            for r in (rows or []):
                if isinstance(r, dict):
                    u = (r.get("username") or "").strip()
                    if u:
                        db_usernames.add(u)
        except Exception as exc:
            session_available = False
            session_error = str(exc) or "session.db 读取失败"
    elif has_session_file:
        session_available = False
        session_error = "当前数据库实例不支持 get_sessions"

    live_usernames: Set[str] = set()
    live_names: Set[str] = set()
    if live_sessions is not None:
        live_usernames, live_names, _ = _normalize_live_sessions(live_sessions)
    elif check_live_uia:
        try:
            import sender as _sender_mod  # 延迟导入，避免模块加载顺序耦合
            snap = (
                _sender_mod.get_live_session_snapshot(hwnd=hwnd)
                if hwnd
                else _sender_mod.get_live_session_snapshot()
            )
            live_usernames, live_names, _ = _normalize_live_sessions(snap)
        except Exception:
            pass

    return db_usernames, live_usernames, live_names, session_available, session_error


def get_contacts(
    account: Optional[str] = None,
    check_live_uia: bool = False,
    live_sessions: Any = None,
) -> Dict[str, Any]:
    """一次性返回该账号的群聊 + 好友，并附带可查性（findability）元数据。"""
    groups = list_groups(account)
    friends = list_friends(account)
    db = get_db(account)
    try:
        self_info = db.get_self_info()
    except Exception:
        self_info = {}

    # 所选账号是否就是当前已登录窗口对应的账号之一（支持双微信多实例同时在线）
    selected = getattr(db, "account", account)
    current = None
    is_current = False
    bound_hwnd: Optional[int] = None
    try:
        accs = list_local_accounts()
        active_accs = [a for a in (accs or []) if a.get("is_current") and a.get("account")]
        active_names = {a["account"] for a in active_accs}
        is_current = bool(selected and selected in active_names)
        if is_current:
            current = selected
            for a in active_accs:
                if a.get("account") == selected and a.get("hwnd"):
                    bound_hwnd = int(a["hwnd"])
                    break
        elif active_accs:
            current = active_accs[0].get("account")
    except Exception:
        pass

    db_usernames, live_usernames, live_names, session_available, session_error = (
        _get_session_lookup(
            db,
            check_live_uia=check_live_uia,
            live_sessions=live_sessions,
            hwnd=bound_hwnd,
        )
    )

    # 跨群聊与好友统一统计重名（微信会话列表混排群和好友，同名都会冲突）
    name_counts: Dict[str, int] = {}
    for item in groups + friends:
        disp = (item.get("name") or "").strip()
        if _has_valid_display_name(disp):
            name_counts[disp] = name_counts.get(disp, 0) + 1

    for item in groups + friends:
        disp = (item.get("name") or "").strip()
        uname = (item.get("username") or "").strip()
        has_dn = _has_valid_display_name(disp)
        dup = bool(has_dn and name_counts.get(disp, 0) > 1)
        in_db_sess = bool(uname and uname in db_usernames)
        in_live_sess = bool(
            (uname and uname in live_usernames)
            or (not dup and has_dn and disp in live_names)
        )
        in_sess = bool(in_db_sess or in_live_sess)
        findable = bool(has_dn and in_sess)
        if findable:
            reason = ""
        elif not has_dn:
            reason = "缺少可用显示名（仅原始ID或为空）"
        elif not session_available and session_error:
            reason = "不在当前会话列表中（session.db 不可用：%s）" % session_error
        else:
            reason = "不在当前微信会话列表中（请先在微信里打开一次该聊天或置顶）"

        item["has_display_name"] = has_dn
        item["in_session"] = in_sess
        item["duplicate_name"] = dup
        item["findable"] = findable
        item["findable_reason"] = reason

    return {
        "account": selected,
        "current_account": current,
        "is_current_login": is_current,
        "self": self_info,
        "groups": groups,
        "friends": friends,
        "group_count": len(groups),
        "friend_count": len(friends),
        "session_available": session_available,
        "session_error": session_error,
        "session_count": len(db_usernames),
        "findable_group_count": sum(1 for g in groups if g.get("findable")),
        "findable_friend_count": sum(1 for f in friends if f.get("findable")),
    }


def validate_contacts(
    account: Optional[str],
    targets: Any,
    check_live_uia: bool = False,
    live_sessions: Any = None,
) -> Dict[str, Any]:
    """预检目标列表在指定账号下的可查性与唯一性。

    返回 ``{ok, valid, invalid, summary}``，其中 ``invalid`` 每项含
    ``{target, username, reason, code}``，错误码覆盖：
      - ``WRONG_ACCOUNT``
      - ``MISSING_DISPLAY_NAME``
      - ``NOT_IN_CONTACT_DB``
      - ``DUPLICATE_NAME_NO_USERNAME``
      - ``NOT_IN_SESSION_LIST``
    """
    if targets is not None and not isinstance(targets, (list, tuple)):
        if isinstance(targets, dict):
            bad_label = str(targets.get("name") or targets.get("target") or "").strip()
            bad_user = str(targets.get("username") or "").strip()
        else:
            bad_label = str(targets).strip()
            bad_user = ""
        err_msg = "targets 参数格式错误，必须是目标列表（list）"
        return {
            "ok": False,
            "valid": [],
            "invalid": [{
                "target": bad_label or "(格式错误)",
                "username": bad_user,
                "reason": err_msg,
                "code": "INVALID_TARGETS_TYPE",
            }],
            "summary": err_msg,
        }

    raw_list = list(targets or [])
    normalized: List[Tuple[str, str, str, str]] = []
    for t in raw_list:
        if isinstance(t, dict):
            raw_name = str(t.get("name") or t.get("target") or "").strip()
            raw_username = str(t.get("username") or "").strip()
            raw_kind = str(t.get("kind") or "").strip()
            raw_acc = str(t.get("account") or "").strip()
        elif isinstance(t, str):
            raw_name = t.strip()
            raw_username = ""
            raw_kind = ""
            raw_acc = ""
        else:
            raw_name = str(t or "").strip()
            raw_username = ""
            raw_kind = ""
            raw_acc = ""
        normalized.append((raw_name, raw_username, raw_kind, raw_acc))

    if not normalized:
        return {"ok": True, "valid": [], "invalid": [], "summary": "共 0 个目标"}

    try:
        data = get_contacts(
            account or None,
            check_live_uia=check_live_uia,
            live_sessions=live_sessions,
        )
    except Exception as exc:
        err_code = "NOT_IN_CONTACT_DB"
        err_reason = "无法读取账号通讯录：%s" % exc
        if account:
            try:
                accs = list_local_accounts()
                acc_names = {a.get("account") for a in (accs or []) if a.get("account")}
                active_names = {
                    a.get("account")
                    for a in (accs or [])
                    if a.get("is_current") and a.get("account")
                }
                if acc_names and account not in acc_names:
                    err_code = "WRONG_ACCOUNT"
                    err_reason = "未找到账号「%s」的数据目录" % account
                elif active_names and account not in active_names:
                    err_code = "WRONG_ACCOUNT"
                    err_reason = "所选账号（%s）未登录当前微信窗口" % account
            except Exception:
                pass
        invalid_out = [
            {
                "target": raw_name or raw_username,
                "username": raw_username,
                "reason": err_reason,
                "code": err_code,
            }
            for raw_name, raw_username, _, _ in normalized
        ]
        return {
            "ok": False,
            "valid": [],
            "invalid": invalid_out,
            "summary": "%d 个目标不可发送：%s（%s）"
            % (len(invalid_out), invalid_out[0]["target"] or "(空)", err_reason),
        }

    selected_acc = (data.get("account") or account or "").strip()
    current_acc = (data.get("current_account") or "").strip()
    is_current = bool(data.get("is_current_login", False))

    all_items = list(data.get("groups") or []) + list(data.get("friends") or [])
    by_username: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    by_alt: Dict[str, List[Dict[str, Any]]] = {}

    for item in all_items:
        u = (item.get("username") or "").strip()
        if u:
            by_username[u] = item
        nm = (item.get("name") or "").strip()
        if nm:
            by_name.setdefault(nm, []).append(item)
        for alt_key in ("remark", "nick_name"):
            alt_val = (item.get(alt_key) or "").strip()
            if alt_val and alt_val != nm:
                lst = by_alt.setdefault(alt_val, [])
                if item not in lst:
                    lst.append(item)

    valid: List[Dict[str, Any]] = []
    invalid: List[Dict[str, Any]] = []

    def _reject(target_label: str, uname: str, code: str, reason: str) -> None:
        invalid.append({
            "target": target_label,
            "username": uname,
            "reason": reason,
            "code": code,
        })

    for raw_name, raw_username, _raw_kind, raw_acc in normalized:
        label = raw_name or raw_username

        # 1) 账号校验
        if raw_acc and selected_acc and raw_acc != selected_acc:
            _reject(
                label, raw_username, "WRONG_ACCOUNT",
                "目标所属账号（%s）与当前选择账号（%s）不一致" % (raw_acc, selected_acc),
            )
            continue
        if current_acc and not is_current:
            _reject(
                label, raw_username, "WRONG_ACCOUNT",
                "所选账号（%s）不是当前登录的微信账号（当前：%s）"
                % (selected_acc or account or "未知", current_acc),
            )
            continue

        # 2) 输入级显示名校验（空串或仅原始 wxid_/gh_/@chatroom/@openim）
        if not _has_valid_display_name(raw_name):
            _reject(
                label, raw_username, "MISSING_DISPLAY_NAME",
                "目标缺少可用显示名（不能为空或仅原始微信ID）",
            )
            continue

        # 3) 通讯录存在性与重名歧义校验
        matched: Optional[Dict[str, Any]] = None
        if raw_username:
            matched = by_username.get(raw_username)
            if matched is None:
                _reject(
                    label, raw_username, "NOT_IN_CONTACT_DB",
                    "通讯录中未找到 username=%s 的联系人或群聊" % raw_username,
                )
                continue
        else:
            matches = by_name.get(raw_name) or by_alt.get(raw_name) or []
            if len(matches) == 0:
                _reject(
                    label, "", "NOT_IN_CONTACT_DB",
                    "通讯录中未找到「%s」" % raw_name,
                )
                continue
            if len(matches) > 1:
                _reject(
                    label, "", "DUPLICATE_NAME_NO_USERNAME",
                    "存在 %d 个同名联系人「%s」，请从列表选择具体联系人以携带 username"
                    % (len(matches), raw_name),
                )
                continue
            matched = matches[0]

        # 4) 数据库记录显示名校验
        if not matched.get("has_display_name"):
            _reject(
                label, matched.get("username") or raw_username, "MISSING_DISPLAY_NAME",
                matched.get("findable_reason") or "联系人缺少可用显示名",
            )
            continue

        # 5) 会话列表可定位校验
        if not matched.get("in_session"):
            _reject(
                label, matched.get("username") or raw_username, "NOT_IN_SESSION_LIST",
                matched.get("findable_reason") or "不在当前微信会话列表中",
            )
            continue

        valid.append({
            "name": matched["name"],
            "username": matched["username"],
            "kind": matched.get("kind") or "",
            "nick_name": matched.get("nick_name") or "",
            "remark": matched.get("remark") or "",
            "input_name": raw_name,
            "input_username": raw_username,
            "duplicate_name": bool(matched.get("duplicate_name")),
            "in_session": True,
            "has_display_name": True,
            "findable": True,
        })

    ok = len(invalid) == 0
    if ok:
        summary = "共 %d 个目标，全部可定位" % len(valid)
    else:
        first = invalid[0]
        summary = "%d 个目标不可发送：%s（%s）" % (
            len(invalid), first["target"] or "(空)", first["reason"]
        )

    return {
        "ok": ok,
        "valid": valid,
        "invalid": invalid,
        "summary": summary,
    }
