# -*- coding: utf-8 -*-
"""Unified E2E test harness: isolated server lifecycle, browser helpers, and DB/trace assertions."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from . import REPO_ROOT, VENDOR_PYTHON, wx_fixtures
from .cdp_client import CdpPage, HeadlessBrowser

MASTER_KEY_A = "11" * 32
MASTER_KEY_B = "22" * 32
MASTER_KEY_C = "33" * 32


def _scratch_base() -> str:
    home = os.path.expanduser("~")
    cand = os.path.join(home, ".gemini", "antigravity", "scratch")
    if os.path.isdir(cand):
        base = os.path.join(cand, "teamwork_tmp", "wcs_e2e")
        os.makedirs(base, exist_ok=True)
        return base
    return tempfile.gettempdir()


def make_default_account(
    tag: str = "A",
    *,
    hwnd: int = 0x10010,
    pid: int = 51001,
    mtime: Optional[float] = None,
    logged_in: bool = True,
    iconic: bool = False,
    visible: bool = True,
    gate_active: bool = False,
    groups: Optional[List[Dict[str, Any]]] = None,
    friends: Optional[List[Dict[str, Any]]] = None,
    sessions: Optional[List[Dict[str, Any]]] = None,
    uia_sessions: Optional[List[Dict[str, str]]] = None,
    page_size: int = 9,
) -> Dict[str, Any]:
    """Build a realistic default account + window fixture descriptor."""
    tag_up = tag.upper()
    account = f"wxid_acc{tag_up}_{1111 if tag_up == 'A' else (2222 if tag_up == 'B' else 3333)}"
    # WeChatDB.wxid strips the trailing _XXXX hash suffix from account dir name
    wxid = f"wxid_acc{tag_up}"
    nickname = f"测试号{tag_up}"
    master_key = MASTER_KEY_A if tag_up == "A" else (MASTER_KEY_B if tag_up == "B" else MASTER_KEY_C)

    if groups is None:
        groups = [
            {"username": f"grp_{tag}_1@chatroom", "nick_name": f"{tag_up}群一", "member_count": 12},
            {"username": f"grp_{tag}_2@chatroom", "nick_name": f"{tag_up}群二", "member_count": 8},
        ]
    if friends is None:
        friends = [
            {"username": f"wxid_fr_{tag}_1", "nick_name": f"{tag_up}好友一", "remark": ""},
            {"username": f"wxid_fr_{tag}_2", "nick_name": f"{tag_up}好友二", "remark": f"{tag_up}备注二"},
        ]
    if sessions is None:
        sessions = [
            {"username": g["username"], "is_hidden": 0} for g in groups
        ] + [
            {"username": f["username"], "is_hidden": 0} for f in friends
        ]
    if uia_sessions is None:
        uia_sessions = []
        by_u = {g["username"]: (g.get("remark") or g.get("nick_name") or "") for g in groups}
        by_u.update({f["username"]: (f.get("remark") or f.get("nick_name") or "") for f in friends})
        for s in sessions:
            if int(s.get("is_hidden", 0)) == 0:
                u = s["username"]
                nm = s.get("uia_name") or by_u.get(u) or u
                uia_sessions.append({"username": u, "name": nm})

    return {
        "account": account,
        "wxid": wxid,
        "nickname": nickname,
        "master_key_hex": master_key,
        "hwnd": hwnd,
        "pid": pid,
        "logged_in": logged_in,
        "iconic": iconic,
        "visible": visible,
        "gate_active": gate_active,
        "groups": groups,
        "friends": friends,
        "sessions": sessions,
        "uia_sessions": uia_sessions,
        "mtime": mtime,
        "page_size": page_size,
    }


class SimServerHandle:
    """Isolated ``sim_server.py`` subprocess + synthetic encrypted DBs + HTTP client."""

    def __init__(
        self,
        accounts: Optional[List[Dict[str, Any]]] = None,
        *,
        extra_windows: Optional[List[Dict[str, Any]]] = None,
        token: str = "",
        version: str = "2.1.0",
        send_delay_ms: int = 25,
        op_delay_ms: int = 5,
        messages_text: str = "第一条测试消息\n第二条测试消息\n",
        campaign_text: Optional[str] = None,
        settings_override: Optional[Dict[str, Any]] = None,
        write_xwechat_config: bool = True,
        create_wxdir: bool = True,
    ):
        self.root_dir = tempfile.mkdtemp(prefix="wcs-e2e-", dir=_scratch_base())
        self.data_root = os.path.join(self.root_dir, "data_root")
        self.userprofile = os.path.join(self.root_dir, "home")
        self.appdata = os.path.join(self.root_dir, "appdata")
        self.localappdata = os.path.join(self.root_dir, "localappdata")
        self.wxdir = os.path.join(self.root_dir, "mock_wxdir") if create_wxdir else ""
        self.assets_dir = os.path.join(self.root_dir, "assets")
        self.trace_path = os.path.join(self.root_dir, "trace.jsonl")
        self.state_path = os.path.join(self.root_dir, "sim_state.json")
        self.cfg_path = os.path.join(self.root_dir, "e2e_config.json")
        self.token = token
        self.version = version
        self.port: int = 0
        self.proc: Optional[subprocess.Popen] = None
        self.accounts = list(accounts) if accounts is not None else [make_default_account("A")]

        for d in (
            self.data_root,
            os.path.join(self.data_root, "data"),
            self.userprofile,
            self.appdata,
            self.localappdata,
            self.assets_dir,
        ):
            os.makedirs(d, exist_ok=True)
        if self.wxdir:
            os.makedirs(self.wxdir, exist_ok=True)

        # Pre-seed messages, campaign & fast deterministic settings
        if messages_text is not None:
            with open(os.path.join(self.data_root, "data", "messages.txt"), "w", encoding="utf-8") as f:
                f.write(messages_text)
        if campaign_text is not None:
            camp_raw = campaign_text
        elif messages_text is not None:
            first_line = next((ln.strip() for ln in messages_text.splitlines() if ln.strip() and not ln.strip().startswith("#")), "自动运行测试消息")
            camp_raw = f"# === 正文 ===\n{first_line}\n"
        else:
            camp_raw = "# === 正文 ===\n自动运行测试消息\n"
        with open(os.path.join(self.data_root, "data", "campaign.txt"), "w", encoding="utf-8") as f:
            f.write(camp_raw)

        base_settings: Dict[str, Any] = {
            "interval_unit": "seconds",
            "interval_min": 1,
            "interval_max": 1,
            "retry_times": 0,
            "retry_delay_seconds": 1,
            "verify_timeout": 4,
            "shot_enabled": False,
            "clear_input_before": True,
            "max_fail_streak": 0,
        }
        if settings_override:
            base_settings.update(settings_override)
        with open(os.path.join(self.data_root, "data", "settings.json"), "w", encoding="utf-8") as f:
            json.dump(base_settings, f, ensure_ascii=False, indent=2)

        instances: List[Dict[str, Any]] = []
        for acc in self.accounts:
            if self.wxdir and acc.get("create_db", True):
                wx_fixtures.build_mock_account_dbs(
                    self.wxdir,
                    account=acc["account"],
                    wxid=acc["wxid"],
                    nickname=acc["nickname"],
                    master_key_hex=acc["master_key_hex"],
                    groups=acc.get("groups"),
                    friends=acc.get("friends"),
                    sessions=acc.get("sessions"),
                    initial_messages=acc.get("initial_messages"),
                    mtime=acc.get("mtime"),
                )
            if acc.get("logged_in", True):
                instances.append(
                    {
                        "hwnd": acc["hwnd"],
                        "pid": acc["pid"],
                        "title": acc.get("title") or "微信",
                        "cls": acc.get("cls") or "Qt51514QWindowIcon",
                        "rect": acc.get("rect") or [100, 100, 1100, 800],
                        "iconic": bool(acc.get("iconic", False)),
                        "visible": bool(acc.get("visible", True)),
                        "gate_active": bool(acc.get("gate_active", False)),
                        "account": acc["account"],
                        "wxid": acc["wxid"],
                        "nickname": acc["nickname"],
                        "master_key_hex": acc["master_key_hex"],
                        "sessions": acc.get("uia_sessions") or [],
                        "page_size": int(acc.get("page_size") or 9),
                        "fail_on_send_targets": list(acc.get("fail_on_send_targets") or []),
                    }
                )

        cfg = {
            "data_root": self.data_root,
            "userprofile": self.userprofile,
            "appdata": self.appdata,
            "localappdata": self.localappdata,
            "wxdir": self.wxdir,
            "write_xwechat_config": write_xwechat_config,
            "trace_path": self.trace_path,
            "state_path": self.state_path,
            "send_delay_ms": send_delay_ms,
            "op_delay_ms": op_delay_ms,
            "instances": instances,
            "extra_windows": list(extra_windows or []),
        }
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)

        self._start()

    def _start(self) -> None:
        env = dict(os.environ)
        env["WCS_E2E_CONFIG"] = self.cfg_path
        env["WCS_DATA_ROOT"] = self.data_root
        env["USERPROFILE"] = self.userprofile
        env["HOME"] = self.userprofile
        env["APPDATA"] = self.appdata
        env["LOCALAPPDATA"] = self.localappdata
        tmp_dir = os.path.join(self.data_root, "tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        env["TEMP"] = tmp_dir
        env["TMP"] = tmp_dir
        env["TMPDIR"] = tmp_dir
        env["PYTHONUTF8"] = "1"

        sim_server_py = os.path.join(REPO_ROOT, "tests", "e2e", "sim_server.py")
        cmd = [
            VENDOR_PYTHON,
            sim_server_py,
            "0",
            "--quiet",
            "--version",
            self.version,
        ]
        if self.token:
            cmd.extend(["--token", self.token])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            cmd,
            cwd=self.root_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )

        deadline = time.monotonic() + 15.0
        assert self.proc.stdout is not None
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                if self.proc.poll() is not None:
                    err = self.proc.stderr.read() if self.proc.stderr else ""
                    raise RuntimeError(f"sim_server exited early ({self.proc.returncode}): {err}")
                time.sleep(0.05)
                continue
            line = line.strip()
            if line.startswith("PORT="):
                self.port = int(line.split("=", 1)[1])
                break
        if not self.port:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            self.close()
            raise RuntimeError(f"Timed out waiting for sim_server PORT= (stderr={err})")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        token: Optional[str] = None,
        omit_token: bool = False,
        timeout: float = 15.0,
    ) -> Tuple[int, Any]:
        url = self.base_url + path
        headers: Dict[str, str] = {}
        tok = self.token if token is None else token
        if tok and not omit_token:
            headers["X-Token"] = tok
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(raw)
                except ValueError:
                    return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw

    def get_json(self, path: str, **kw: Any) -> Tuple[int, Any]:
        return self.request("GET", path, None, **kw)

    def post_json(self, path: str, payload: Optional[Dict[str, Any]] = None, **kw: Any) -> Tuple[int, Any]:
        return self.request("POST", path, payload if payload is not None else {}, **kw)

    def wait_until_idle(self, timeout: float = 20.0, account: Optional[str] = None) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}
        first_seen_ts: Optional[float] = None  # 槽位未出现时的宽限计时起点
        while time.monotonic() < deadline:
            code, st = self.get_json("/api/status")
            if code == 200 and isinstance(st, dict):
                last = st
                if account:
                    acct_st = (st.get("accounts") or {}).get(account)
                    if acct_st is not None:
                        if not acct_st.get("running"):
                            return st
                    # 槽位尚未出现（点击 start 的异步请求还在路上）：
                    # 全局 running=True 时继续等；False 时给 2s 宽限——
                    # 浏览器流程（validate→plan→start 三个请求）还没走完
                    # wait 就提前返回 pre-start 状态（p03 竞态）。
                    elif st.get("running"):
                        pass  # 别的账号在跑，等本账号槽位出现
                    elif first_seen_ts is None:
                        first_seen_ts = time.monotonic()
                    elif time.monotonic() - first_seen_ts < 2.0:
                        pass
                    else:
                        return st
                else:
                    if not st.get("running"):
                        return st
            time.sleep(0.08)
        raise TimeoutError(f"Server did not become idle within {timeout}s; last_status={last}")

    def read_trace(self) -> List[Dict[str, Any]]:
        if not os.path.isfile(self.trace_path):
            return []
        out = []
        with open(self.trace_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out

    def read_sim_state(self) -> Dict[str, Any]:
        if not os.path.isfile(self.state_path):
            return {}
        with open(self.state_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def get_violations(self) -> List[Dict[str, Any]]:
        return [r for r in self.read_trace() if r.get("event") == "CONCURRENCY_VIOLATION"]

    def create_test_png(self, filename: str = "sample.png", color: Tuple[int, int, int] = (40, 120, 220)) -> str:
        from PIL import Image

        path = os.path.join(self.assets_dir, filename)
        Image.new("RGB", (64, 64), color).save(path, "PNG")
        return path

    def create_test_file(self, filename: str = "sample.txt", text: str = "hello attachment") -> str:
        path = os.path.join(self.assets_dir, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def read_account_messages(self, account: str, username: str) -> List[Dict[str, Any]]:
        """Decrypt and read messages for ``username`` from ``account``'s real encrypted DB."""
        from wechatauto import WeChatDB

        acc = next(a for a in self.accounts if a["account"] == account)
        workdir = os.path.join(self.root_dir, "verify_cache", account)
        db = WeChatDB(
            db_dir=self.wxdir,
            account=account,
            master_key=acc["master_key_hex"],
            workdir=workdir,
            keys_file=os.path.join(workdir, "keys.json"),
        )
        return db.get_messages(username, limit=50)

    def close(self) -> None:
        if self.proc is not None:
            pid = self.proc.pid
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=5.0,
                )
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            try:
                self.proc.wait(timeout=3.0)
            except Exception:
                pass
            for pipe in (self.proc.stdout, self.proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            self.proc = None

        for _ in range(10):
            if not os.path.exists(self.root_dir):
                break
            shutil.rmtree(self.root_dir, ignore_errors=True)
            if not os.path.exists(self.root_dir):
                break
            time.sleep(0.1)

    def __enter__(self) -> "SimServerHandle":
        return self

    def __exit__(self, *args) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Opaque-Box UI Helpers (built on stable anchors from PROJECT.md / index.html)
# ---------------------------------------------------------------------------
def open_console(
    browser: HeadlessBrowser,
    srv: SimServerHandle,
    *,
    electron_inject: bool = False,
    wait_accounts: bool = True,
) -> CdpPage:
    page = browser.new_page()
    # v2.2.3 起首次使用弹「用户须知/隐私协议」模态（10s 倒计时+下拉到底），
    # 会挡住所有浏览器测试的后续交互。测试页一律预置「已同意」标记跳过；
    # EULA 流程本身没有自动化覆盖，由真实用户首跑验证。
    page.add_init_script(
        "try{localStorage.setItem('wcs_eula_v1','1');}catch(e){}")
    if electron_inject:
        wcs_obj = {
            "mode": "electron",
            "port": srv.port,
            "token": srv.token,
            "dataRoot": srv.data_root,
            "baseUrl": srv.base_url,
        }
        page.add_init_script(f"window.__WCS__ = {json.dumps(wcs_obj)};")
    page.goto(srv.base_url + "/")
    if wait_accounts:
        page.wait_for(
            """(() => {
                const sel = document.querySelector('#accountSel');
                if (!sel) return false;
                const txt = (sel.textContent || '').trim();
                if (!txt || txt.includes('读取中')) return false;
                const list = document.querySelector('#mselList');
                if (list && (list.textContent || '').includes('读取中')) return false;
                return true;
            })()""",
            timeout=10.0,
        )
    return page


def open_msel_panel(page: CdpPage) -> None:
    is_open = page.eval("document.querySelector('#mselPanel')?.classList.contains('open')", await_promise=False)
    if not is_open:
        page.click("#mselBtn")
        page.wait_for("document.querySelector('#mselPanel')?.classList.contains('open')", timeout=5.0)


def find_select_all_selector(page: CdpPage) -> Optional[str]:
    """Locate the '全选' button inside #mselPanel resiliently (never #selAllGroups)."""
    return page.eval(
        """(() => {
            const panel = document.querySelector('#mselPanel');
            if (!panel) return null;
            for (const id of ['#selAll', '#selAllContacts', '#selAllVisible']) {
                const el = panel.querySelector(id);
                if (el) return id;
            }
            const btns = [...panel.querySelectorAll('button')];
            const hit = btns.find(b => (b.textContent || '').trim() === '全选');
            if (!hit) return null;
            if (hit.id) return '#' + hit.id;
            hit.setAttribute('data-e2e-selall', '1');
            return '[data-e2e-selall="1"]';
        })()""",
        await_promise=False,
    )


def get_msel_items(page: CdpPage) -> List[Dict[str, Any]]:
    return page.eval(
        """(() => {
            const items = [...document.querySelectorAll('#mselList .msel-item')];
            return items.map((el, idx) => {
                const cb = el.querySelector('input[type="checkbox"]');
                const r = el.getBoundingClientRect();
                const nmEl = el.querySelector('.nm');
                return {
                    index: idx,
                    key: cb ? (cb.dataset.key || '') : '',
                    checked: cb ? !!cb.checked : false,
                    disabled: cb ? !!cb.disabled : false,
                    name: nmEl ? (nmEl.textContent || '').trim() : (el.textContent || '').trim(),
                    unfindable: el.classList.contains('unfindable') || el.dataset.findable === 'false' || (cb && cb.disabled),
                    rect: {left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height},
                };
            });
        })()""",
        await_promise=False,
    )


def get_selected_metrics(page: CdpPage) -> Dict[str, Any]:
    return page.eval(
        """(() => {
            const mSel = document.querySelector('#mSelected')?.textContent?.trim() || '0';
            const chips = [...document.querySelectorAll('#chips .chip')].map(c => ({
                text: (c.childNodes[0]?.textContent || c.textContent || '').replace(/×$/, '').trim(),
                key: c.querySelector('.x')?.dataset?.key || '',
            }));
            return {
                mSelected: parseInt(mSel, 10) || 0,
                mselText: document.querySelector('#mselText')?.textContent?.trim() || '',
                chips,
            };
        })()""",
        await_promise=False,
    )


def assert_clean_page(page: CdpPage) -> None:
    if page.exceptions:
        raise AssertionError(f"Uncaught JS runtime exceptions: {page.exceptions}")
    if page.console_errors:
        raise AssertionError(f"Console errors captured: {page.console_errors}")
