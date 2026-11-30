# -*- coding: utf-8 -*-
"""Synthetic SQLCipher4-encrypted WeChat 4.x database fixtures for E2E tests.

Matches ``wechatauto.db.WeChatDB`` byte-for-byte:
- PAGE_SZ = 4096
- RESERVE_SZ = 80 (16B IV + 64B HMAC-SHA512)
- PBKDF2-HMAC-SHA512 (256,000 iterations) from 32-byte master key + 16-byte DB salt
- AES-256-CBC per-page encryption + HMAC-SHA512 with mac_salt = salt ^ 0x3A (2 iters)
"""
from __future__ import annotations

import hashlib
import hmac as hmac_mod
import os
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE_SZ = 4096
RESERVE_SZ = 80
KDF_ITER = 256000

_DB_APPEND_LOCK = threading.Lock()
# Cache (master_hex, salt) -> (enc_key, mac_key) to avoid repeating 256k PBKDF2 on fast appends.
_KEY_DERIVE_CACHE: Dict[Tuple[str, bytes], Tuple[bytes, bytes]] = {}


def derive_sqlcipher4_keys(master_hex: str, salt: bytes) -> Tuple[bytes, bytes]:
    """Derive (enc_key_32b, mac_key_32b) from 64-char master_hex and 16-byte DB salt."""
    if len(salt) != 16:
        raise ValueError("salt must be 16 bytes")
    cache_key = (master_hex.lower(), salt)
    cached = _KEY_DERIVE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    master = bytes.fromhex(master_hex)
    if len(master) != 32:
        raise ValueError("master_hex must decode to 32 bytes")
    enc_key = hashlib.pbkdf2_hmac("sha512", master, salt, KDF_ITER, dklen=32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
    _KEY_DERIVE_CACHE[cache_key] = (enc_key, mac_key)
    return enc_key, mac_key


def _aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(data) + enc.finalize()


def create_reserved_sqlite(db_path: str) -> sqlite3.Connection:
    """Create a fresh SQLite DB with page_size=4096 and reserve_bytes=80."""
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    if os.path.exists(db_path):
        os.remove(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA page_size=4096")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()

    with open(db_path, "r+b") as f:
        hdr = bytearray(f.read(PAGE_SZ))
        if len(hdr) != PAGE_SZ:
            raise RuntimeError(f"Expected 4096-byte initial page, got {len(hdr)}")
        hdr[20] = RESERVE_SZ
        # Page 1 B-tree header starts at byte 100; offset +5..+7 is cell content start.
        hdr[105:107] = (PAGE_SZ - RESERVE_SZ).to_bytes(2, "big")
        f.seek(0)
        f.write(hdr)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=DELETE")
    return conn


def encrypt_sqlite_sqlcipher4(
    src_sqlite_path: str,
    dst_db_path: str,
    master_hex: str,
    salt: Optional[bytes] = None,
) -> bytes:
    """Encrypt a plain SQLite DB (with reserve_bytes=80) into SQLCipher4 format.

    Returns the 16-byte salt used for page 1.
    """
    if salt is None:
        salt = os.urandom(16)
    enc_key, mac_key = derive_sqlcipher4_keys(master_hex, salt)

    with open(src_sqlite_path, "rb") as f:
        raw = f.read()
    if len(raw) % PAGE_SZ != 0:
        raise ValueError(f"Source SQLite size {len(raw)} not multiple of {PAGE_SZ}")
    pages = len(raw) // PAGE_SZ

    os.makedirs(os.path.dirname(os.path.abspath(dst_db_path)), exist_ok=True)
    tmp_out = f"{dst_db_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_out, "wb") as fout:
        for idx in range(pages):
            pgno = idx + 1
            plain_page = raw[idx * PAGE_SZ : (idx + 1) * PAGE_SZ]
            iv = os.urandom(16)
            if pgno == 1:
                body = plain_page[16 : PAGE_SZ - RESERVE_SZ]
                cipher_body = _aes_cbc_encrypt(enc_key, iv, body)
                hmac_data = cipher_body + iv
                hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
                hm.update(struct.pack("<I", 1))
                mac = hm.digest()
                fout.write(salt + cipher_body + iv + mac)
            else:
                body = plain_page[: PAGE_SZ - RESERVE_SZ]
                cipher_body = _aes_cbc_encrypt(enc_key, iv, body)
                hmac_data = cipher_body + iv
                hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
                hm.update(struct.pack("<I", pgno))
                mac = hm.digest()
                fout.write(cipher_body + iv + mac)

    for attempt in range(10):
        try:
            os.replace(tmp_out, dst_db_path)
            break
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.03)
    return salt


def msg_table_name(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def build_mock_account_dbs(
    wxdir_root: str,
    account: str,
    wxid: str,
    nickname: str,
    master_key_hex: str,
    groups: Optional[List[Dict[str, Any]]] = None,
    friends: Optional[List[Dict[str, Any]]] = None,
    sessions: Optional[List[Dict[str, Any]]] = None,
    initial_messages: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    mtime: Optional[float] = None,
) -> Dict[str, Any]:
    """Create synthetic encrypted contact.db, session.db, and message/message_0.db.

    Shadow plain sqlite files are stored with `.sqlite` suffix (never `.db`)
    so ``WeChatDB._collect_db_files()`` ignores them while ``append_encrypted_message``
    can atomically add messages and re-encrypt ``message_0.db`` in <5ms.
    """
    groups = list(groups or [])
    friends = list(friends or [])
    sessions = list(sessions or [])
    initial_messages = dict(initial_messages or {})

    acc_dir = os.path.join(wxdir_root, account)
    storage = os.path.join(acc_dir, "db_storage")
    msg_dir = os.path.join(storage, "message")
    os.makedirs(msg_dir, exist_ok=True)

    # 1) contact.db
    plain_contact = os.path.join(storage, "._plain_contact.sqlite")
    conn = create_reserved_sqlite(plain_contact)
    try:
        conn.executescript(
            """
            CREATE TABLE contact (
                id INTEGER PRIMARY KEY,
                username TEXT,
                nick_name TEXT,
                remark TEXT,
                alias TEXT,
                local_type INTEGER DEFAULT 1,
                delete_flag INTEGER DEFAULT 0
            );
            CREATE TABLE chat_room (
                id INTEGER PRIMARY KEY,
                username TEXT,
                owner TEXT
            );
            CREATE TABLE chatroom_member (
                room_id INTEGER,
                member_id INTEGER
            );
            """
        )
        cid = 1
        # Self record
        conn.execute(
            "INSERT INTO contact(id, username, nick_name, remark, alias, local_type, delete_flag) "
            "VALUES (?, ?, ?, '', '', 1, 0)",
            (cid, wxid, nickname),
        )
        cid += 1

        member_id_map: Dict[str, int] = {}
        for f in friends:
            uname = f["username"]
            conn.execute(
                "INSERT INTO contact(id, username, nick_name, remark, alias, local_type, delete_flag) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    uname,
                    f.get("nick_name", ""),
                    f.get("remark", ""),
                    f.get("alias", ""),
                    int(f.get("local_type", 1)),
                    int(f.get("delete_flag", 0)),
                ),
            )
            member_id_map[uname] = cid
            cid += 1

        # Add filler non-friend members so member_count works accurately
        for idx, g in enumerate(groups, start=1):
            guname = g["username"]
            conn.execute(
                "INSERT INTO contact(id, username, nick_name, remark, alias, local_type, delete_flag) "
                "VALUES (?, ?, ?, ?, '', 2, 0)",
                (cid, guname, g.get("nick_name", ""), g.get("remark", "")),
            )
            cid += 1
            conn.execute(
                "INSERT INTO chat_room(id, username, owner) VALUES (?, ?, ?)",
                (idx, guname, g.get("owner", wxid)),
            )
            mcount = int(g.get("member_count", 3))
            # Ensure member rows exist
            for m_i in range(max(0, mcount)):
                dummy_u = f"wxid_member_{idx}_{m_i}"
                if dummy_u not in member_id_map:
                    conn.execute(
                        "INSERT INTO contact(id, username, nick_name, remark, alias, local_type, delete_flag) "
                        "VALUES (?, ?, ?, '', '', 3, 0)",
                        (cid, dummy_u, f"群成员{m_i}"),
                    )
                    member_id_map[dummy_u] = cid
                    cid += 1
                conn.execute(
                    "INSERT INTO chatroom_member(room_id, member_id) VALUES (?, ?)",
                    (idx, member_id_map[dummy_u]),
                )
        conn.commit()
    finally:
        conn.close()

    contact_db = os.path.join(storage, "contact.db")
    contact_salt = encrypt_sqlite_sqlcipher4(plain_contact, contact_db, master_key_hex)

    # 2) session.db
    plain_session = os.path.join(storage, "._plain_session.sqlite")
    conn = create_reserved_sqlite(plain_session)
    try:
        conn.execute(
            """
            CREATE TABLE SessionTable (
                username TEXT PRIMARY KEY,
                unread_count INTEGER DEFAULT 0,
                summary TEXT DEFAULT '',
                last_timestamp INTEGER DEFAULT 0,
                sort_timestamp INTEGER DEFAULT 0,
                last_msg_sender TEXT DEFAULT '',
                last_sender_display_name TEXT DEFAULT '',
                is_hidden INTEGER DEFAULT 0
            )
            """
        )
        base_ts = int(time.time())
        for i, s in enumerate(sessions):
            ts = int(s.get("sort_timestamp") or (base_ts - i * 10))
            conn.execute(
                "INSERT OR REPLACE INTO SessionTable("
                "username, unread_count, summary, last_timestamp, sort_timestamp, "
                "last_msg_sender, last_sender_display_name, is_hidden) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    s["username"],
                    int(s.get("unread_count", 0)),
                    s.get("summary", ""),
                    int(s.get("last_timestamp", ts)),
                    ts,
                    s.get("last_msg_sender", wxid),
                    s.get("last_sender_display_name", nickname),
                    int(s.get("is_hidden", 0)),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    session_db = os.path.join(storage, "session.db")
    session_salt = encrypt_sqlite_sqlcipher4(plain_session, session_db, master_key_hex)

    # 3) message/message_0.db
    plain_msg = os.path.join(msg_dir, "._plain_message_0.sqlite")
    conn = create_reserved_sqlite(plain_msg)
    try:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(user_name) VALUES (?)", (wxid,))
        all_conv_users = {
            *(g["username"] for g in groups),
            *(f["username"] for f in friends),
            *(s["username"] for s in sessions),
            *initial_messages.keys(),
        }
        for uname in sorted(all_conv_users):
            if uname != wxid:
                conn.execute("INSERT INTO Name2Id(user_name) VALUES (?)", (uname,))
            tbl = msg_table_name(uname)
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {tbl} (
                    local_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    local_type INTEGER,
                    real_sender_id INTEGER,
                    create_time INTEGER,
                    message_content BLOB,
                    source TEXT DEFAULT '',
                    packed_info_data BLOB DEFAULT X'',
                    compress_content BLOB DEFAULT X'',
                    server_id INTEGER DEFAULT 0,
                    sort_seq INTEGER
                )
                """
            )
            for idx_m, m in enumerate(initial_messages.get(uname, []), start=1):
                ct = int(m.get("create_time", time.time()))
                seq = int(m.get("sort_seq", ct * 1000 + idx_m))
                content = m.get("content", "")
                if isinstance(content, str):
                    content = content.encode("utf-8")
                conn.execute(
                    f"INSERT INTO {tbl}(local_type, real_sender_id, create_time, message_content, server_id, sort_seq) "
                    f"VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        int(m.get("local_type", 1)),
                        int(m.get("real_sender_id", 1)),
                        ct,
                        content,
                        int(m.get("server_id", seq)),
                        seq,
                    ),
                )
        conn.commit()
    finally:
        conn.close()

    msg_db = os.path.join(msg_dir, "message_0.db")
    msg_salt = encrypt_sqlite_sqlcipher4(plain_msg, msg_db, master_key_hex)

    # Save salt metadata in a non-.db json sidecar so append_encrypted_message reuses salt cleanly
    meta_path = os.path.join(msg_dir, "._fixture_meta.json")
    import json

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "account": account,
                "wxid": wxid,
                "master_key_hex": master_key_hex,
                "msg_salt_hex": msg_salt.hex(),
                "contact_salt_hex": contact_salt.hex(),
                "session_salt_hex": session_salt.hex(),
            },
            f,
        )

    if mtime is not None:
        for p in (contact_db, session_db, msg_db):
            os.utime(p, (mtime, mtime))

    return {
        "account": account,
        "wxid": wxid,
        "account_dir": acc_dir,
        "contact_db": contact_db,
        "session_db": session_db,
        "message_db": msg_db,
    }


def append_encrypted_message(
    wxdir_root: str,
    account: str,
    username: str,
    content: Any,
    local_type: int = 1,
    sender_username: Optional[str] = None,
) -> int:
    """Atomically append a message into an account's encrypted message_0.db.

    Reuses the DB's original salt (cached PBKDF2 key) so ``WeChatDB`` detects the
    mtime/size change and decrypts immediately with its existing key.
    """
    import json

    msg_dir = os.path.join(wxdir_root, account, "db_storage", "message")
    plain_msg = os.path.join(msg_dir, "._plain_message_0.sqlite")
    msg_db = os.path.join(msg_dir, "message_0.db")
    meta_path = os.path.join(msg_dir, "._fixture_meta.json")

    with _DB_APPEND_LOCK:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        master_key_hex = meta["master_key_hex"]
        salt = bytes.fromhex(meta["msg_salt_hex"])
        prev_stat = os.stat(msg_db)

        conn = sqlite3.connect(plain_msg)
        try:
            tbl = msg_table_name(username)
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {tbl} (
                    local_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    local_type INTEGER,
                    real_sender_id INTEGER,
                    create_time INTEGER,
                    message_content BLOB,
                    source TEXT DEFAULT '',
                    packed_info_data BLOB DEFAULT X'',
                    compress_content BLOB DEFAULT X'',
                    server_id INTEGER DEFAULT 0,
                    sort_seq INTEGER
                )
                """
            )
            sender_id = 1
            if sender_username:
                row = conn.execute(
                    "SELECT rowid FROM Name2Id WHERE user_name=? LIMIT 1",
                    (sender_username,),
                ).fetchone()
                if row:
                    sender_id = int(row[0])
                else:
                    cur = conn.execute(
                        "INSERT INTO Name2Id(user_name) VALUES (?)",
                        (sender_username,),
                    )
                    sender_id = int(cur.lastrowid)

            now = int(time.time())
            max_row = conn.execute(f"SELECT COALESCE(MAX(sort_seq), 0) FROM {tbl}").fetchone()
            seq = max(now * 1000, int(max_row[0]) + 1)
            payload = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            cur = conn.execute(
                f"INSERT INTO {tbl}(local_type, real_sender_id, create_time, message_content, server_id, sort_seq) "
                f"VALUES (?, ?, ?, ?, ?, ?)",
                (int(local_type), sender_id, now, payload, seq, seq),
            )
            local_id = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

        encrypt_sqlite_sqlcipher4(plain_msg, msg_db, master_key_hex, salt=salt)
        # Guarantee mtime strictly advances so WeChatDB .stamp invalidates even within same filesystem tick
        new_mtime = max(time.time(), prev_stat.st_mtime + 0.05)
        os.utime(msg_db, (new_mtime, new_mtime))
        return local_id
