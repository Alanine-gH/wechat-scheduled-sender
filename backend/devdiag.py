# -*- coding: utf-8 -*-
"""开发者诊断日志与隐私脱敏模块。

提供只读、严格脱敏的后端错误堆栈、HTTP 请求流水与运行态槽位摘要，
确保开发者模式下绝不暴露用户微信账号（wxid/别名）、昵称、联系人、
消息正文、本机用户名路径、鉴权 token 或数据库密钥。
"""
from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, Iterable, List, Optional

_RE_WXID = re.compile(r"\bwxid_[A-Za-z0-9_-]{3,}\b")
_RE_ROOM = re.compile(r"\b[A-Za-z0-9_.-]+@(?:chatroom|openim)\b")
_RE_GH = re.compile(r"\bgh_[A-Za-z0-9_-]{3,}\b")
_RE_HEX_SECRET = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_RE_WIN_USER = re.compile(r"([A-Za-z]:\\Users\\)[^\\/\s\"']+", re.IGNORECASE)
_RE_UNIX_USER = re.compile(r"(/home/|/Users/)[^/\s\"']+")
_RE_QUERY_VAL = re.compile(r"([?&](?:account|target|username|name|manual|path|token)=)[^&\s\"']+")
_RE_LOG_ARROW = re.compile(r"(->\s*)[^\n\r|]+")
_RE_LOG_ACCT = re.compile(r"(（账号\s*)[^）]+(）)")
_RE_LOG_TARGET = re.compile(r"((?:中断于|发送成功[:：]|发送失败[:：]|目标[:：])\s*)[^\s|(\n\r]+")


def redact_text(
    text: Any,
    extra_secrets: Iterable[str] = (),
    data_dir: str = "",
    root_dir: str = "",
    token: str = "",
    max_len: int = 1200,
) -> str:
    """对日志、报错或堆栈文本做强制隐私脱敏。"""
    s = "" if text is None else str(text)
    if not s:
        return ""

    if token:
        s = s.replace(str(token), "<TOKEN>")
    if data_dir:
        s = s.replace(os.path.abspath(data_dir), "<DATA_ROOT>")
        s = s.replace(str(data_dir), "<DATA_ROOT>")
    if root_dir:
        s = s.replace(os.path.abspath(root_dir), "<APP_ROOT>")
        s = s.replace(str(root_dir), "<APP_ROOT>")

    # 最长优先替换，避免短串破坏长账号串
    secrets = sorted(
        {str(x).strip() for x in (extra_secrets or ()) if x and len(str(x).strip()) >= 2},
        key=len,
        reverse=True,
    )
    for sec in secrets:
        if sec in s:
            s = s.replace(sec, "<USER_INFO>")

    s = _RE_WXID.sub("<WXID>", s)
    s = _RE_ROOM.sub("<ROOM_ID>", s)
    s = _RE_GH.sub("<GH_ID>", s)
    s = _RE_HEX_SECRET.sub("<HEX_SECRET>", s)
    s = _RE_WIN_USER.sub(r"\1<USER>", s)
    s = _RE_UNIX_USER.sub(r"\1<USER>", s)
    s = _RE_QUERY_VAL.sub(r"\1<REDACTED>", s)
    s = _RE_LOG_ACCT.sub(r"\1<ACCOUNT>\2", s)
    s = _RE_LOG_ARROW.sub(r"\1<TARGET>", s)
    s = _RE_LOG_TARGET.sub(r"\1<TARGET>", s)

    if len(s) > max_len:
        s = s[:max_len] + "...(truncated)"
    return s


def sanitize_path(raw_path: str) -> str:
    """只保留 URL 路径，剥离查询参数值（防 ?account= 等泄露）。"""
    if not raw_path:
        return "/"
    base = raw_path.split("?", 1)[0]
    return base or "/"


class DevDiagnostics:
    """线程安全的脱敏诊断环形缓冲区。"""

    def __init__(self, max_errors: int = 60, max_requests: int = 80) -> None:
        self._lock = threading.RLock()
        self._started_at = time.time()
        self._errors: Deque[Dict[str, Any]] = deque(maxlen=max_errors)
        self._requests: Deque[Dict[str, Any]] = deque(maxlen=max_requests)

    def record_error(
        self,
        source: str,
        message: str,
        trace: str = "",
        **redact_kw: Any,
    ) -> None:
        item = {
            "ts": time.strftime("%H:%M:%S"),
            "source": str(source or "backend"),
            "message": redact_text(message, **redact_kw),
            "trace": redact_text(trace, max_len=2000, **redact_kw) if trace else "",
        }
        with self._lock:
            self._errors.append(item)

    def record_request(
        self,
        method: str,
        raw_path: str,
        status: int,
        elapsed_ms: float,
        error: str = "",
        **redact_kw: Any,
    ) -> None:
        item = {
            "ts": time.strftime("%H:%M:%S"),
            "method": str(method or "GET").upper(),
            "path": sanitize_path(raw_path),
            "status": int(status),
            "elapsed_ms": round(float(elapsed_ms), 1),
            "error": redact_text(error, **redact_kw) if error else "",
        }
        with self._lock:
            self._requests.append(item)

    def clear(self) -> None:
        with self._lock:
            self._errors.clear()
            self._requests.clear()

    def snapshot(
        self,
        rt: Any,
        *,
        app_version: str = "",
        python_version: str = "",
        extra_secrets: Iterable[str] = (),
        data_dir: str = "",
        root_dir: str = "",
        token: str = "",
    ) -> Dict[str, Any]:
        rk = dict(
            extra_secrets=extra_secrets,
            data_dir=data_dir,
            root_dir=root_dir,
            token=token,
        )
        slots_summary: List[Dict[str, Any]] = []
        raw_logs: List[Dict[str, Any]] = []
        reserving_cnt = 0
        is_running = False
        if rt is not None:
            with rt.lock:
                is_running = any(s["running"] for s in rt.slots.values())
                reserving_cnt = len(getattr(rt, "_reserving", ()))
                for idx, (_, s) in enumerate(rt.slots.items(), 1):
                    p = s.get("progress") or {}
                    slots_summary.append({
                        "slot": f"slot#{idx}",
                        "running": bool(s.get("running")),
                        "sent": int(p.get("sent") or 0),
                        "failed": int(p.get("failed") or 0),
                        "total": int(p.get("total") or 0),
                        "last_error": redact_text(s.get("last_error") or "", **rk),
                    })
                raw_logs = list(rt.logs[-60:])

        redacted_logs = [
            {
                "time": str(it.get("time") or ""),
                "level": str(it.get("level") or "INFO"),
                "msg": redact_text(it.get("msg") or "", **rk),
            }
            for it in raw_logs
        ]

        with self._lock:
            errors = [
                {
                    **e,
                    "message": redact_text(e.get("message") or "", **rk),
                    "trace": redact_text(e.get("trace") or "", max_len=2000, **rk),
                }
                for e in self._errors
            ]
            requests = [
                {
                    **r,
                    "error": redact_text(r.get("error") or "", **rk),
                }
                for r in self._requests
            ]

        return {
            "ok": True,
            "redacted": True,
            "version": app_version or "dev",
            "python_version": python_version,
            "uptime_seconds": round(time.time() - self._started_at, 1),
            "runtime": {
                "running": is_running,
                "active_slots": len(slots_summary),
                "reserving_count": reserving_cnt,
                "slots": slots_summary,
            },
            "recent_errors": errors,
            "recent_requests": requests,
            "recent_logs": redacted_logs,
        }
