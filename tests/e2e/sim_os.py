# -*- coding: utf-8 -*-
"""Pre-import OS / Win32 / UIA / clipboard / PID-key simulation doubles for E2E tests.

Driven by ``WCS_E2E_CONFIG`` JSON. Includes a strict OS Critical-Section Overlap
Monitor that records ``CONCURRENCY_VIOLATION`` to ``trace.jsonl`` and
``sim_state.json`` whenever two distinct threads concurrently enter OS-global
critical sections (``foreground``, ``uia_input``, ``sendkeys``, ``clipboard``).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import types
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple


_SIM_STRIP_RE = re.compile(
    r"[\s\u200b-\u200f\u2028-\u202f\u20d0-\u20ff\u2600-\u27bf\ufe0e\ufe0f"
    r"\U0001F000-\U0001FAFF"
    r"【】\[\]（）()<>《》「」『』·、，,。.：:；;！!？?…\-—_=+*#@/\\|~^&%$'\"`^]+"
)


def _sim_normalize(s: Optional[str]) -> str:
    return _SIM_STRIP_RE.sub("", s or "").lower()


class _Rect:
    def __init__(self, left: int, top: int, right: int, bottom: int):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top


class SimInstance:
    def __init__(self, cfg: Dict[str, Any], wxdir: str):
        self.hwnd: int = int(cfg["hwnd"])
        self.pid: int = int(cfg["pid"])
        self.tid: int = int(cfg.get("tid") or (self.pid + 1))
        self.title: str = str(cfg.get("title") or "微信")
        self.cls: str = str(cfg.get("cls") or "Qt51514QWindowIcon")
        self.client_type: str = str(
            cfg.get("client_type") or ("3x" if "WeChatMainWndForPC" in self.cls else "4x")
        )
        rect = cfg.get("rect") or [100, 100, 1100, 800]
        self.rect: Tuple[int, int, int, int] = (
            int(rect[0]),
            int(rect[1]),
            int(rect[2]),
            int(rect[3]),
        )
        self.iconic: bool = bool(cfg.get("iconic", False))
        self.visible: bool = bool(cfg.get("visible", True))
        self.gate_active: bool = bool(cfg.get("gate_active", False))
        self.account: str = str(cfg.get("account") or "")
        self.wxid: str = str(cfg.get("wxid") or "")
        self.nickname: str = str(cfg.get("nickname") or "")
        self.master_key_hex: str = str(cfg.get("master_key_hex") or "")
        default_exe = (
            r"C:\MockWeChat\3.9.10.27\WeChat.exe"
            if self.client_type == "3x"
            else r"C:\MockWeChat\4.2.0.13\Weixin.exe"
        )
        self.exe: str = str(cfg.get("exe") or default_exe)
        self.sessions: List[Dict[str, str]] = list(cfg.get("sessions") or [])
        self.page_size: int = int(cfg.get("page_size") or 9)
        self.scroll_offset: int = 0
        self.search_focused: bool = False
        self.search_query: str = ""
        self.search_open: bool = False
        self.search_sel_idx: int = -1
        self.current_chat_name: str = ""
        self.current_chat_username: str = ""
        self.input_text: str = ""
        self.staged_media: Optional[Dict[str, Any]] = None
        self.sent_messages: List[Dict[str, Any]] = []
        self.fail_on_send_targets: set = set(cfg.get("fail_on_send_targets") or [])


class SimOSState:
    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self.wxdir: str = str(cfg.get("wxdir") or "")
        self.trace_path: str = str(cfg.get("trace_path") or "")
        self.state_path: str = str(cfg.get("state_path") or "")
        self.send_delay_s: float = max(0.0, float(cfg.get("send_delay_ms", 25)) / 1000.0)
        self.op_delay_s: float = max(0.0, float(cfg.get("op_delay_ms", 5)) / 1000.0)

        self.instances: List[SimInstance] = [
            SimInstance(ic, self.wxdir) for ic in (cfg.get("instances") or [])
        ]
        self.extra_windows: List[Dict[str, Any]] = list(cfg.get("extra_windows") or [])
        self.by_hwnd: Dict[int, SimInstance] = {i.hwnd: i for i in self.instances}
        self.by_pid: Dict[int, SimInstance] = {i.pid: i for i in self.instances}

        self.foreground_hwnd: int = self.instances[0].hwnd if self.instances else 0
        self.focused_hwnd: int = self.foreground_hwnd

        # Clipboard state
        self.clipboard_owner_tid: Optional[int] = None
        self._clipboard_open_hwnd: Optional[int] = None
        self.clipboard_writer_tid: Optional[int] = None
        self.clipboard_writer_hwnd: Optional[int] = None
        self.clipboard_data: Optional[Dict[str, Any]] = None
        self.clipboard_cleared_count: int = 0

        # Concurrency monitor state
        self._lock = threading.Lock()
        self._trace_lock = threading.Lock()
        # Maps tid -> list of active section names
        self._active_by_tid: Dict[int, List[str]] = {}
        self.violations: List[Dict[str, Any]] = []
        self.open_chat_clicks: List[Dict[str, Any]] = []
        self.send_events: List[Dict[str, Any]] = []

    def trace(self, event: str, **fields: Any) -> None:
        rec = {
            "event": event,
            "ts_ns": time.monotonic_ns(),
            "tid": threading.get_ident(),
            **fields,
        }
        if self.trace_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.trace_path)), exist_ok=True)
            line = json.dumps(rec, ensure_ascii=False)
            with self._trace_lock:
                with open(self.trace_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")

    def snapshot_state(self) -> None:
        if not self.state_path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.state_path)), exist_ok=True)
        data = {
            "foreground_hwnd": self.foreground_hwnd,
            "violations_count": len(self.violations),
            "violations": list(self.violations),
            "clipboard_empty": self.clipboard_data is None,
            "clipboard_cleared_count": self.clipboard_cleared_count,
            "open_chat_clicks": list(self.open_chat_clicks),
            "send_events": list(self.send_events),
            "instances": {
                str(inst.hwnd): {
                    "hwnd": inst.hwnd,
                    "pid": inst.pid,
                    "account": inst.account,
                    "wxid": inst.wxid,
                    "gate_active": inst.gate_active,
                    "iconic": inst.iconic,
                    "visible": inst.visible,
                    "current_chat_name": inst.current_chat_name,
                    "current_chat_username": inst.current_chat_username,
                    "input_text": inst.input_text,
                    "sent_messages": list(inst.sent_messages),
                }
                for inst in self.instances
            },
        }
        tmp = f"{self.state_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with self._trace_lock:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)

    def enter_critical(self, section: str, hwnd: Optional[int] = None, detail: str = "") -> None:
        tid = threading.get_ident()
        violation = None
        with self._lock:
            for other_tid, secs in self._active_by_tid.items():
                if other_tid != tid and secs:
                    violation = {
                        "event": "CONCURRENCY_VIOLATION",
                        "section": section,
                        "tid": tid,
                        "other_tid": other_tid,
                        "other_section": secs[-1],
                        "hwnd": hwnd,
                        "detail": detail,
                        "ts_ns": time.monotonic_ns(),
                    }
                    self.violations.append(violation)
                    break
            self._active_by_tid.setdefault(tid, []).append(section)
        if violation is not None:
            self.trace(
                "CONCURRENCY_VIOLATION",
                section=section,
                other_tid=violation["other_tid"],
                other_section=violation["other_section"],
                hwnd=hwnd,
                detail=detail,
            )
            self.snapshot_state()
        else:
            self.trace("crit_enter", section=section, hwnd=hwnd, detail=detail)

    def exit_critical(self, section: str, hwnd: Optional[int] = None) -> None:
        tid = threading.get_ident()
        with self._lock:
            secs = self._active_by_tid.get(tid)
            if secs:
                if section in secs:
                    # remove last occurrence
                    for i in range(len(secs) - 1, -1, -1):
                        if secs[i] == section:
                            secs.pop(i)
                            break
                if not secs:
                    self._active_by_tid.pop(tid, None)
        self.trace("crit_exit", section=section, hwnd=hwnd)

    @contextmanager
    def critical(self, section: str, hwnd: Optional[int] = None, delay_s: float = 0.0, detail: str = ""):
        self.enter_critical(section, hwnd=hwnd, detail=detail)
        try:
            if delay_s > 0:
                time.sleep(delay_s)
            yield
        finally:
            self.exit_critical(section, hwnd=hwnd)

    def active_instance(self, hwnd: Optional[int] = None) -> Optional[SimInstance]:
        if hwnd is not None:
            return self.by_hwnd.get(int(hwnd))
        return self.by_hwnd.get(self.focused_hwnd) or self.by_hwnd.get(self.foreground_hwnd)

    def record_violation(self, section: str, hwnd: Optional[int] = None, detail: str = "", **extra: Any) -> None:
        tid = threading.get_ident()
        violation = {
            "event": "CONCURRENCY_VIOLATION",
            "section": section,
            "tid": tid,
            "hwnd": hwnd,
            "detail": detail,
            "ts_ns": time.monotonic_ns(),
            **extra,
        }
        with self._lock:
            self.violations.append(violation)
        self.trace(
            "CONCURRENCY_VIOLATION",
            section=section,
            hwnd=hwnd,
            detail=detail,
            **extra,
        )
        self.snapshot_state()

    def check_foreground(self, inst: Optional[SimInstance], op: str) -> None:
        if inst is None:
            return
        with self._lock:
            fg = self.foreground_hwnd
        if fg != inst.hwnd:
            self.record_violation(
                "foreground_mismatch",
                hwnd=inst.hwnd,
                detail=f"{op}: expected foreground_hwnd={inst.hwnd}, got {fg}",
                expected_hwnd=inst.hwnd,
                actual_foreground_hwnd=fg,
            )

    def check_clipboard_for_paste(self, inst: SimInstance) -> None:
        cur_tid = threading.get_ident()
        with self._lock:
            data = self.clipboard_data
            writer_hwnd = self.clipboard_writer_hwnd
            writer_tid = self.clipboard_writer_tid
        if data is None:
            self.record_violation(
                "clipboard_empty",
                hwnd=inst.hwnd,
                detail="Ctrl+V ran while clipboard is empty",
            )
            return
        if writer_hwnd != inst.hwnd or writer_tid != cur_tid:
            self.record_violation(
                "clipboard_owner_mismatch",
                hwnd=inst.hwnd,
                detail=(
                    f"Ctrl+V clipboard writer mismatch: writer_hwnd={writer_hwnd}, "
                    f"writer_tid={writer_tid}, expected_hwnd={inst.hwnd}, cur_tid={cur_tid}"
                ),
                writer_hwnd=writer_hwnd,
                writer_tid=writer_tid,
                expected_hwnd=inst.hwnd,
                cur_tid=cur_tid,
            )


# ---------------------------------------------------------------------------
# Simulated Win32 & UIA Controls
# ---------------------------------------------------------------------------
class _MockValuePattern:
    def __init__(self, state: SimOSState, inst: SimInstance):
        self._state = state
        self._inst = inst

    @property
    def Value(self) -> str:
        return self._inst.input_text

    def SetValue(self, text: str) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail="SetValue"):
            self._inst.input_text = str(text or "")


class _MockInvokePattern:
    def __init__(self, ctrl: Any):
        self._ctrl = ctrl

    def Invoke(self) -> None:
        self._ctrl.Click()


class _BaseMockControl:
    ControlTypeName = "Control"
    AutomationId = ""
    ClassName = ""
    Name = ""

    def __init__(self, state: SimOSState, inst: SimInstance):
        self._state = state
        self._inst = inst

    @property
    def BoundingRectangle(self) -> _Rect:
        l, t, r, b = self._inst.rect
        return _Rect(l, t, r, b)

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return True

    def SetFocus(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.op_delay_s, detail="SetFocus"):
            self._state.focused_hwnd = self._inst.hwnd

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail=f"Click:{self.AutomationId or self.Name}"):
            self._state.check_foreground(self._inst, f"Click:{self.AutomationId or self.Name}")
            self._state.focused_hwnd = self._inst.hwnd

    def SendKeys(self, keys: str, waitTime: float = 0.05) -> None:
        with self._state.critical("sendkeys", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail=keys):
            self._state.check_foreground(self._inst, f"SendKeys:{keys}")
            _handle_sendkeys(self._state, self._inst, keys)

    def GetChildren(self) -> List[Any]:
        return []

    def GetInvokePattern(self):
        return _MockInvokePattern(self)

    def GetValuePattern(self):
        return _MockValuePattern(self._state, self._inst)

    def GroupControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        return _NullControl(self._state, self._inst)

    def ListControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        return _NullControl(self._state, self._inst)

    def EditControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        return _NullControl(self._state, self._inst)

    def ButtonControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        return _NullControl(self._state, self._inst)


class _NullControl(_BaseMockControl):
    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return False


class _MockSessionItem(_BaseMockControl):
    ControlTypeName = "ListItemControl"

    def __init__(self, state: SimOSState, inst: SimInstance, sess: Dict[str, str]):
        super().__init__(state, inst)
        self._sess = sess
        self.username = sess["username"]
        self.AutomationId = f"session_item_{self.username}"
        self.Name = sess["name"]
        self.ClassName = "mmui::SessionCell"

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail=self.AutomationId):
            self._state.check_foreground(self._inst, f"Click:{self.AutomationId}")
            self._state.focused_hwnd = self._inst.hwnd
            self._inst.current_chat_name = self.Name
            self._inst.current_chat_username = self.username
            self._state.open_chat_clicks.append(
                {
                    "hwnd": self._inst.hwnd,
                    "account": self._inst.account,
                    "automation_id": self.AutomationId,
                    "name": self.Name,
                    "username": self.username,
                }
            )
            self._state.trace(
                "open_chat_click",
                hwnd=self._inst.hwnd,
                account=self._inst.account,
                automation_id=self.AutomationId,
                name=self.Name,
                username=self.username,
            )
            self._state.snapshot_state()


class _MockSessionList(_BaseMockControl):
    ControlTypeName = "ListControl"
    AutomationId = "session_list"
    ClassName = "mmui::SessionList"

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return self._inst.gate_active

    def GetChildren(self) -> List[Any]:
        if not self._inst.gate_active:
            return []
        start = self._inst.scroll_offset
        end = start + self._inst.page_size
        return [_MockSessionItem(self._state, self._inst, s) for s in self._inst.sessions[start:end]]


class _MockSendButton(_BaseMockControl):
    ControlTypeName = "ButtonControl"

    @property
    def ClassName(self) -> str:
        return "Button" if self._inst.client_type == "3x" else "mmui::XOutlineButton"

    @property
    def Name(self) -> str:
        return "发送(S)" if self._inst.client_type == "3x" else "发送"

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        ready = self._inst.client_type == "3x" or self._inst.gate_active
        return ready and bool(self._inst.input_text.strip() or self._inst.staged_media)

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail="send_btn"):
            self._state.check_foreground(self._inst, "Click:send_btn")
            self._state.focused_hwnd = self._inst.hwnd
            _commit_mock_send(self._state, self._inst)


class _MockSearchValuePattern:
    def __init__(self, state: SimOSState, inst: SimInstance):
        self._state = state
        self._inst = inst

    @property
    def Value(self) -> str:
        return self._inst.search_query

    def SetValue(self, text: str) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail="SearchSetValue"):
            self._inst.search_query = str(text or "")
            self._inst.search_open = bool(self._inst.search_query)
            self._inst.search_sel_idx = -1


class _MockSearchBox(_BaseMockControl):
    ControlTypeName = "EditControl"
    AutomationId = "search_input"
    Name = "搜索"

    @property
    def ClassName(self) -> str:
        return "Edit" if self._inst.client_type == "3x" else "mmui::XValidatorTextEdit"

    @property
    def BoundingRectangle(self) -> _Rect:
        l, t, _r, _b = self._inst.rect
        return _Rect(l + 60, t + 12, l + 240, t + 40)

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return self._inst.client_type == "3x" or self._inst.gate_active

    def SetFocus(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.op_delay_s, detail="SetFocus:search_input"):
            self._state.focused_hwnd = self._inst.hwnd
            self._inst.search_focused = True

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail="Click:search_input"):
            self._state.check_foreground(self._inst, "Click:search_input")
            self._state.focused_hwnd = self._inst.hwnd
            self._inst.search_focused = True

    def GetValuePattern(self):
        return _MockSearchValuePattern(self._state, self._inst)


class _MockSearchFieldContainer(_BaseMockControl):
    ControlTypeName = "GroupControl"
    ClassName = "mmui::XSearchField"

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return self._inst.gate_active

    def EditControl(self, searchDepth: int = 6, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        return _MockSearchBox(self._state, self._inst)

    def GetChildren(self) -> List[Any]:
        return [_MockSearchBox(self._state, self._inst)]


class _MockSearchItem(_BaseMockControl):
    ControlTypeName = "ListItemControl"

    def __init__(self, state: SimOSState, inst: SimInstance, sess: Dict[str, str]):
        super().__init__(state, inst)
        self._sess = sess
        self.username = sess["username"]
        self.AutomationId = f"search_item_{self.username}"
        self.Name = sess["name"]
        self.ClassName = "ListItem" if inst.client_type == "3x" else "mmui::SearchItemCell"

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail=self.AutomationId):
            self._state.check_foreground(self._inst, f"Click:{self.AutomationId}")
            self._state.focused_hwnd = self._inst.hwnd
            self._inst.current_chat_name = self.Name
            self._inst.current_chat_username = self.username
            self._inst.search_open = False
            self._inst.search_focused = False
            self._inst.search_query = ""
            self._inst.search_sel_idx = -1
            self._state.open_chat_clicks.append(
                {
                    "hwnd": self._inst.hwnd,
                    "account": self._inst.account,
                    "automation_id": self.AutomationId,
                    "name": self.Name,
                    "username": self.username,
                }
            )
            self._state.trace(
                "open_chat_click",
                hwnd=self._inst.hwnd,
                account=self._inst.account,
                automation_id=self.AutomationId,
                name=self.Name,
                username=self.username,
            )
            self._state.snapshot_state()


class _MockSearchNetworkItem(_BaseMockControl):
    ControlTypeName = "ListItemControl"
    AutomationId = "search_network_item"
    ClassName = "mmui::SearchNetworkCell"

    @property
    def Name(self) -> str:
        return f"搜索网络结果 {self._inst.search_query}"

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail="Click:search_network_item"):
            self._state.check_foreground(self._inst, "Click:search_network_item")
            self._inst.current_chat_name = "搜一搜"
            self._inst.current_chat_username = ""


class _MockSearchList(_BaseMockControl):
    ControlTypeName = "ListControl"
    AutomationId = "search_list"
    Name = "搜索结果"
    ClassName = "mmui::SearchList"

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        ready = self._inst.client_type == "3x" or self._inst.gate_active
        return ready and self._inst.search_open and bool(self._inst.search_query)

    def GetChildren(self) -> List[Any]:
        if not self.Exists():
            return []
        q_raw = (self._inst.search_query or "").strip().lower()
        q_norm = _sim_normalize(self._inst.search_query)
        matched: List[Any] = []
        for s in self._inst.sessions:
            nm = s.get("name") or ""
            if (q_raw and q_raw in nm.lower()) or (q_norm and q_norm in _sim_normalize(nm)):
                matched.append(_MockSearchItem(self._state, self._inst, s))
        matched.append(_MockSearchNetworkItem(self._state, self._inst))
        return matched


class _MockChatInputView(_BaseMockControl):
    ControlTypeName = "GroupControl"
    ClassName = "mmui::ChatInputView"

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return self._inst.gate_active

    def ButtonControl(self, searchDepth: int = 6, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        if Name == "发送" or ClassName == "mmui::XOutlineButton":
            return _MockSendButton(self._state, self._inst)
        return _NullControl(self._state, self._inst)


class _MockChatInputField(_BaseMockControl):
    ControlTypeName = "EditControl"

    @property
    def ClassName(self) -> str:
        return "Edit" if self._inst.client_type == "3x" else "mmui::ChatInputField"

    @property
    def Name(self) -> str:
        if self._inst.client_type == "3x":
            return self._inst.current_chat_name or "输入"
        return self._inst.current_chat_name

    @property
    def BoundingRectangle(self) -> _Rect:
        l, t, r, b = self._inst.rect
        w = max(200, r - l)
        return _Rect(l + int(w * 0.32), max(t + 120, b - 140), r - 20, b - 20)

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return self._inst.client_type == "3x" or self._inst.gate_active

    def Click(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail="Click:ChatInputField"):
            self._state.check_foreground(self._inst, "Click:ChatInputField")
            self._state.focused_hwnd = self._inst.hwnd
            self._inst.search_focused = False

    def SetFocus(self) -> None:
        with self._state.critical("uia_input", hwnd=self._inst.hwnd, delay_s=self._state.op_delay_s, detail="SetFocus:ChatInputField"):
            self._state.focused_hwnd = self._inst.hwnd
            self._inst.search_focused = False

    def SendKeys(self, keys: str, waitTime: float = 0.05) -> None:
        with self._state.critical("sendkeys", hwnd=self._inst.hwnd, delay_s=self._state.send_delay_s, detail=keys):
            self._state.check_foreground(self._inst, f"ChatInputField.SendKeys:{keys}")
            self._inst.search_focused = False
            _handle_sendkeys(self._state, self._inst, keys)


class _MockMainView(_BaseMockControl):
    ControlTypeName = "GroupControl"
    AutomationId = "MainView"
    ClassName = "mmui::MainView"

    def Exists(self, maxSearchSeconds: float = 0.0, searchIntervalSeconds: float = 0.2) -> bool:
        return self._inst.gate_active


class _MockWindowControl(_BaseMockControl):
    ControlTypeName = "WindowControl"

    @property
    def ClassName(self) -> str:
        if self._inst.client_type == "3x":
            return "WeChatMainWndForPC"
        return "mmui::MainWindow" if self._inst.gate_active else self._inst.cls

    @property
    def Name(self) -> str:
        return self._inst.title

    def GetChildren(self) -> List[Any]:
        if self._inst.client_type == "3x":
            return [
                _MockSearchBox(self._state, self._inst),
                _MockSearchList(self._state, self._inst),
                _MockChatInputField(self._state, self._inst),
                _MockSendButton(self._state, self._inst),
            ]
        if not self._inst.gate_active:
            return []
        return [
            _MockMainView(self._state, self._inst),
            _MockSearchFieldContainer(self._state, self._inst),
            _MockSearchBox(self._state, self._inst),
            _MockSearchList(self._state, self._inst),
            _MockSessionList(self._state, self._inst),
            _MockChatInputView(self._state, self._inst),
            _MockChatInputField(self._state, self._inst),
        ]

    def GroupControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        if self._inst.client_type == "3x":
            return _NullControl(self._state, self._inst)
        if AutomationId == "MainView":
            return _MockMainView(self._state, self._inst)
        if ClassName == "mmui::ChatInputView":
            return _MockChatInputView(self._state, self._inst)
        if ClassName == "mmui::XSearchField":
            return _MockSearchFieldContainer(self._state, self._inst)
        return _NullControl(self._state, self._inst)

    def ListControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        if AutomationId == "search_list" or (self._inst.client_type == "3x" and Name in ("搜索结果", "Search Results")):
            return _MockSearchList(self._state, self._inst)
        if AutomationId == "session_list" or (self._inst.client_type == "3x" and Name in ("会话", "会话列表", "Chats")):
            return _MockSessionList(self._state, self._inst)
        return _NullControl(self._state, self._inst)

    def EditControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        if (
            AutomationId in ("search_input", "search_field", "search_edit")
            or ClassName == "mmui::XValidatorTextEdit"
            or Name in ("搜索", "Search")
        ):
            return _MockSearchBox(self._state, self._inst)
        if ClassName == "mmui::ChatInputField" or (self._inst.client_type == "3x" and Name in ("输入", "Input")):
            return _MockChatInputField(self._state, self._inst)
        return _NullControl(self._state, self._inst)

    def ButtonControl(self, searchDepth: int = 30, AutomationId: str = "", ClassName: str = "", Name: str = ""):
        if Name in ("发送", "发送(S)"):
            return _MockSendButton(self._state, self._inst)
        return _NullControl(self._state, self._inst)


def _handle_sendkeys(state: SimOSState, inst: SimInstance, keys: str) -> None:
    if "{Home}" in keys:
        inst.scroll_offset = 0
    if "{PageDown}" in keys:
        nxt = inst.scroll_offset + inst.page_size
        if nxt < len(inst.sessions):
            inst.scroll_offset = nxt
    if "{Ctrl}f" in keys:
        inst.search_focused = True
        inst.search_open = True
        inst.search_sel_idx = -1
    if "{Ctrl}a" in keys and "{BackSpace}" in keys:
        if inst.search_focused:
            inst.search_query = ""
            inst.search_sel_idx = -1
    elif "{BackSpace}" in keys:
        if inst.search_focused:
            inst.search_query = inst.search_query[:-1]
            inst.search_sel_idx = -1
    if "{Delete}" in keys:
        if inst.search_focused:
            inst.search_query = ""
            inst.search_sel_idx = -1
        else:
            inst.input_text = ""
            inst.staged_media = None
    if "{Ctrl}v" in keys:
        state.check_clipboard_for_paste(inst)
        if state.clipboard_data is not None:
            if inst.search_focused and state.clipboard_data.get("format") == 13:
                inst.search_query = str(state.clipboard_data.get("text") or "")
                inst.search_open = True
                inst.search_sel_idx = -1
            elif not inst.search_focused:
                inst.staged_media = dict(state.clipboard_data)
    if "{Down}" in keys and inst.search_focused and inst.search_open:
        cnt = keys.count("{Down}")
        inst.search_sel_idx += cnt
    if "{Enter}" in keys:
        if inst.search_focused and inst.search_open:
            children = _MockSearchList(state, inst).GetChildren()
            if 0 <= inst.search_sel_idx < len(children):
                children[inst.search_sel_idx].Click()
            else:
                inst.current_chat_name = "搜一搜"
                inst.current_chat_username = ""
        elif inst.input_text.strip() or inst.staged_media:
            _commit_mock_send(state, inst)
    if "{Esc}" in keys:
        inst.search_open = False
        inst.search_focused = False
        inst.search_query = ""
        inst.search_sel_idx = -1


def _commit_mock_send(state: SimOSState, inst: SimInstance) -> None:
    from . import wx_fixtures

    uname = inst.current_chat_username
    cname = inst.current_chat_name
    if not uname or uname in inst.fail_on_send_targets or cname in inst.fail_on_send_targets:
        state.trace("mock_send_failed", hwnd=inst.hwnd, account=inst.account, target=uname or cname)
        return

    text = inst.input_text
    media = inst.staged_media
    inst.input_text = ""
    inst.staged_media = None

    if media:
        fmt = media.get("format")
        is_img = fmt == 8  # CF_DIB
        ltype = 3 if is_img else 49
        payload = (
            b'<msg><img md5="0123456789abcdef0123456789abcdef" /></msg>'
            if is_img
            else b"<msg><appmsg><title>attachment</title></appmsg></msg>"
        )
        if state.wxdir and inst.account:
            wx_fixtures.append_encrypted_message(
                state.wxdir,
                inst.account,
                uname,
                payload,
                local_type=ltype,
                sender_username=inst.wxid,
            )
        rec = {
            "hwnd": inst.hwnd,
            "account": inst.account,
            "username": uname,
            "name": cname,
            "kind": "image" if is_img else "file",
            "content": "[图片]" if is_img else "[文件]",
        }
        inst.sent_messages.append(rec)
        state.send_events.append(rec)
        state.trace("send_media", **rec)

    if text.strip():
        if state.wxdir and inst.account:
            wx_fixtures.append_encrypted_message(
                state.wxdir,
                inst.account,
                uname,
                text,
                local_type=1,
                sender_username=inst.wxid,
            )
        rec = {
            "hwnd": inst.hwnd,
            "account": inst.account,
            "username": uname,
            "name": cname,
            "kind": "text",
            "content": text,
        }
        inst.sent_messages.append(rec)
        state.send_events.append(rec)
        state.trace("send_text", **rec)

    state.snapshot_state()


# ---------------------------------------------------------------------------
# Installer
# ---------------------------------------------------------------------------
_ACTIVE_STATE: Optional[SimOSState] = None


def get_active_state() -> Optional[SimOSState]:
    return _ACTIVE_STATE


def install(config: Dict[str, Any]) -> SimOSState:
    """Install all simulation doubles into sys.modules and wechatauto before backend import."""
    global _ACTIVE_STATE
    state = SimOSState(config)
    _ACTIVE_STATE = state

    # 1) win32con
    win32con = types.ModuleType("win32con")
    win32con.SW_RESTORE = 9
    win32con.SW_SHOW = 5
    win32con.SW_SHOWNORMAL = 1
    win32con.SW_HIDE = 0
    win32con.CF_DIB = 8
    win32con.CF_UNICODETEXT = 13
    win32con.CF_HDROP = 15
    sys.modules["win32con"] = win32con

    # 2) win32gui
    win32gui = types.ModuleType("win32gui")

    def _all_windows():
        out = []
        for inst in state.instances:
            out.append(("inst", inst.hwnd, inst))
        for ew in state.extra_windows:
            out.append(("extra", int(ew["hwnd"]), ew))
        return out

    def EnumWindows(cb, extra):
        for _kind, hwnd, _obj in _all_windows():
            res = cb(hwnd, extra)
            if res is False:
                break

    def GetClassName(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if inst:
            return inst.cls
        for ew in state.extra_windows:
            if int(ew["hwnd"]) == int(hwnd):
                return str(ew.get("cls") or "")
        return ""

    def GetWindowText(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if inst:
            return inst.title
        for ew in state.extra_windows:
            if int(ew["hwnd"]) == int(hwnd):
                return str(ew.get("title") or "")
        return ""

    def GetWindowRect(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if inst:
            if inst.iconic:
                return (0, 0, 160, 28)
            return inst.rect
        for ew in state.extra_windows:
            if int(ew["hwnd"]) == int(hwnd):
                r = ew.get("rect") or [0, 0, 50, 50]
                return (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
        return (0, 0, 0, 0)

    def IsIconic(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        return bool(inst.iconic) if inst else False

    def ShowWindow(hwnd, cmd):
        inst = state.by_hwnd.get(int(hwnd))
        if not inst:
            return False
        with state.critical("foreground", hwnd=inst.hwnd, delay_s=state.op_delay_s, detail=f"ShowWindow:{cmd}"):
            if cmd in (win32con.SW_RESTORE, win32con.SW_SHOW, win32con.SW_SHOWNORMAL):
                inst.iconic = False
                inst.visible = True
            elif cmd == win32con.SW_HIDE:
                inst.visible = False
        return True

    def IsWindowVisible(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if inst:
            return bool(inst.visible)
        for ew in state.extra_windows:
            if int(ew["hwnd"]) == int(hwnd):
                return bool(ew.get("visible", True))
        return False

    def IsWindow(hwnd):
        return int(hwnd) in state.by_hwnd

    def SetForegroundWindow(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if not inst:
            return False
        with state.critical("foreground", hwnd=inst.hwnd, delay_s=state.op_delay_s, detail="SetForegroundWindow"):
            state.foreground_hwnd = inst.hwnd
            state.focused_hwnd = inst.hwnd
        return True

    def BringWindowToTop(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if not inst:
            return False
        with state.critical("foreground", hwnd=inst.hwnd, delay_s=state.op_delay_s, detail="BringWindowToTop"):
            state.foreground_hwnd = inst.hwnd
        return True

    def GetForegroundWindow():
        return state.foreground_hwnd

    def GetWindowDC(hwnd):
        return int(hwnd)

    def ReleaseDC(hwnd, dc):
        return 1

    win32gui.EnumWindows = EnumWindows
    win32gui.GetClassName = GetClassName
    win32gui.GetWindowText = GetWindowText
    win32gui.GetWindowRect = GetWindowRect
    win32gui.IsIconic = IsIconic
    win32gui.ShowWindow = ShowWindow
    win32gui.IsWindowVisible = IsWindowVisible
    win32gui.IsWindow = IsWindow
    win32gui.SetForegroundWindow = SetForegroundWindow
    win32gui.BringWindowToTop = BringWindowToTop
    win32gui.GetForegroundWindow = GetForegroundWindow
    win32gui.GetWindowDC = GetWindowDC
    win32gui.ReleaseDC = ReleaseDC
    sys.modules["win32gui"] = win32gui

    # 3) win32process
    win32process = types.ModuleType("win32process")

    def GetWindowThreadProcessId(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if inst:
            return (inst.tid, inst.pid)
        for ew in state.extra_windows:
            if int(ew["hwnd"]) == int(hwnd):
                return (int(ew.get("tid") or 1), int(ew.get("pid") or 0))
        return (0, 0)

    win32process.GetWindowThreadProcessId = GetWindowThreadProcessId
    sys.modules["win32process"] = win32process

    # 4) win32clipboard
    win32clipboard = types.ModuleType("win32clipboard")

    def OpenClipboard(hwnd=None):
        tid = threading.get_ident()
        state.enter_critical("clipboard", hwnd=hwnd, detail="OpenClipboard")
        if state.clipboard_owner_tid is not None and state.clipboard_owner_tid != tid:
            state.record_violation("clipboard", hwnd=hwnd, detail="OpenClipboard while owned by another thread")
        state.clipboard_owner_tid = tid
        state._clipboard_open_hwnd = int(hwnd) if hwnd else None

    def EmptyClipboard():
        with state._lock:
            state.clipboard_data = None
            state.clipboard_writer_tid = None
            state.clipboard_writer_hwnd = None
            state.clipboard_cleared_count += 1
        state.trace("clipboard_empty")

    def SetClipboardData(fmt, data):
        sz = len(data) if hasattr(data, "__len__") else 0
        tid = threading.get_ident()
        text_val = None
        if int(fmt) == 13:
            if isinstance(data, (bytes, bytearray)):
                text_val = bytes(data).decode("utf-16-le", errors="ignore").rstrip("\x00")
            else:
                text_val = str(data or "")
        with state._lock:
            writer_hwnd = state._clipboard_open_hwnd if state._clipboard_open_hwnd is not None else state.foreground_hwnd
            rec = {"format": int(fmt), "size": sz}
            if text_val is not None:
                rec["text"] = text_val
            state.clipboard_data = rec
            state.clipboard_writer_tid = tid
            state.clipboard_writer_hwnd = writer_hwnd
        if state.op_delay_s > 0:
            time.sleep(state.op_delay_s)
        state.trace("clipboard_set", format=int(fmt), size=sz, writer_hwnd=writer_hwnd, writer_tid=tid)

    def GetClipboardData(fmt):
        if state.clipboard_data and state.clipboard_data.get("format") == int(fmt):
            if int(fmt) == 13:
                return state.clipboard_data.get("text", "")
            return b""
        return None

    def IsClipboardFormatAvailable(fmt):
        return bool(state.clipboard_data and state.clipboard_data.get("format") == int(fmt))

    def CloseClipboard():
        state.clipboard_owner_tid = None
        state._clipboard_open_hwnd = None
        state.exit_critical("clipboard", hwnd=None)
        state.snapshot_state()

    win32clipboard.OpenClipboard = OpenClipboard
    win32clipboard.EmptyClipboard = EmptyClipboard
    win32clipboard.SetClipboardData = SetClipboardData
    win32clipboard.GetClipboardData = GetClipboardData
    win32clipboard.IsClipboardFormatAvailable = IsClipboardFormatAvailable
    win32clipboard.CloseClipboard = CloseClipboard
    sys.modules["win32clipboard"] = win32clipboard

    # 5) win32ui
    win32ui = types.ModuleType("win32ui")

    class _MockBmp:
        def __init__(self):
            self.w = 100
            self.h = 100

        def CreateCompatibleBitmap(self, dc, w, h):
            self.w = max(1, int(w))
            self.h = max(1, int(h))

        def GetInfo(self):
            return {"bmWidth": self.w, "bmHeight": self.h}

        def GetBitmapBits(self, as_bytes=True):
            return b"\xf0" * (self.w * self.h * 4)

    class _MockDC:
        def CreateCompatibleDC(self):
            return _MockDC()

        def SelectObject(self, bmp):
            return None

        def GetSafeHdc(self):
            return 1

        def DeleteDC(self):
            return None

    win32ui.CreateDCFromHandle = lambda hdc: _MockDC()
    win32ui.CreateBitmap = lambda: _MockBmp()
    sys.modules["win32ui"] = win32ui

    # 6) psutil
    psutil_mod = types.ModuleType("psutil")

    class _MockProc:
        def __init__(self, inst: SimInstance):
            self.pid = inst.pid
            pname = "WeChat.exe" if inst.client_type == "3x" else "Weixin.exe"
            self.info = {"pid": inst.pid, "name": pname, "exe": inst.exe}

        def name(self):
            return self.info["name"]

        def exe(self):
            return self.info["exe"]

    def process_iter(attrs=None):
        return [_MockProc(inst) for inst in state.instances]

    def pid_exists(pid):
        return int(pid) in state.by_pid

    psutil_mod.process_iter = process_iter
    psutil_mod.pid_exists = pid_exists
    psutil_mod.Process = lambda pid: _MockProc(state.by_pid[int(pid)])
    sys.modules["psutil"] = psutil_mod

    # 7) uiautomation
    auto_mod = types.ModuleType("uiautomation")

    def ControlFromHandle(hwnd):
        inst = state.by_hwnd.get(int(hwnd))
        if inst is None:
            return None
        return _MockWindowControl(state, inst)

    def SendKeys(keys, waitTime=0.05):
        inst = state.active_instance()
        hwnd = inst.hwnd if inst else None
        with state.critical("sendkeys", hwnd=hwnd, delay_s=state.send_delay_s, detail=keys):
            if inst is not None:
                state.check_foreground(inst, f"auto.SendKeys:{keys}")
                _handle_sendkeys(state, inst, keys)

    def GetRootControl():
        inst = state.active_instance()
        return _MockWindowControl(state, inst) if inst else None

    auto_mod.Control = _BaseMockControl
    auto_mod.WindowControl = _MockWindowControl
    auto_mod.GroupControl = _BaseMockControl
    auto_mod.ListControl = _BaseMockControl
    auto_mod.EditControl = _BaseMockControl
    auto_mod.ButtonControl = _BaseMockControl
    auto_mod.TextControl = _BaseMockControl
    auto_mod.PaneControl = _BaseMockControl
    auto_mod.DocumentControl = _BaseMockControl
    auto_mod.MenuItemControl = _BaseMockControl
    auto_mod.WalkControl = lambda *a, **kw: None
    auto_mod.ControlFromHandle = ControlFromHandle
    auto_mod.SendKeys = SendKeys
    auto_mod.GetRootControl = GetRootControl
    auto_mod.UIAutomationInitializerInThread = lambda: _NoopCtx()
    sys.modules["uiautomation"] = auto_mod

    # 8) Patch wechatauto.accessibility & wechatauto.db (import real package first!)
    import wechatauto  # noqa: E402
    import wechatauto.accessibility as _acc  # noqa: E402
    import wechatauto.db as _wxdb  # noqa: E402

    def fake_wake(hwnds, set_flag=True, verify=True):
        if isinstance(hwnds, int):
            hwnds = [hwnds]
        for h in hwnds or []:
            inst = state.by_hwnd.get(int(h))
            if inst is not None and set_flag:
                inst.gate_active = True
                state.trace("gate_wake", hwnd=inst.hwnd, account=inst.account)
        state.snapshot_state()
        return True

    _acc.wake = fake_wake
    if _acc._GATE_CACHE is None:
        _acc._GATE_CACHE = {}

    def fake_find_pids(self) -> List[int]:
        return [inst.pid for inst in state.instances]

    def fake_extract_master_key_from_cfg(pid: int):
        inst = state.by_pid.get(int(pid))
        if inst is None or not inst.master_key_hex:
            return None
        return (inst.master_key_hex, 0, inst.wxid)

    def fake_extract_keys_pid(self, pid: int, tested: set) -> Dict[str, bytes]:
        inst = state.by_pid.get(int(pid))
        if inst is None or not inst.master_key_hex:
            return {}
        try:
            return self.derive_keys_from_master(inst.master_key_hex)
        except Exception:
            return {}

    def fake_collect_key_candidates(self, pid: int, seen: set) -> set:
        inst = state.by_pid.get(int(pid))
        if inst is None or not inst.master_key_hex or not state.wxdir:
            return set()
        out = set()
        master = bytes.fromhex(inst.master_key_hex)
        for rel, path, _ in self._db_files:
            try:
                with open(path, "rb") as f:
                    page1 = f.read(_wxdb.PAGE_SZ)
                if len(page1) < _wxdb.PAGE_SZ:
                    continue
                cand = _wxdb._pbkdf2(master, page1[:16], self.KDF_ITER)
                if cand not in seen:
                    seen.add(cand)
                    out.add((cand, None))
            except OSError:
                continue
        return out

    _wxdb.WeChatDB._find_weixin_pids = fake_find_pids
    _wxdb.WeChatDB._extract_keys_pid = fake_extract_keys_pid
    _wxdb.WeChatDB._collect_key_candidates = fake_collect_key_candidates
    _wxdb.extract_master_key_from_cfg = fake_extract_master_key_from_cfg
    _wxdb._registry_data_dirs = lambda: []

    state.snapshot_state()
    return state


class _NoopCtx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def patch_wxdir_drives() -> None:
    """Disable real disk-drive scanning in backend/wxdir.py once imported."""
    try:
        import wxdir
        wxdir._drives = lambda: []
    except Exception:
        pass
