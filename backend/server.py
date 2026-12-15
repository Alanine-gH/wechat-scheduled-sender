# -*- coding: utf-8 -*-
"""本地 HTTP 服务（标准库实现，零额外依赖）。

由 Electron 主进程拉起，也可单独运行（浏览器模式）。

接口：
  GET  /                     前端页面（浏览器模式）
  GET  /api/paths            各用户目录位置（都在安装目录下）
  GET  /api/accounts         本机所有微信账号
  GET  /api/contacts?account= 该账号的群聊 + 好友
  GET  /api/messages         当前消息池
  POST /api/messages         保存消息池
  POST /api/plan             生成当日计划（预览）
  POST /api/start            开始执行
  POST /api/stop             停止执行
  GET  /api/status           运行状态与日志
  GET  /api/wechat           微信窗口检测
  GET  /shots/<file>         截图

鉴权：Electron 模式会传入 --token，所有 /api/* 需带 X-Token 头；
      浏览器模式（无 token）不强制，方便本地调试。
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

# 兼容 embeddable / 隔离模式的 Python：
# 内置的 python._pth 会接管 sys.path，**不会**自动把脚本所在目录加进去，
# 于是下面 `import userdata` 这类同级模块就找不到了
# （实测报 ModuleNotFoundError: No module named 'userdata'）。
# 显式补一次，对普通 Python 无副作用（它本就已经在 sys.path 里）。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 必须在导入 sender / contacts 之前完成路径重定向
import userdata

userdata.configure(os.environ.get("WCS_DATA_ROOT"))

import autorun as autorun_mod  # noqa: E402
import backup as backup_mod  # noqa: E402
import campaign as campaign_mod  # noqa: E402
import contacts as contacts_mod  # noqa: E402
import devdiag as devdiag_mod  # noqa: E402
import doctor as doctor_mod  # noqa: E402
import failures as failures_mod  # noqa: E402
import guard as guard_mod  # noqa: E402
import housekeeping as house_mod  # noqa: E402
import inbox as inbox_mod  # noqa: E402
import leads as leads_mod  # noqa: E402
import media as media_mod  # noqa: E402
import myhistory as myhistory_mod  # noqa: E402
import planner  # noqa: E402
import report as report_mod  # noqa: E402
import scheduler  # noqa: E402
import settings as settings_mod  # noqa: E402
import targets as targets_mod  # noqa: E402
import update as update_mod  # noqa: E402
import wxdir  # noqa: E402
import sender  # noqa: E402
from sender import SendEngine, find_wechat_window, INTERACTION_LOCK  # noqa: E402

ROOT = userdata.data_root()
DATA_DIR = userdata.sub(userdata.DIR_DATA)
LOG_DIR = userdata.sub(userdata.DIR_LOGS)
SHOT_DIR = userdata.sub(userdata.DIR_SHOTS)
CACHE_DIR = userdata.sub(userdata.DIR_CACHE)
FRONTEND_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend"
)
DOCS_DIR = os.path.join(os.path.dirname(FRONTEND_DIR), "docs")
MANUAL_MD_NAME = "使用说明-给使用者.md"
MANUAL_PDF_NAME = "使用说明-给使用者.pdf"
MESSAGES_FILE = os.path.join(DATA_DIR, "messages.txt")
CAMPAIGN_FILE = os.path.join(DATA_DIR, "campaign.txt")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")

AUTH_TOKEN = ""   # 由 main() 注入

# 当前程序版本，由 main() 注入（Electron 传 app.getVersion()）。
# 浏览器模式/直接跑 server.py 未传 --version 时回退到 DEFAULT_APP_VERSION。
DEFAULT_APP_VERSION = "2.3.0"
APP_VERSION = DEFAULT_APP_VERSION


def read_mode() -> str:
    """读取用户选择的解析模式（line / separator）。"""
    m = settings_mod.get(DATA_DIR, "message_mode")
    if m in (planner.MODE_LINE, planner.MODE_SEPARATOR):
        return m
    return planner.MODE_LINE


def read_settings() -> dict:
    """全部设置（已与默认值合并）。"""
    return settings_mod.load(DATA_DIR)


def schedule_config() -> Dict[str, Any]:
    """调度相关设置的投影，给前端与计划生成用。"""
    s = settings_mod.load(DATA_DIR)
    return {
        "start_at": s["start_at"],
        "hook_delay_minutes": float(s["hook_delay_minutes"]),
        "weekly_cap": int(s["weekly_cap"]),
        "daily_cap": int(s["daily_cap"]),
        "run_cap": int(s["run_cap"]),
        "max_fail_streak": int(s["max_fail_streak"]),
        "interval_min": int(s["interval_min"]),
        "interval_max": int(s["interval_max"]),
        "cooldown_every": int(s["cooldown_every"]),
        "cooldown_seconds": int(s["cooldown_seconds"]),
        "retry_times": int(s["retry_times"]),
        "retry_delay_seconds": int(s["retry_delay_seconds"]),
        "verify_timeout": int(s["verify_timeout"]),
        "clear_input_before": bool(s["clear_input_before"]),
        "auto_enabled": bool(s["auto_enabled"]),
        "auto_check_seconds": int(s["auto_check_seconds"]),
        # auto_grace_minutes 必须在这里透出：due() 从这份投影里读它，
        # 漏掉的话会回落到 0（= 过点就不补跑），程序晚开一分钟就永远不发。
        "auto_grace_minutes": int(s["auto_grace_minutes"]),
        "inbox_auto_poll": bool(s["inbox_auto_poll"]),
        "inbox_poll_seconds": int(s["inbox_poll_seconds"]),
        # 清理与关键词也必须在这里透出：_housekeep() 从这份投影里读保留天数，
        # 漏掉会回落到 0（= 不清理），自动清理就永远不生效 ——
        # 实测就是这么发生的，是「健康自检」把它揪出来的。
        "log_keep_days": int(s["log_keep_days"]),
        "shot_keep_days": int(s["shot_keep_days"]),
        "hook_days": list(s["hook_days"]),
        "run_days": list(s["run_days"]),
        "enforce_window": bool(s["enforce_window"]),
        "send_window_start": s["send_window_start"],
        "send_window_end": s["send_window_end"],
    }


def write_settings(**kw) -> Dict[str, Any]:
    """保存设置，返回 ``{ok, saved, errors}``（校验失败的不写入）。"""
    return settings_mod.save(DATA_DIR, kw)


class Runtime:
    """全局运行时状态：聚合视图 + 按账号槽位。

    双微信需求前这里是全局单任务模型（一个 running/progress/thread），
    第二个账号 /api/start 会被 409 挡掉。现在每个账号一个槽位，
    各自独立 running/progress/logs/引擎线程；RT.running / RT.progress /
    RT.logs 保留为**聚合视图**（任一账号在跑 = running；progress = 各槽
    求和），这样 _send_one / _run_events 等几十处内部引用不用改。

    注意聚合的局限：日志聚合后各账号的进度百分比展示用的是全局总数，
    前端按账号展示时必须读 accounts[account]。
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.slots: Dict[str, Dict[str, Any]] = {}
        self._reserving: Set[str] = set()
        self._stop_reserved: Set[str] = set()
        self.plan = None
        self.logs: list = []
        # 执行线程绑定的槽位必须用 threading.local：HTTP 线程和多个
        # 发送线程并发，实例属性会让 A 线程的收尾写到 B 线程的槽位。
        self._tls = threading.local()
    # ---- 槽位管理 -------------------------------------------------
    def slot(self, account: Optional[str]) -> Dict[str, Any]:
        """取（并按需建）一个账号槽位。account=None 时用 '' 作主槽位。"""
        key = (account or "").strip()
        with self.lock:
            st = self.slots.get(key)
            if st is None:
                st = {
                    "account": key,
                    "running": False,
                    "thread": None,
                    "plan": None,
                    "started_at": None,
                    "progress": {"round": 0, "total_rounds": 0,
                                 "sent": 0, "total": 0, "failed": 0},
                    "logs": [],
                    "last_error": "",
                }
                self.slots[key] = st
            return st

    def slot_of_thread(self) -> Optional[Dict[str, Any]]:
        """当前线程绑定的槽位（无绑定返回 None，如 HTTP 线程）。"""
        return getattr(self._tls, "slot", None)

    def is_thread_running(self) -> bool:
        """当前线程槽位是否仍在运行；未绑定线程时退回聚合 RT.running。"""
        st = getattr(self._tls, "slot", None)
        if st is not None:
            with self.lock:
                return bool(st["running"])
        return self.running

    # ---- 聚合视图（兼容旧的 RT.running / RT.progress 引用）--------
    @property
    def running(self) -> bool:
        with self.lock:
            return any(s["running"] for s in self.slots.values())

    @running.setter
    def running(self, v: bool) -> None:
        # 兼容旧写法 RT.running = True/False：
        #   执行线程（已 bind_thread）→ 只动自己的槽位；
        #   未绑定线程（旧测试/外部控制）→ True 落到默认槽位 ''，
        #   False 关掉全部槽位（等价旧全局急停语义）。
        st = getattr(self._tls, "slot", None)
        if st is not None:
            with self.lock:
                st["running"] = bool(v)
            return
        if v:
            with self.lock:
                self.slot("")["running"] = True
        else:
            with self.lock:
                for s in self.slots.values():
                    s["running"] = False

    @property
    def progress(self) -> Dict[str, Any]:
        with self.lock:
            agg = {"round": 0, "total_rounds": 0, "sent": 0,
                   "total": 0, "failed": 0}
            for s in self.slots.values():
                for k in agg:
                    agg[k] += int(s["progress"].get(k) or 0)
            return agg

    def progress_add(self, key: str, delta: int = 1) -> None:
        """执行线程内对进度做 += ：必须写进本线程槽位。

        不能用 ``RT.progress["sent"] += 1``——getter 返回的是聚合的
        **临时副本**，加在副本上就丢了。执行线程已 bind_thread，
        这里直接写槽位。
        """
        st = getattr(self._tls, "slot", None)
        if st is not None:
            with self.lock:
                st["progress"][key] = int(st["progress"].get(key) or 0) + delta

    def progress_update(self, patch: Dict[str, Any]) -> None:
        """线程安全地更新当前线程槽位（未绑定时退回默认槽位）的进度字段。"""
        st = getattr(self._tls, "slot", None)
        with self.lock:
            tgt = st if st is not None else self.slot("")
            tgt["progress"].update(patch or {})

    @progress.setter
    def progress(self, v: Dict[str, Any]) -> None:
        st = getattr(self._tls, "slot", None)
        with self.lock:
            if st is not None:
                st["progress"].update(v or {})
            else:
                # 未绑定线程的旧写法：落到默认槽位
                self.slot("").get("progress", {}).update(v or {})

    @property
    def started_at(self):
        with self.lock:
            vals = [s["started_at"] for s in self.slots.values()
                    if s["running"] and s["started_at"]]
            return min(vals) if vals else None

    @started_at.setter
    def started_at(self, v) -> None:
        st = getattr(self._tls, "slot", None)
        with self.lock:
            if st is not None:
                st["started_at"] = v
            else:
                self.slot("")["started_at"] = v

    @property
    def thread(self):
        st = getattr(self._tls, "slot", None)
        with self.lock:
            return st["thread"] if st else None

    @thread.setter
    def thread(self, t) -> None:
        st = getattr(self._tls, "slot", None)
        with self.lock:
            if st is not None:
                st["thread"] = t
            else:
                self.slot("")["thread"] = t

    def try_reserve(self, account: Optional[str]) -> bool:
        """原子检查并占用启动锁（仅记入内部 _reserving 集合，不提前向 /api/status 暴露未启动槽位）。"""
        key = (account or "").strip()
        with self.lock:
            st = self.slots.get(key)
            if (st and st["running"]) or key in self._reserving:
                return False
            self._reserving.add(key)
            self._stop_reserved.discard(key)
            return True

    def try_reserve_many(self, accounts: List[Optional[str]]) -> Optional[str]:
        """全有或全无原子占用多个账号启动权；冲突返回首个冲突槽 key。"""
        keys = [(acc or "").strip() for acc in accounts]
        with self.lock:
            for key in keys:
                st = self.slots.get(key)
                if (st and st["running"]) or key in self._reserving:
                    return key
            for key in keys:
                self._reserving.add(key)
                self._stop_reserved.discard(key)
            return None

    def release_reserve(self, account: Optional[str]) -> None:
        key = (account or "").strip()
        with self.lock:
            self._reserving.discard(key)
            self._stop_reserved.discard(key)

    def finish_launch(self, account: Optional[str]) -> None:
        """线程退出收尾（即使 _run_plan 被单测 mock，也清理本线程的占位与 running 状态）。"""
        cur = threading.current_thread()
        key = (account or "").strip()
        with self.lock:
            st = self.slots.get(key)
            if st is not None and st.get("thread") is cur:
                st["running"] = False
                st["thread"] = None
                self._reserving.discard(key)
                self._stop_reserved.discard(key)

    def bind_thread(self, account: Optional[str]) -> Dict[str, Any]:
        """执行线程开头调用：把当前线程绑到某账号槽位。

        旧代码靠模块级 RT.running 判断「我在跑吗」，双账号并发时
        会互相踩（A 的收尾把 B 的 running 关掉）。线程局部绑定后，
        RT.running = False 只影响自己。
        """
        key = (account or "").strip()
        with self.lock:
            stopped = key in self._stop_reserved
            self._reserving.discard(key)
            self._stop_reserved.discard(key)
            st = self.slot(account)
            self._tls.slot = st
            st["running"] = not stopped
            st["started_at"] = time.time()
            return st

    def unbind_thread(self) -> None:
        st = getattr(self._tls, "slot", None)
        if st is not None:
            key = st.get("account", "")
            with self.lock:
                st["running"] = False
                st["thread"] = None
                self._reserving.discard(key)
                self._stop_reserved.discard(key)

    def running_of(self, account: Optional[str]) -> bool:
        key = (account or "").strip()
        with self.lock:
            st = self.slots.get(key)
            return bool(st and st["running"])

    def stop_account(self, account: Optional[str]) -> bool:
        """请求停某个账号；account 为空 = 全部。返回是否有账号被请求停止。"""
        with self.lock:
            if not (account or "").strip():
                hit = False
                for s in self.slots.values():
                    if s["running"]:
                        s["running"] = False
                        hit = True
                for key in list(self._reserving):
                    self._stop_reserved.add(key)
                    hit = True
                return hit
            key = (account or "").strip()
            s = self.slots.get(key)
            hit = False
            if s and s["running"]:
                s["running"] = False
                hit = True
            if key in self._reserving:
                self._stop_reserved.add(key)
                hit = True
            return hit

    def snapshot(self, account: Optional[str] = None) -> Dict[str, Any]:
        """/api/status 的 accounts 视图。account 给定则只看那一个。"""
        with self.lock:
            def view(s: Dict[str, Any]) -> Dict[str, Any]:
                return {
                    "running": s["running"],
                    "started_at": s["started_at"],
                    "progress": dict(s["progress"]),
                    "logs": list(s["logs"][-120:]),
                    "last_error": s["last_error"],
                }
            if account is not None:
                key = (account or "").strip()
                s = self.slots.get(key)
                return {key: view(s)} if s else {}
            return {k: view(s) for k, s in self.slots.items()}

    # ---- 日志：全局聚合 + 落槽位 ----------------------------------
    def log(self, level: str, msg: str, account: Optional[str] = None) -> None:
        item = {"time": time.strftime("%H:%M:%S"), "level": level, "msg": msg}
        st = getattr(self._tls, "slot", None)
        with self.lock:
            tgt = st if st is not None else (
                self.slots.get((account or "").strip()) if account else None)
            if tgt is not None:
                tgt["logs"].append(item)
                if len(tgt["logs"]) > 300:
                    tgt["logs"] = tgt["logs"][-300:]
            self.logs.append(item)
            if len(self.logs) > 500:
                self.logs = self.logs[-500:]
            try:
                os.makedirs(LOG_DIR, exist_ok=True)
                with open(os.path.join(LOG_DIR, "run-%s.log" % time.strftime("%Y%m%d")),
                          "a", encoding="utf-8") as f:
                    f.write("[%s] %-5s %s\n" % (item["time"], level, msg))
            except Exception:
                pass


RT = Runtime()
DEV_DIAG = devdiag_mod.DevDiagnostics()


def _dev_redact_kw() -> Dict[str, Any]:
    secrets: List[str] = []
    try:
        with RT.lock:
            for k in RT.slots:
                if k:
                    secrets.append(str(k))
    except Exception:
        pass
    try:
        for a in (contacts_mod.list_local_accounts() or []):
            for f in ("account", "wxid", "nickname"):
                v = a.get(f)
                if v:
                    secrets.append(str(v))
    except Exception:
        pass
    return {
        "extra_secrets": secrets,
        "data_dir": DATA_DIR,
        "root_dir": ROOT,
        "token": AUTH_TOKEN,
    }


def _slot_progress() -> Dict[str, Any]:
    """当前线程槽位的进度字典；未绑定（HTTP 线程等）回退主槽位 ''。"""
    st = getattr(RT._tls, "slot", None)
    return (st if st is not None else RT.slot(""))["progress"]

# 「我的群消息」过程接进统一运行日志（前端 #logs 面板 + run-YYYYMMDD.log）。
# 之前它只更新界面上那一行 pill，运行日志面板永远空着，用户以为没在跑。
myhistory_mod.JOB.log_sink = RT.log


def _safe(name: str) -> str:
    bad = '<>:"/\\|?*\n\r\t'
    out = "".join("_" if c in bad else c for c in str(name))
    return out[:40] or "target"


def _send_one(engine, display: str, wxid, text: str, shot_dir: str,
              pair: dict, kind: str = "main",
              kind_label: str = "", cfg: Optional[Dict[str, Any]] = None) -> str:
    """发一条（含重试）并记账，同时写投放日志。

    返回 ``"ok"`` / ``"fail"`` / ``"cancel"`` —— 调用方靠它判断
    是否触发「连续失败中止」或停止。用字符串而不是布尔值，
    是因为「失败」和「被取消」要区别对待：前者计数、后者立即停。
    """
    cfg = cfg or schedule_config()
    attempts = max(1, int(cfg.get("retry_times") or 0) + 1)
    retry_delay = float(cfg.get("retry_delay_seconds") or 3)

    # 截图存档可关（设置里「发送后自动截图存档」）。
    # 关掉后 shot_path 传 None，send_to 就完全跳过截图 —— 既不写盘也不抓画面。
    shot_path = None
    if bool(cfg.get("shot_enabled", True)):
        shot_path = os.path.join(
            shot_dir, time.strftime("%Y%m%d"),
            "r%02d_%s_%s.png" % (pair.get("index") or 1, time.strftime("%H%M%S"),
                                 _safe(display)),
        )

    res: Dict[str, Any] = {}
    ok = False

    # 有素材但没有文字时明确说出来。
    # 这类情况多半是「计划是消息池还空着时生成的」，事后补了文字却没重建计划，
    # 表现就是「设置了先发文字，结果只发了素材」，而且日志里看不出任何异常。
    if (pair.get("media_path") or "") and not (text or "").strip():
        RT.log("WARN", "%s：本条没有文字，只发素材"
                       "（若你本意是发文字，请重新生成计划预览）" % display)

    acc = (getattr(engine, "account", None) or "").strip()

    for attempt in range(attempts):
        if not RT.is_thread_running():
            return "cancel"
        if attempt == 0:
            RT.log("INFO", "正在发送 -> %s" % display)
        res = engine.send_to(wxid or display, text, display=display,
                             username=wxid, shot_path=shot_path,
                             media_path=pair.get("media_path") or None,
                             media_first=bool(pair.get("media_first", True)),
                             verify_timeout=float(cfg.get("verify_timeout") or 8),
                             clear_before=bool(cfg.get("clear_input_before", True)))
        if res.get("cancelled"):
            return "cancel"
        ok = bool(res.get("ok"))
        if ok:
            break
        if attempt < attempts - 1:
            RT.log("WARN", "发送失败，%.0f 秒后重试（第 %d/%d 次）-> %s：%s"
                   % (retry_delay, attempt + 1, attempts - 1, display,
                      res.get("error")))
            slept = 0.0
            while slept < retry_delay and RT.is_thread_running():
                time.sleep(min(1.0, retry_delay - slept))
                slept += 1.0
            if not RT.is_thread_running():
                return "cancel"

    # 投放日志：周报要靠它算「单群 7 条主文案 / 2-3 条钩子」的达成率
    try:
        try:
            report_mod.log_delivery(DATA_DIR, display, kind, ok, account=acc)
        except TypeError:
            report_mod.log_delivery(DATA_DIR, display, kind, ok)
    except Exception:
        pass

    if ok:
        RT.progress_add("sent")
        t = "已校验" if res.get("verified") or res.get("media_verified") else "未回读"
        extra = ""
        mp = pair.get("media_path")
        if mp:
            extra = " [素材 %s]" % os.path.basename(mp)
        if attempts > 1 and res.get("_retried"):
            extra += " [重试成功]"
        head = ("%s " % kind_label) if kind_label else ""
        RT.log("OK", "%s已发送 -> %s [%s]%s | %s"
               % (head, display, t, extra,
                  (text or "(仅素材)")[:24].replace("\n", " ")))
        # 发成功就按内容销账：这条以前失败过的话，待办自动消失
        try:
            try:
                failures_mod.resolve(DATA_DIR, display, kind, text,
                                      pair.get("media_path") or "", account=acc)
            except TypeError:
                failures_mod.resolve(DATA_DIR, display, kind, text,
                                      pair.get("media_path") or "")
        except Exception:
            pass
        return "ok"

    RT.progress_add("failed")
    RT.log("ERROR", "发送失败（已试 %d 次）-> %s : %s"
           % (attempts, display, res.get("error")))
    # 落盘登记，避免「程序一关就不知道哪些没发出去」
    try:
        try:
            failures_mod.add(DATA_DIR, display, kind, text,
                             media_path=pair.get("media_path") or "",
                             username=wxid or "", error=res.get("error") or "",
                             account=acc)
        except TypeError:
            failures_mod.add(DATA_DIR, display, kind, text,
                             media_path=pair.get("media_path") or "",
                             username=wxid or "", error=res.get("error") or "")
    except Exception:
        pass
    return "fail"


def _run_events(engine, plan: dict) -> List[str]:
    """按「绝对时间事件表」执行（内容编排模式）。

    事件已按时间排好序，逐条等到点再发。这样群 1 的钩子可以插在
    群 5 的主文案之前 —— 而不是把所有钩子堆到全部主文案之后。

    返回：**主文案发送成功**的目标列表（供每日/每周上限记账）。
    """
    events = plan.get("events") or []
    RT.progress_update({"total": len(events), "sent": 0, "failed": 0,
                        "total_rounds": 1, "round": 1})
    RT.log("INFO", "===== 内容编排模式：%d 个事件，起始 %s ====="
           % (len(events), plan.get("start_at")))

    cfg = schedule_config()
    # 连续失败中止：一条失败可能是偶发，连着失败通常是微信窗口出问题
    # 或账号被限制，继续发只是白费功夫还可能加重风控
    fail_streak_limit = int(cfg.get("max_fail_streak") or 0)
    # 冷却：一口气连发几十条最像机器人
    cooldown_every = int(cfg.get("cooldown_every") or 0)
    cooldown_seconds = float(cfg.get("cooldown_seconds") or 0)
    fail_streak = 0
    sent_streak = 0
    sent_main: List[str] = []

    for i, ev in enumerate(events):
        if not RT.is_thread_running():
            RT.log("WARN", "收到停止指令，终止执行")
            break
        # 等到事件时间点；等待期间可被停止打断
        # 注意：这里必须用 datetime.datetime 而不是 datetime ——
        # `import datetime` 拿到的是**模块**，模块上并没有 fromisoformat/now，
        # 直接 datetime.fromisoformat() 会抛 AttributeError；
        # 早期版本被 except 吞掉后 at 变成 None，整段等待被跳过，
        # 结果是所有事件连着发（实测钩子比计划早 29 秒落库）。
        try:
            at = datetime.datetime.fromisoformat(ev["at"])
        except Exception:
            at = None
        if at is not None:
            # 只报一次等待，不然每 2 秒一条会把日志刷爆
            announced = False
            while RT.is_thread_running():
                gap = (at - datetime.datetime.now()).total_seconds()
                if gap <= 0:
                    break
                if not announced and gap > 5:
                    announced = True
                    RT.log("INFO", "等待 %.0f 秒后发送 %s -> %s"
                           % (gap, {"main": "主文案", "hook": "钩子"}.get(
                               ev.get("kind") or "", ev.get("kind")),
                              ev.get("target")))
                time.sleep(min(2.0, max(0.2, gap)))
        if not RT.is_thread_running():
            break

        pair = {
            "index": 1,
            "target": ev.get("target"),
            "media_path": ev.get("media_path") or "",
            # 跟随事件自带的顺序设置（原来硬编码 True，界面选择被忽略）
            "media_first": bool(ev.get("media_first", True)),
        }
        wxid = ev.get("username") or (plan.get("username_of") or {}).get(ev.get("target") or "")
        kind = ev.get("kind") or "main"
        label = {"main": "[主文案]", "hook": "[钩子]"}.get(kind, "")
        status = _send_one(engine, ev.get("target") or "", wxid,
                           ev.get("text") or "", SHOT_DIR, pair,
                           kind=kind, kind_label=label, cfg=cfg)
        RT.progress_update({"round": 1})
        if status == "cancel":
            RT.log("WARN", "已停止：中断于 %s" % ev.get("target"))
            break

        if status == "ok":
            fail_streak = 0
            sent_streak += 1
            if kind == "main" and ev.get("target"):
                sent_main.append(ev["target"])
            # 冷却：每发满 N 条强制休息，打断「连续不断发送」的机器特征
            if cooldown_every > 0 and sent_streak >= cooldown_every:
                sent_streak = 0
                if i + 1 < len(events):
                    RT.log("INFO", "已连发 %d 条，休息 %.0f 秒"
                           % (cooldown_every, cooldown_seconds))
                    slept = 0.0
                    while slept < cooldown_seconds and RT.is_thread_running():
                        time.sleep(min(2.0, cooldown_seconds - slept))
                        slept += 2.0
        else:
            fail_streak += 1
            if fail_streak_limit > 0 and fail_streak >= fail_streak_limit:
                RT.log("ERROR", "连续失败 %d 条，已自动中止（可在设置里调整"
                                "「连续失败即中止」）" % fail_streak)
                break

        if i + 1 >= len(events) or not RT.is_thread_running():
            break
        time.sleep(1.2)
    return sent_main


def _housekeep(reason: str = "") -> Dict[str, Any]:
    """按保留天数回收截图与日志。

    只删自己产生的东西（shots/ 下的日期目录、delivery_log.jsonl），
    并把清单写进运行日志 —— 默默删掉的话，用户某天发现截图没了
    会以为是 bug。
    """
    sc = schedule_config()
    try:
        r = house_mod.run_all(DATA_DIR, SHOT_DIR,
                              int(sc.get("log_keep_days") or 0),
                              int(sc.get("shot_keep_days") or 0))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    files = r.get("total_files") or 0
    dropped = r.get("logs", {}).get("dropped") or 0
    if files or dropped:
        mb = (r.get("total_bytes") or 0) / 1048576.0
        RT.log("INFO", "清理%s：回收截图 %d 个文件（%.2f MB），"
                       "清理日志 %d 条" % (("（%s）" % reason) if reason else "",
                                        files, mb, dropped))
    return r


class InboxPoller:
    """自动轮询私聊：定时读库把新线索登记进线索表。

    为什么单独一个线程而不是塞进 AutoRunner：
    两者的触发条件完全不同（一个按「每天几点」、一个按「每隔几秒」），
    塞一起会让「该不该跑」的判断变成一团条件。
    """

    def __init__(self, data_dir: str, log) -> None:
        self.data_dir = data_dir
        self._log = log
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_poll = 0.0
        self.last_added = 0
        self.last_error = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="inbox-poller")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        if self._stop.wait(20):
            return
        while not self._stop.is_set():
            try:
                cfg = schedule_config()
                if cfg.get("inbox_auto_poll"):
                    st = settings_mod.load(self.data_dir)
                    r = inbox_mod.poll_new(
                        data_dir=self.data_dir,
                        need_keywords=st.get("keywords_need"),
                        hook_keywords=st.get("keywords_hook"),
                    )
                    if r.get("error"):
                        self.last_error = r["error"]
                    else:
                        items = r.get("items") or []
                        added = leads_mod.add_items(items, self.data_dir) \
                            if items else 0
                        self.last_poll = time.time()
                        self.last_added = added
                        self.last_error = ""
                        if added:
                            self._log("INFO", "自动轮询：新增 %d 条线索" % added)
            except Exception as exc:
                self.last_error = str(exc)
                self._log("ERROR", "自动轮询异常：%s" % exc)
            try:
                wait_s = float(schedule_config().get("inbox_poll_seconds") or 300)
            except Exception:
                wait_s = 300.0
            self._stop.wait(max(20.0, min(3600.0, wait_s)))

    def status(self) -> Dict[str, Any]:
        cfg = schedule_config()
        return {
            "thread_running": self.running,
            "enabled": bool(cfg.get("inbox_auto_poll")),
            "interval_seconds": cfg.get("inbox_poll_seconds"),
            "last_poll": self.last_poll,
            "last_added": self.last_added,
            "last_error": self.last_error,
        }


def _retry_run() -> bool:
    """补发：把失败的待办当成一份计划跑一遍（按账号路由，支持双微信）。

    复用内容编排那套事件执行器 —— 补发本质上就是「按时间表发一批消息」，
    没必要另写一条发送路径（两条路径迟早会跑偏）。
    发成功的条目会在 _send_one 里自动销账，仍失败的继续留在待办。
    """
    pend = failures_mod.pending(DATA_DIR)
    if not pend:
        RT.log("INFO", "没有待补发的失败记录")
        return False
    events = failures_mod.build_plan_items(DATA_DIR)
    if not events:
        RT.log("INFO", "没有待补发的失败记录")
        return False

    by_acc: Dict[Optional[str], List[Dict[str, Any]]] = {}
    for ev in events:
        acc = (ev.get("account") or "").strip() or None
        by_acc.setdefault(acc, []).append(ev)

    started_any = False
    for acc, acc_events in by_acc.items():
        if not RT.try_reserve(acc):
            RT.log("WARN", "补发[%s]：该账号已有任务在跑，跳过" % (acc or "默认"))
            continue
        launched = False
        try:
            if _live_window_for(acc) is None:
                RT.log("WARN", "补发[%s]：未找到微信窗口（可能未登录），跳过" % (acc or "默认"))
                continue
            by_name = {
                e.get("target"): e.get("username") or ""
                for e in acc_events if e.get("target")
            }
            plan = {
                "mode": "campaign",
                "events": acc_events,
                "targets": sorted({e["target"] for e in acc_events if e.get("target")}),
                "target_count": len({e["target"] for e in acc_events if e.get("target")}),
                "total_messages": len(acc_events),
                "main_count": sum(1 for e in acc_events if e["kind"] == "main"),
                "hook_count": sum(1 for e in acc_events if e["kind"] == "hook"),
                "username_of": by_name,
                "retry": True,
                "start_at": "补发",
            }
            if acc is None:
                RT.plan = plan
            RT.log("INFO", "开始补发%s %d 条失败记录"
                   % ("[%s]" % acc if acc else "", len(acc_events)))
            launched = _spawn_account_thread(plan, acc)
            if launched:
                started_any = True
        finally:
            if not launched:
                RT.release_reserve(acc)
    return started_any


def _auto_run(task: dict, run_now: bool = False) -> bool:
    """自动运行的执行入口：建计划 + 起线程跑。返回是否真的触发了执行。

    由 AutoRunner 调用。守护只负责判断「该不该跑」，建计划和发送在这里 ——
    这样 autorun 模块不依赖 server 的任何内部实现。

    双微信：task 里带 ``accounts=[{account, targets}, ...]`` 时逐账号
    各建一份计划并行执行（每账号独立引擎与槽位）；旧的单 targets 结构
    走 account=None 主槽位，行为不变。
    run_now=True：界面「立即跑一轮」，事件从当前时间开始排。
    """
    dual = task.get("accounts")
    if isinstance(dual, list) and dual:
        started_any = False
        for grp in dual:
            acc = (grp.get("account") or "").strip() or None
            entries = [t for t in (grp.get("targets") or []) if t.get("name")]
            if not entries:
                RT.log("WARN", "自动运行[%s]：目标名单为空，跳过" % (acc or "默认"))
                continue
            if not RT.try_reserve(acc):
                RT.log("WARN", "自动运行[%s]：该账号已有任务在跑，跳过"
                       % (acc or "默认"))
                continue
            launched = False
            try:
                plan = _build_auto_plan(entries, acc, run_now=run_now)
                if not plan:
                    continue
                with RT.lock:
                    if (acc or "").strip() in RT._stop_reserved:
                        continue
                _spawn_plan(plan, acc)
                with RT.lock:
                    s_cur = RT.slots.get((acc or "").strip())
                    launched = bool(s_cur and s_cur.get("thread") is not None)
                started_any = True
            finally:
                if not launched:
                    RT.release_reserve(acc)
        return started_any

    with RT.lock:
        if RT.running or not RT.try_reserve(None):
            return False
    launched = False
    try:
        entries = [t for t in (task.get("targets") or []) if t.get("name")]
        if not entries:
            RT.log("WARN", "自动运行：目标名单为空，跳过")
            return False
        plan = _build_auto_plan(entries, None, run_now=run_now)
        if not plan:
            return False
        with RT.lock:
            if "" in RT._stop_reserved:
                return False
        _spawn_plan(plan, None)
        with RT.lock:
            s_cur = RT.slots.get("")
            launched = bool(s_cur and s_cur.get("thread") is not None)
        return True
    finally:
        if not launched:
            RT.release_reserve(None)


def _build_auto_plan(entries: List[Dict[str, Any]],
                     account: Optional[str],
                     run_now: bool = False) -> Optional[Dict[str, Any]]:
    """为自动运行构建一份计划；失败/为空返回 None 并写日志。

    run_now=True（界面「立即跑一轮」）：start_at 取当前时间，
    事件从 now+20s 开始排 —— 不等每天设定的 20:00（那是到点自动
    运行的语义；run-now 是给用户验证配置用的，等 17 小时毫无意义）。
    """
    tag = "[%s]" % (account or "默认")

    live = _live_window_for(account)
    if live is None:
        RT.log("WARN", "自动运行%s：未找到%s的微信窗口（可能未登录），本轮跳过"
               % (tag, "账号 %s " % account if account else "微信"))
        return None

    cfg = schedule_config()
    if run_now:
        cfg = dict(cfg)
        cfg["start_at"] = datetime.datetime.now().strftime("%H:%M")
    camp = campaign_mod.load_campaign(CAMPAIGN_FILE)
    try:
        plan = planner.build_campaign_plan(
            targets=entries, campaign_obj=camp,
            start_at=cfg["start_at"],
            interval_min=cfg["interval_min"], interval_max=cfg["interval_max"],
            hook_delay_min=cfg["hook_delay_minutes"], hook_days=cfg["hook_days"],
            weekly_cap=cfg["weekly_cap"], daily_cap=cfg["daily_cap"],
            run_cap=cfg["run_cap"],
            enforce_window=cfg["enforce_window"],
            window_start=cfg["send_window_start"],
            window_end=cfg["send_window_end"],
            data_dir=DATA_DIR,
        )
    except Exception as exc:
        RT.log("ERROR", "自动运行%s建计划失败：%s" % (tag, exc))
        return None

    # 按名字绑 wxid，执行器靠它精确发送
    plan["username_of"] = {t["name"]: t.get("username") for t in entries}
    plan["auto"] = True

    if not plan.get("events"):
        why = plan.get("blocked_reason") or (
            "所有目标都达到上限" if plan.get("skipped_by_cap") else "没有可发的事件")
        RT.log("WARN", "自动运行%s：本轮没有要发的内容（%s）" % (tag, why))
        return None
    return plan


def _live_window_for(account: Optional[str]) -> Optional[int]:
    """账号 → 在线窗口 hwnd；account=None 时取任一在线窗口。

    指定 account 时严格走 PID 密码学绑定精确匹配：
    - 若 bind_wechat_instances 正常执行完毕且未命中该账号，返回 None
      （绝不能错误回退到另一个已登录账号的窗口！）；
    - 仅当 bind_wechat_instances 本身抛出异常，或外部账号源（如单测 mock 的
      list_local_accounts）把该账号标为 is_current=True 且与 bindings 无交集时，
      才回退到 find_wechat_window()。
    """
    try:
        if not account:
            return find_wechat_window()
        try:
            try:
                bindings = contacts_mod.bind_wechat_instances(restore=True, refresh=True)
            except TypeError:
                bindings = contacts_mod.bind_wechat_instances()
        except Exception:
            return find_wechat_window()
        for b in (bindings or []):
            if b.get("bound") and b.get("account") == account and b.get("hwnd"):
                return int(b["hwnd"])
        try:
            accs = contacts_mod.list_local_accounts()
            acc_map = {a.get("account"): a for a in (accs or []) if a.get("account")}
            ent = acc_map.get(account)
            if ent and ent.get("is_current") and not any(
                b.get("account") in acc_map for b in (bindings or []) if b.get("bound")
            ):
                return find_wechat_window()
        except Exception:
            pass
        return None
    except Exception:
        pass
    return None


def _launch_plan(plan: dict, account: Optional[str] = None) -> None:
    try:
        _run_plan(plan, account)
    finally:
        RT.finish_launch(account)


def _spawn_account_thread(plan: Dict[str, Any], account: Optional[str]) -> bool:
    """在已持启动占位的前提下启动执行线程；若期间收到停止请求则放弃启动。"""
    key = (account or "").strip()
    th = threading.Thread(target=_launch_plan, args=(plan, account), daemon=True)
    with RT.lock:
        if key in RT._stop_reserved:
            RT._reserving.discard(key)
            RT._stop_reserved.discard(key)
            return False
        st = RT.slot(account)
        st["running"] = True
        st["started_at"] = time.time()
        st["thread"] = th
    th.start()
    return True


def _spawn_plan(plan: Dict[str, Any], account: Optional[str]) -> None:
    """起一个执行线程跑 plan（自动运行/补发共用）。"""
    RT.log("INFO", "自动运行%s开始：%d 个事件，覆盖 %d 个目标"
           % ("[%s]" % account if account else "",
              plan["total_messages"], plan["target_count"]))
    _spawn_account_thread(plan, account)


AUTORUN = autorun_mod.AutoRunner(
    DATA_DIR,
    cfg_loader=schedule_config,
    run_fn=_auto_run,
    log=lambda lvl, msg: RT.log(lvl, msg),
    is_busy=lambda: RT.running,
)

INBOX_POLLER = InboxPoller(DATA_DIR, log=lambda lvl, msg: RT.log(lvl, msg))


def _extract_plan_targets(plan: Dict[str, Any]) -> List[Dict[str, str]]:
    extracted: List[Dict[str, str]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    u_map = plan.get("username_of") or {}
    if plan.get("mode") == "campaign" or plan.get("events"):
        for ev in (plan.get("events") or []):
            nm = str(ev.get("target") or "").strip()
            un = str(ev.get("username") or u_map.get(nm) or "").strip()
            k = (nm, un)
            if k not in seen_keys:
                seen_keys.add(k)
                extracted.append({"name": nm, "username": un})
    else:
        for rnd in (plan.get("assignments") or []):
            for pr in (rnd.get("pairs") or []):
                nm = str(pr.get("target") or "").strip()
                un = str(pr.get("username") or u_map.get(nm) or "").strip()
                k = (nm, un)
                if k not in seen_keys:
                    seen_keys.add(k)
                    extracted.append({"name": nm, "username": un})
    return extracted


def _prune_plan_targets(
    plan: Dict[str, Any],
    val: Dict[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    """按 validate_contacts 结果过滤并规范化 plan 中的 events / assignments。"""
    if not val.get("valid"):
        return copy.deepcopy(plan), False

    use_exact_input_map = all("input_username" in v for v in val["valid"])
    valid_by_input_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    valid_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
    valid_by_username: Dict[str, Dict[str, Any]] = {}
    invalid_no_u: Set[str] = set()
    valid_by_input: Dict[str, Dict[str, Any]] = {}
    valid_by_name: Dict[str, Dict[str, Any]] = {}
    if use_exact_input_map:
        for v in val["valid"]:
            k = (
                str(v.get("input_name") or "").strip(),
                str(v.get("input_username") or "").strip(),
            )
            if k not in valid_by_input_key:
                valid_by_input_key[k] = v
    else:
        valid_by_pair = {
            (v["name"], v["username"]): v for v in val["valid"]
        }
        valid_by_username = {
            v["username"]: v for v in val["valid"] if v.get("username")
        }
        invalid_no_u = {
            str(it.get("target") or "").strip()
            for it in val["invalid"]
            if not str(it.get("username") or "").strip()
        }
        for v in val["valid"]:
            inp = str(v.get("input_name") or "").strip()
            if inp and inp not in invalid_no_u and inp not in valid_by_input:
                valid_by_input[inp] = v
            nm_v = str(v.get("name") or "").strip()
            if nm_v and nm_v not in valid_by_name:
                valid_by_name[nm_v] = v
        for v in val["valid"]:
            for alt_k in ("remark", "nick_name"):
                alt_v = str(v.get(alt_k) or "").strip()
                if alt_v and alt_v not in valid_by_name:
                    valid_by_name[alt_v] = v

    def _resolve_valid(nm: str, un: str) -> Optional[Dict[str, Any]]:
        if use_exact_input_map:
            return valid_by_input_key.get((nm, un))
        if un:
            return valid_by_pair.get((nm, un)) or valid_by_username.get(un)
        if nm in invalid_no_u:
            return None
        return valid_by_input.get(nm) or valid_by_name.get(nm)

    pruned = copy.deepcopy(plan)
    u_map = pruned.get("username_of") or {}
    if pruned.get("mode") == "campaign" or pruned.get("events"):
        new_events = []
        for ev in (pruned.get("events") or []):
            nm = str(ev.get("target") or "").strip()
            un = str(ev.get("username") or u_map.get(nm) or "").strip()
            matched = _resolve_valid(nm, un)
            if matched is None:
                continue
            ev["target"] = matched["name"]
            ev["username"] = matched["username"]
            new_events.append(ev)
        pruned["events"] = new_events
        return pruned, bool(new_events)

    new_rounds = []
    total_pairs = 0
    for rnd in (pruned.get("assignments") or []):
        new_pairs = []
        for pr in (rnd.get("pairs") or []):
            nm = str(pr.get("target") or "").strip()
            un = str(pr.get("username") or u_map.get(nm) or "").strip()
            matched = _resolve_valid(nm, un)
            if matched is None:
                continue
            pr["target"] = matched["name"]
            pr["username"] = matched["username"]
            new_pairs.append(pr)
        if new_pairs:
            rnd["pairs"] = new_pairs
            new_rounds.append(rnd)
            total_pairs += len(new_pairs)
    pruned["assignments"] = new_rounds
    return pruned, total_pairs > 0


def _start_jobs(jobs: List[Dict[str, Any]],
                filter_invalid: bool = False) -> Tuple[int, Dict[str, Any]]:
    """jobs 契约的批量启动：先全量预检，通过后逐个起线程。

    预检包含：
      1. 同批 duplicate account 冲突（409）；
      2. 运行中账号冲突 RT.running_of(acc)（409）；
      3. 联系人可查性（validate_contacts，filter_invalid=True 时真正剔除无效条目，
         若无有效目标剩余则 400）；
      4. 在线窗口绑定（_live_window_for，未登录账号直接 400）。
    任何一个 job 失败 → 整体拒绝，一个线程都不启动。
    """
    if not isinstance(jobs, list) or not jobs:
        return 400, {"ok": False, "error": "jobs 为空"}

    seen_accounts: Set[Optional[str]] = set()
    parsed_jobs: List[Tuple[Optional[str], Dict[str, Any], bool]] = []
    for j in jobs:
        if not isinstance(j, dict):
            return 400, {"ok": False, "error": "jobs 元素必须是对象"}
        raw_plan = j.get("plan")
        if raw_plan is not None and not isinstance(raw_plan, dict):
            return 400, {"ok": False, "error": "job 计划格式非法"}
        plan = raw_plan or {}
        acc = (j.get("account") or plan.get("account") or "").strip() or None
        if acc in seen_accounts:
            return 409, {
                "ok": False,
                "error": "jobs 中包含重复账号：%s" % (acc or "默认"),
            }
        seen_accounts.add(acc)
        if not plan or not (plan.get("assignments") or plan.get("events")):
            return 400, {"ok": False,
                         "error": "job 计划为空（account=%s）" % (acc or "?")}
        parsed_jobs.append((acc, plan, bool(j.get("check_live", False))))

    accounts_to_reserve = [acc for acc, _, _ in parsed_jobs]
    conflict_key = RT.try_reserve_many(accounts_to_reserve)
    if conflict_key is not None:
        return 409, {
            "ok": False,
            "error": ("账号 %s 的任务已在运行中" % conflict_key)
            if conflict_key else "任务已在运行中",
        }

    unreleased: Set[Optional[str]] = set(accounts_to_reserve)
    try:
        prepared: List[Tuple[Optional[str], Dict[str, Any]]] = []
        all_invalid: List[Dict[str, Any]] = []
        for acc, plan, check_live in parsed_jobs:
            extracted = _extract_plan_targets(plan)
            val = contacts_mod.validate_contacts(
                acc,
                extracted,
                check_live_uia=check_live,
            )
            if val["invalid"] and not filter_invalid:
                return 400, {
                    "ok": False,
                    "error": val["summary"] or ("账号 %s 存在不可定位的联系人"
                                                % (acc or "?")),
                    "invalid": val["invalid"],
                }
            all_invalid.extend(val["invalid"])
            if not val["valid"]:
                return 400, {
                    "ok": False,
                    "error": "过滤无效联系人后没有可用目标：" + (val["summary"] or ""),
                    "invalid": val["invalid"],
                    "filtered_out": all_invalid,
                }
            pruned_plan, has_items = _prune_plan_targets(plan, val)
            if not has_items:
                return 400, {
                    "ok": False,
                    "error": "过滤无效联系人后计划为空",
                    "invalid": val["invalid"],
                    "filtered_out": all_invalid,
                }
            if _live_window_for(acc) is None:
                return 400, {
                    "ok": False,
                    "error": "未找到%s的微信窗口，请先登录微信"
                             % ("账号 %s " % acc if acc else "微信"),
                }
            prepared.append((acc, pruned_plan))

        started: List[Dict[str, Any]] = []
        for acc, plan in prepared:
            if acc is None:
                RT.plan = plan
            unreleased.discard(acc)
            ok_spawn = _spawn_account_thread(plan, acc)
            started.append({"account": acc, "ok": ok_spawn})

        return 200, {"ok": True, "started": started,
                     "filtered_out": all_invalid}
    finally:
        for acc in unreleased:
            RT.release_reserve(acc)


def _run_plan(plan: dict, account: Optional[str] = None,
              engine=None) -> None:
    """执行一份计划。account 给定时绑定该账号槽位并按账号建引擎。

    双账号并发是这次改造的核心：每个账号一个槽位（独立 running/progress/
    logs）+ 一个专属 interaction_lock（剪贴板/前台互斥仍跨实例全局，
    由 sender.INTERACTION_LOCK 兜底；实例锁让「等待间隔不互相阻塞」，
    引擎内的退避睡眠已在锁外，临界区仍互斥）。
    """
    st = RT.bind_thread(account)
    try:
        RT.log("INFO", "正在连接并准备%s微信窗口…" % (("账号 %s 的" % account) if account else ""))
        if engine is None:
            # 把「是否已请求停止」透给引擎：一次发送最长几十秒，
            # 只在两条之间判停止会导致「点了停止还在发」（实测停了还在跑 42 秒）。
            #
            # 锁的选择：必须用**全局** INTERACTION_LOCK，不能用 per-instance
            # 锁。ShowWindow / SetForegroundWindow / SendKeys 是 OS 全局
            # 副作用（前台窗口只有一根，剪贴板只有一块），两个引擎并发
            # 进入临界区会互相抢前台，E2E 的 CONCURRENCY_VIOLATION 监控
            # 会直接判违规。「等待间隔不互相阻塞」由「退避睡眠在锁外」
            # 保证（send_to/ensure_alive 已把 sleep 移出锁外），不需要
            # 靠分离锁来实现。
            _cfg_now = schedule_config()
            engine = SendEngine(
                account=account,
                interaction_lock=INTERACTION_LOCK,
                should_stop=lambda: not st["running"],
                silent_send=bool(_cfg_now.get("silent_send", True)),
                silent_hook=bool(_cfg_now.get("silent_hook", False)),
                log_fn=RT.log)
        wx_ver = (
            (sender.detect_wechat_version() or "未知")
            if type(engine).__name__ == "SendEngine" else "stub"
        )
        RT.log("INFO", "已连接微信窗口 hwnd=%s（%s微信 %s，软件 v%s）"
               % (engine.hwnd,
                  ("账号 %s，" % account) if account else "",
                  wx_ver,
                  APP_VERSION or "dev"))
        plan["_slot"] = st
        _execute_plan(engine, plan)
    except Exception as exc:
        RT.log("ERROR", "执行异常: %s" % exc)
        try:
            DEV_DIAG.record_error("runner", str(exc), traceback.format_exc(), **_dev_redact_kw())
        except Exception:
            pass
        with RT.lock:
            st["last_error"] = str(exc)
    finally:
        RT.unbind_thread()


def _execute_plan(engine, plan: dict) -> None:
    """真正跑计划（_run_plan 的执行体，便于引擎注入测试）。"""
    st = plan["_slot"]

    # 内容编排模式：按绝对时间事件表跑
    if plan.get("mode") == "campaign" and plan.get("events"):
        sent_main: List[str] = []
        try:
            sent_main = _run_events(engine, plan)
        except Exception as exc:
            RT.log("ERROR", "执行异常: %s" % exc)
        RT.log("INFO", "任务结束。成功 %d / 失败 %d" %
               (st["progress"]["sent"], st["progress"]["failed"]))
        # 记账供每日/每周上限统计。
        # 只记**主文案真的发成功**的群：按计划里所有目标一律记账会让
        # 失败的群也消耗额度，次数一多就莫名其妙被上限挡住。
        try:
            for t in sent_main:
                scheduler.record_sent(t, DATA_DIR, kind="main")
        except Exception:
            pass
        # 跑完顺手回收一次（截图是这次跑出来的，趁热清最省事）
        try:
            _housekeep("任务结束")
        except Exception:
            pass
        return

    rounds = plan.get("assignments") or []
    cfg = schedule_config()
    fail_streak_limit = int(cfg.get("max_fail_streak") or 0)
    fail_streak = 0
    total = sum(len(r["pairs"]) for r in rounds)
    with RT.lock:
        st["progress"].update({"total": total, "sent": 0, "failed": 0,
                               "total_rounds": len(rounds), "round": 0})

    for idx, rnd in enumerate(rounds):
        if not st["running"]:
            RT.log("WARN", "收到停止指令，终止执行")
            break
        with RT.lock:
            st["progress"]["round"] = rnd["index"]
        RT.log("INFO", "===== 第 %d 轮开始（%d 条）=====" % (rnd["index"], len(rnd["pairs"])))

        for pair in rnd["pairs"]:
            if not st["running"]:
                break

            # 相邻两次发送之间的随机等待（种子=日期，当天可复现）
            wait_s = float(pair.get("delay_seconds") or 0)
            if wait_s > 0:
                nxt = pair.get("target")
                RT.log("INFO", "等待 %d 秒后发送 -> %s" % (int(round(wait_s)), nxt))
                slept = 0.0
                while slept < wait_s and st["running"]:
                    time.sleep(min(2.0, wait_s - slept))
                    slept += 2.0
                if not st["running"]:
                    break

            display = pair.get("target")
            wxid = pair.get("username")
            text = pair.get("text")
            pair = dict(pair, index=rnd["index"])
            status = _send_one(engine, display, wxid, text, SHOT_DIR, pair)
            if status == "cancel":
                RT.log("WARN", "已停止：中断于 %s" % display)
                break
            # 老模式也要遵守「连续失败中止」，否则一个打不开的群会一路失败到底
            if status == "fail":
                fail_streak += 1
                if fail_streak_limit > 0 and fail_streak >= fail_streak_limit:
                    RT.log("ERROR", "连续失败 %d 条，已自动中止" % fail_streak)
                    break
            else:
                fail_streak = 0
            if st["running"]:
                time.sleep(1.2)

    RT.log("INFO", "任务结束。成功 %d / 失败 %d" %
           (st["progress"]["sent"], st["progress"]["failed"]))


class Handler(BaseHTTPRequestHandler):
    server_version = "WeChatSender/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Electron 以 file:// 加载界面，需要允许跨源访问本服务
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _authed(self) -> bool:
        """校验 token；未配置 token（浏览器模式）时放行。"""
        if not AUTH_TOKEN:
            return True
        got = self.headers.get("X-Token") or ""
        if not got:
            q = parse_qs(urlparse(self.path).query)
            got = (q.get("token") or [""])[0]
        return got == AUTH_TOKEN

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain; charset=utf-8")

    def _json(self, obj, code=200):
        try:
            raw_path = getattr(self, "path", "") or ""
            if raw_path.startswith("/api/") and not raw_path.startswith("/api/dev/"):
                t0 = getattr(self, "_req_t0", None)
                ms = (time.perf_counter() - t0) * 1000.0 if t0 is not None else 0.0
                err = ""
                if code >= 400 and isinstance(obj, dict):
                    err = str(obj.get("error") or obj.get("summary") or "")
                DEV_DIAG.record_request(
                    getattr(self, "command", "GET"),
                    raw_path,
                    code,
                    ms,
                    error=err,
                    **_dev_redact_kw(),
                )
        except Exception:
            pass
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), ctype)
        except Exception:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def _download_logs_zip(self):
        """打包近期运行日志、Electron 日志与环境摘要（含微信版本号）为 zip 下载。"""
        import io
        import platform
        import zipfile

        buf = io.BytesIO()
        wx_ver = "未知"
        try:
            wx_ver = sender.detect_wechat_version() or "未知"
        except Exception:
            pass
        wins = []
        try:
            wins = sender.find_wechat_windows(restore=False, include_iconic=True)
        except Exception:
            wins = []
        summary = [
            "app_version: %s" % (APP_VERSION or "dev"),
            "python_version: %s" % sys.version.split()[0],
            "os: %s" % platform.platform(),
            "wechat_version: %s" % wx_ver,
            "wechat_windows_count: %d" % len(wins),
            "wechat_windows: %s" % json.dumps(wins, ensure_ascii=False),
            "data_dir: %s" % DATA_DIR,
            "log_dir: %s" % LOG_DIR,
            "generated_at: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        ]
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("env_summary.txt", ("\n".join(summary) + "\n").encode("utf-8"))
            try:
                snap = DEV_DIAG.snapshot(
                    RT,
                    app_version=APP_VERSION or "dev",
                    python_version=sys.version.split()[0],
                    **_dev_redact_kw(),
                )
                zf.writestr("devdiag_report.json",
                            json.dumps(snap, ensure_ascii=False, indent=2).encode("utf-8"))
            except Exception:
                pass
            if os.path.isdir(LOG_DIR):
                try:
                    entries = sorted(
                        (fn for fn in os.listdir(LOG_DIR) if fn.endswith((".log", ".txt"))),
                        key=lambda fn: os.path.getmtime(os.path.join(LOG_DIR, fn)),
                        reverse=True,
                    )
                    run_logs = [fn for fn in entries if fn.startswith("run-")][:3]
                    other_logs = [fn for fn in entries if not fn.startswith("run-")][:5]
                    for fn in run_logs + other_logs:
                        fp = os.path.join(LOG_DIR, fn)
                        if os.path.isfile(fp) and os.path.getsize(fp) <= 5 * 1024 * 1024:
                            zf.write(fp, arcname="logs/" + fn)
                except Exception:
                    pass
        data = buf.getvalue()
        fname = "WeChatSender-logs-%s.zip" % time.strftime("%Y%m%d-%H%M%S")
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % fname)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass
        except FileNotFoundError:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_GET(self):
        self._req_t0 = time.perf_counter()
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        try:
            if p.startswith("/api/") and not self._authed():
                return self._json({"error": "unauthorized"}, 401)
            if p in ("/", "/index.html"):
                return self._file(os.path.join(FRONTEND_DIR, "index.html"),
                                  "text/html; charset=utf-8")
            # 前端静态资源（设置页拆出去后需要：settings.html / common.css / common.js）
            # 只放行 frontend/ 下这几种扩展名，且拒绝任何带 .. 的路径 ——
            # 简单白名单比「按路径拼接再信任」安全得多。
            if p.startswith("/") and not p.startswith("/api/") \
                    and not p.startswith("/shots/"):
                rel = p.lstrip("/")
                # 只接受纯文件名：拒绝 ..、正斜杠、反斜杠、盘符冒号（Windows 下
                # os.path.join(FRONTEND_DIR, "C:\\x.js") 会直接丢掉前缀 → 目录逃逸）。
                if (rel and ".." not in rel and "/" not in rel
                        and "\\" not in rel and ":" not in rel
                        and "\x00" not in rel):
                    name, ext = os.path.splitext(rel)
                    ctype = {".html": "text/html; charset=utf-8",
                             ".css": "text/css; charset=utf-8",
                             ".js": "application/javascript; charset=utf-8"}.get(ext.lower())
                    if ctype:
                        full = os.path.join(FRONTEND_DIR, rel)
                        try:
                            base_real = os.path.realpath(FRONTEND_DIR)
                            full_real = os.path.realpath(full)
                            inside = os.path.commonpath([base_real, full_real]) == base_real
                        except Exception:
                            inside = False
                        if inside and os.path.isfile(full):
                            return self._file(full, ctype)
            if p == "/api/paths":
                return self._json(userdata.describe())
            if p == "/api/accounts":
                return self._json({"accounts": contacts_mod.list_local_accounts()})
            if p == "/api/contacts":
                acc = (q.get("account") or [None])[0]
                check_live = (q.get("check_live") or ["0"])[0].lower() in ("1", "true", "yes")
                return self._json(contacts_mod.get_contacts(acc, check_live_uia=check_live))
            if p == "/api/messages":
                return self._json(planner.load_messages_detail(MESSAGES_FILE, read_mode()))
            if p == "/api/status":
                return self._json({"running": RT.running,
                                   "progress": RT.progress,
                                   "accounts": RT.snapshot(),
                                   "logs": RT.logs[-120:]})
            if p == "/api/wechat":
                # 双微信契约：instances 列出全部在线窗口及其账号绑定。
                # ok=True 表示「检测流程本身成功」——0 个窗口也算成功
                # （found=False / count=0），这样前端和测试能区分
                # 「检测失败」和「确实没登录」。
                try:
                    try:
                        insts = contacts_mod.bind_wechat_instances(restore=False)
                    except TypeError:
                        insts = contacts_mod.bind_wechat_instances()
                    for it in insts:
                        it["running"] = RT.running_of(it.get("account"))
                    ok = True
                    err = ""
                except Exception as exc:
                    insts, ok, err = [], True, str(exc)
                live = [i for i in insts if i.get("hwnd")]
                return self._json({
                    "ok": ok, "error": err,
                    "found": bool(live),
                    "count": len(live),
                    "hwnd": live[0]["hwnd"] if live else None,
                    "instances": insts,
                })
            if p == "/api/campaign":
                # 内容编排预览：各天引导语、正文、钩子 + 当前调度配置 + 本周计数
                detail = campaign_mod.load_campaign_detail(CAMPAIGN_FILE)
                detail.update(schedule_config())
                detail["week"] = scheduler.week_key()
                detail["state"] = scheduler.load_state(DATA_DIR).get(
                    "weekly", {}).get(scheduler.week_key(), {})
                return self._json({"ok": True, **detail})
            if p == "/api/schedule":
                # 读取当前调度配置
                return self._json({"ok": True, **schedule_config()})
            if p == "/api/settings":
                # 全部设置：当前值 + 表单描述（分组）
                return self._json({"ok": True, **settings_mod.describe(DATA_DIR)})
            if p == "/api/auto":
                # 自动运行状态：该不该跑、为什么、上次结果、已保存的目标
                return self._json({"ok": True, **AUTORUN.status()})
            if p == "/api/doctor":
                # 健康自检：一次把依赖链上的关键点全查一遍
                sc = schedule_config()
                acc = (q.get("account") or [None])[0]
                return self._json({"ok": True, **doctor_mod.run(
                    DATA_DIR, SHOT_DIR, acc,
                    int(sc.get("shot_keep_days") or 0))})
            if p == "/api/failures":
                # 查看待补发的失败记录（GET 读接口，必须放在 do_GET）
                return self._json({"ok": True,
                                   "items": failures_mod.pending(DATA_DIR),
                                   "stats": failures_mod.stats(DATA_DIR)})
            if p == "/api/backup":
                # 已有备份列表
                return self._json({"ok": True,
                                   "backups": backup_mod.list_backups(DATA_DIR),
                                   "files": list(backup_mod.BACKUP_FILES)})
            if p == "/api/app":
                # 程序自身信息：版本号、发布页、备用下载渠道（百度网盘）。
                st = settings_mod.load(DATA_DIR)
                return self._json({
                    "ok": True,
                    "version": APP_VERSION or DEFAULT_APP_VERSION,
                    "repo": update_mod.REPO,
                    "releases_url": update_mod.RELEASES_PAGE,
                    "pan_url": str(st.get("pan_url") or ""),
                    "pan_code": str(st.get("pan_code") or ""),
                    "shot_enabled": bool(st.get("shot_enabled", True)),
                    "data_root": ROOT,
                    "updates_dir": os.path.join(ROOT, "updates"),
                })
            if p == "/api/manual":
                md_path = os.path.join(DOCS_DIR, MANUAL_MD_NAME)
                pdf_path = os.path.join(DOCS_DIR, MANUAL_PDF_NAME)
                if not os.path.isfile(md_path):
                    return self._json({"ok": False, "error": "未找到使用说明文件"}, 404)
                with open(md_path, "r", encoding="utf-8") as f:
                    text = f.read()
                return self._json({
                    "ok": True,
                    "markdown": text,
                    "has_pdf": os.path.isfile(pdf_path),
                    "version": APP_VERSION or DEFAULT_APP_VERSION,
                })
            if p == "/api/manual/pdf":
                pdf_path = os.path.join(DOCS_DIR, MANUAL_PDF_NAME)
                if not os.path.isfile(pdf_path):
                    return self._json({"ok": False, "error": "未找到 PDF 使用手册"}, 404)
                with open(pdf_path, "rb") as f:
                    return self._send(200, f.read(), "application/pdf")
            if p == "/api/myhistory/status":
                return self._json({"ok": True, **myhistory_mod.status()})
            if p == "/api/myhistory/self":
                # 只读：预先展示「自动识别到本人在各群叫什么」，用户零操作即可确认。
                # 不传 nickname 也能用；with_db=False 避免为了预览去开库。
                nick = (q.get("nickname") or [""])[0]
                try:
                    import contacts as C
                    per = myhistory_mod.group_display_names(C.get_db())
                    glob = myhistory_mod.global_self_names(C.get_db())
                except Exception:
                    per, glob = {}, []
                return self._json({
                    "ok": True, "global_names": glob,
                    "candidates": myhistory_mod.self_candidates(
                        DATA_DIR, nick, with_db=False) + glob,
                    "groups": [{"username": k, "names": v[:3]}
                               for k, v in per.items()],
                    "group_count": len(per)})
            if p == "/api/wxdir":
                # 微信数据目录诊断。?manual=xxx 可以先试一个候选路径再决定要不要保存。
                manual = (q.get("manual") or [""])[0]
                if not manual:
                    manual = str(settings_mod.get(DATA_DIR, "wechat_db_dir") or "")
                return self._json({"ok": True, **wxdir.diagnose(manual)})
            if p == "/api/update/check":
                # 查 GitHub 最新正式版并与当前版本比较。
                # 允许 ?refresh=1 绕过 5 分钟缓存（用户手点「再查一次」时用）。
                refresh = (q.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                if not APP_VERSION:
                    return self._json({
                        "ok": False,
                        "error": "拿不到当前版本号（未以桌面版启动），无法比较",
                        "url": update_mod.RELEASES_PAGE,
                    })
                return self._json(update_mod.check(APP_VERSION, use_cache=not refresh))
            if p == "/api/update/download/status":
                return self._json({"ok": True, **update_mod.download_status()})
            if p == "/api/notify/pending":
                # 待弹通知的高意向线索（前端轮询这个）
                st = settings_mod.load(DATA_DIR)
                enabled = bool(st.get("lead_notify"))
                items = leads_mod.pending_notify(DATA_DIR, 5) if enabled else []
                return self._json({
                    "ok": True, "enabled": enabled,
                    "interval": int(st.get("lead_notify_seconds") or 60),
                    "items": items, "count": len(items),
                })
            if p == "/api/targets":
                # 目标投放状态（暂停/降频），以及报告给出的砍群建议
                return self._json({
                    "ok": True,
                    "targets": targets_mod.describe(DATA_DIR),
                    "modes": [{"key": m, "cn": targets_mod.MODE_CN[m]}
                              for m in targets_mod.MODES],
                    "cut_candidates": report_mod.weekly_report(
                        DATA_DIR).get("cut_candidates") or [],
                })
            if p == "/api/report":
                # 周报：投放量 + 线索量 + 6 项 KPI + 砍群建议
                return self._json({"ok": True, **report_mod.weekly_report(DATA_DIR)})
            if p == "/api/inbox":
                # 接收状态：各会话游标 + 自动轮询状态
                st = inbox_mod.load_state(DATA_DIR)
                chats = st.get("chats") or {}
                return self._json({
                    "ok": True,
                    "chats": len(chats),
                    "detail": {v.get("name") or k: v.get("cursor")
                               for k, v in chats.items()},
                    "poller": INBOX_POLLER.status(),
                })
            if p == "/api/leads":
                # 线索表：列表 + 统计（可按状态/意图过滤）
                status = (q.get("status") or [None])[0]
                intent = (q.get("intent") or [None])[0]
                limit = int((q.get("limit") or ["200"])[0] or 200)
                return self._json({
                    "ok": True,
                    "leads": leads_mod.list_leads(DATA_DIR, status=status,
                                                  intent=intent, limit=limit),
                    "stats": leads_mod.stats(DATA_DIR),
                    "statuses": [{"key": k, "cn": leads_mod.STATUS_CN[k]}
                                 for k in leads_mod.STATUSES],
                })
            if p == "/api/dev/diagnostics":
                return self._json(DEV_DIAG.snapshot(
                    RT,
                    app_version=APP_VERSION or "dev",
                    python_version=sys.version.split()[0],
                    **_dev_redact_kw(),
                ))
            if p == "/api/logs/download":
                return self._download_logs_zip()
            if p == "/api/eula":
                eula_path = os.path.join(DATA_DIR, "eula_accepted.json")
                accepted = False
                info = {}
                try:
                    if os.path.isfile(eula_path):
                        with open(eula_path, "r", encoding="utf-8") as f:
                            info = json.load(f) or {}
                        accepted = bool(info.get("accepted"))
                except Exception:
                    accepted = False
                return self._json({"ok": True, "accepted": accepted, **info})
            if p.startswith("/shots/"):
                rel = os.path.normpath(p[len("/shots/"):]).replace("..", "")
                return self._file(os.path.join(SHOT_DIR, rel), "image/png")
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as exc:
            tb = traceback.format_exc()
            try:
                DEV_DIAG.record_error("GET " + p, str(exc), tb, **_dev_redact_kw())
            except Exception:
                pass
            return self._json({"error": str(exc), "trace": tb}, 500)

    def do_POST(self):
        self._req_t0 = time.perf_counter()
        p = urlparse(self.path).path
        body = self._read_json()
        try:
            if p.startswith("/api/") and not self._authed():
                return self._json({"error": "unauthorized"}, 401)
            if p == "/api/messages":
                # 优先按原始文本保存（保留多行消息的换行）；
                # 兼容旧的 {messages: [...]} 调用方式。
                os.makedirs(DATA_DIR, exist_ok=True)
                mode = body.get("mode")
                if mode in (planner.MODE_LINE, planner.MODE_SEPARATOR):
                    write_settings(message_mode=mode)
                else:
                    mode = read_mode()
                if "text" in body:
                    raw = str(body.get("text") or "")
                else:
                    msgs_in = body.get("messages") or []
                    # 用 --- 连接，避免把多行消息压成一行
                    raw = ("\n%s\n" % planner.MESSAGE_SEPARATOR).join(
                        str(m) for m in msgs_in
                    )
                    if raw:
                        raw += "\n"
                if raw and not raw.endswith("\n"):
                    raw += "\n"
                with open(MESSAGES_FILE, "w", encoding="utf-8") as f:
                    f.write(raw)
                detail = planner.load_messages_detail(MESSAGES_FILE, mode)
                return self._json({"ok": True, "count": detail["count"],
                                   "mode": detail["mode"]})

            if p == "/api/contacts/validate":
                body = body or {}
                raw_targets = body.get("targets")
                if raw_targets is None:
                    raw_targets = []
                res = contacts_mod.validate_contacts(
                    body.get("account"),
                    raw_targets,
                    check_live_uia=bool(body.get("check_live", False)),
                )
                return self._json(res, 200)

            if p == "/api/plan":
                body = body or {}
                msgs = planner.load_messages(MESSAGES_FILE, read_mode())
                raw_targets = body.get("targets")
                account = body.get("account")
                filter_invalid = bool(body.get("filter_invalid", False))
                check_live = bool(body.get("check_live", False))

                if raw_targets is None or (isinstance(raw_targets, (list, tuple)) and len(raw_targets) == 0):
                    return self._json({
                        "ok": False,
                        "error": "请先选择至少一个目标",
                        "invalid": [],
                    }, 400)
                if not isinstance(raw_targets, (list, tuple)):
                    val_err = contacts_mod.validate_contacts(
                        account, raw_targets, check_live_uia=check_live
                    )
                    return self._json({
                        "ok": False,
                        "error": val_err["summary"],
                        "invalid": val_err["invalid"],
                    }, 400)

                val = contacts_mod.validate_contacts(
                    account, raw_targets, check_live_uia=check_live
                )
                if val["invalid"] and not filter_invalid:
                    return self._json({
                        "ok": False,
                        "error": val["summary"],
                        "invalid": val["invalid"],
                    }, 400)
                if not val["valid"]:
                    return self._json({
                        "ok": False,
                        "error": "过滤无效联系人后没有可用目标：" + val["summary"],
                        "invalid": val["invalid"],
                        "filtered_out": val["invalid"],
                    }, 400)

                valid_entries = [
                    {
                        "name": v["name"],
                        "username": v["username"],
                        "kind": v.get("kind") or "",
                    }
                    for v in val["valid"]
                ]
                target_names = [v["name"] for v in valid_entries]

                # 合规校验：方案风控 1 要求群内不得出现违规开票暗示。
                # 在生成计划时就拦，别等发出去才发现。
                # 编排模式还要带上引导语与钩子（它们也是要发出去的内容）。
                check_items = [("消息池", m) for m in msgs]
                if body.get("campaign"):
                    camp_chk = campaign_mod.load_campaign(
                        body.get("campaign_file") or CAMPAIGN_FILE)
                    for k in campaign_mod.WEEKDAY_KEYS:
                        g = camp_chk.guides.get(k) or ""
                        if g:
                            check_items.append(
                                ("引导语(%s)" % campaign_mod.weekday_cn(k), g))
                    for i, h in enumerate(camp_chk.hooks or [], 1):
                        check_items.append(("钩子%d" % i, h))
                guard_hits = guard_mod.check_many(check_items)
                if not guard_hits["ok"]:
                    return self._json({
                        "ok": False, "error": "内容命中违规措辞，已拦下",
                        "guard": guard_hits}, 400)
                # 素材：按界面配置收集，再按目标轮转分配
                media_spec = body.get("media") or {}
                media_items = []
                media_by_target: Dict[str, List[str]] = {}
                if media_spec and target_names:
                    try:
                        media_items = media_mod.collect(media_spec)
                    except Exception:
                        media_items = []
                    if media_items:
                        mode = (media_spec.get("assign_mode") or "rotate").lower()
                        seed = None
                        if mode == "shuffle":
                            seed = int(time.strftime("%Y%m%d"))
                        assign = media_mod.assign(
                            media_items, target_names, mode=mode, seed=seed
                        )
                        media_by_target = {
                            k: [x.path for x in v] for k, v in assign.items()
                        }
                cfg = schedule_config()
                raw_min = body.get("interval_min")
                raw_max = body.get("interval_max")
                i_min_in = raw_min if raw_min is not None else cfg["interval_min"]
                i_max_in = raw_max if raw_max is not None else cfg["interval_max"]
                ok_iv, i_min, i_max, err_iv = settings_mod.validate_interval_bounds(
                    i_min_in, i_max_in
                )
                if not ok_iv:
                    return self._json({"ok": False, "error": err_iv}, 400)
                assert i_min is not None and i_max is not None

                # ── 内容编排模式：绝对时间 + 双波次剧本 ──
                # body.campaign = true 时走这条；否则仍走原来的「轮次 + 相对间隔」
                if body.get("campaign"):
                    camp_path = body.get("campaign_file") or CAMPAIGN_FILE
                    camp = campaign_mod.load_campaign(camp_path)
                    # body 里的值优先，没给就用配置里的
                    start_at = body.get("start_at") or cfg["start_at"]
                    hook_delay = float(body.get("hook_delay_min")
                                       or cfg["hook_delay_minutes"])
                    hook_days = body.get("hook_days") or cfg["hook_days"]
                    weekly_cap = int(body.get("weekly_cap")
                                     if body.get("weekly_cap") is not None
                                     else cfg["weekly_cap"])
                    daily_cap = int(body.get("daily_cap")
                                    if body.get("daily_cap") is not None
                                    else cfg["daily_cap"])
                    run_cap = int(body.get("run_cap")
                                  if body.get("run_cap") is not None
                                  else cfg["run_cap"])
                    run_days = body.get("run_days") or cfg.get("run_days") or []
                    plan = planner.build_campaign_plan(
                        targets=valid_entries,
                        campaign_obj=camp,
                        start_at=start_at,
                        interval_min=i_min,
                        interval_max=i_max,
                        hook_delay_min=hook_delay,
                        hook_days=hook_days,
                        media_by_target=media_by_target,
                        weekly_cap=weekly_cap,
                        daily_cap=daily_cap,
                        run_cap=run_cap,
                        enforce_window=bool(cfg["enforce_window"]),
                        window_start=cfg["send_window_start"],
                        window_end=cfg["send_window_end"],
                        data_dir=DATA_DIR,
                        # 「素材与文字顺序」必须传下去；否则编排模式下界面选了
                        # 「先发文字」也会被忽略（planner 里原来硬编码 True）。
                        media_first=bool(media_spec.get("media_first", True)),
                    )
                    # 「只在指定星期执行」：今天不在名单里就产出空计划并说明原因
                    plan["run_days"] = run_days
                    if run_days and plan.get("weekday") not in run_days:
                        plan["events"] = []
                        plan["total_messages"] = 0
                        plan["main_count"] = 0
                        plan["hook_count"] = 0
                        plan["span_seconds"] = 0
                        plan["estimated_seconds"] = 0
                        plan["blocked_reason"] = (
                            "今天是%s，不在允许投放的星期（%s）里"
                            % (plan.get("weekday_cn"),
                               "、".join(run_days)))
                    # 目标全被「暂停/降频」过滤掉时也要说清原因，
                    # 否则用户看到「计划为空」只会以为程序坏了
                    if not plan.get("events") and plan.get("skipped_by_mode"):
                        plan["blocked_reason"] = (
                            "目标都被暂停或降频跳过了："
                            + "；".join("%s（%s）" % (k, v) for k, v
                                       in list(plan["skipped_by_mode"].items())[:4]))
                    plan["media"] = media_mod.describe(media_items) if media_items else None
                    plan["campaign_file"] = camp_path
                    plan["guard"] = guard_hits
                    plan["filtered_out"] = val["invalid"]
                    if account:
                        plan["account"] = account
                    RT.plan = plan
                    return self._json({
                        "ok": True,
                        "plan": plan,
                        "filtered_out": val["invalid"],
                    })

                plan = planner.build_plan(
                    messages=msgs, targets=valid_entries,
                    rounds=int(body.get("rounds") or planner.DEFAULT_ROUNDS),
                    per_round=int(body.get("per_round") or planner.DEFAULT_PER_ROUND),
                    interval_min=i_min,
                    interval_max=i_max,
                    media_by_target=media_by_target,
                    media_first=bool(media_spec.get("media_first", True)),
                )
                plan["media"] = media_mod.describe(media_items) if media_items else None
                plan["guard"] = guard_hits
                plan["filtered_out"] = val["invalid"]
                if account:
                    plan["account"] = account
                RT.plan = plan
                return self._json({
                    "ok": True,
                    "plan": plan,
                    "filtered_out": val["invalid"],
                })

            if p == "/api/guard":
                # 单独校验一段文本（界面里"改完先查一下"用）
                body = body or {}
                text = body.get("text") or ""
                if not text:
                    return self._json({"ok": False, "error": "缺少 text"}, 400)
                return self._json({"ok": True, **guard_mod.check(text)})

            if p == "/api/settings":
                # 保存全部设置（逐项校验，非法值不写入）
                body = body or {}
                r = settings_mod.save(DATA_DIR, body)
                if not r.get("ok"):
                    return self._json({"ok": False, "error": "设置有非法值",
                                       "errors": r.get("errors"),
                                       "settings": r.get("settings")}, 400)
                # 改了微信目录 / 截图开关要立刻生效：
                # 目录换了必须清缓存，否则还在用旧目录的 WeChatDB 实例。
                if "wechat_db_dir" in (body or {}):
                    try:
                        wxdir.clear_cache()
                    except Exception:
                        pass
                    contacts_mod.clear_cache()
                return self._json({"ok": True, "saved": r.get("saved"),
                                   **settings_mod.describe(DATA_DIR)})

            if p == "/api/settings/reset":
                # 恢复默认值；body.keys 为空则全部恢复
                body = body or {}
                keys = body.get("keys")
                settings_mod.reset(DATA_DIR, keys)
                return self._json({"ok": True, **settings_mod.describe(DATA_DIR)})

            if p == "/api/auto/targets":
                # 保存自动任务的目标名单（含 wxid，执行时要精确发送）
                body = body or {}
                check_live = bool(body.get("check_live", False))
                filter_invalid = bool(body.get("filter_invalid", False))
                dual_groups = body.get("accounts")

                # 双微信模式：accounts=[{account, targets}, ...]
                if isinstance(dual_groups, list) and dual_groups:
                    saved_groups, all_invalid = [], []
                    for grp in dual_groups:
                        acc = (grp.get("account") or "").strip()
                        raw = grp.get("targets")
                        if raw is None or (
                                isinstance(raw, (list, tuple)) and not raw):
                            continue
                        val = contacts_mod.validate_contacts(
                            acc, raw, check_live_uia=check_live)
                        all_invalid.extend(val["invalid"])
                        if val["invalid"] and not filter_invalid:
                            return self._json({
                                "ok": False,
                                "error": ("账号 %s：%s" % (acc, val["summary"]))
                                if acc else val["summary"],
                                "invalid": val["invalid"],
                            }, 400)
                        if not val["valid"]:
                            continue
                        saved_groups.append({
                            "account": acc,
                            "targets": [{"name": v["name"],
                                         "username": v["username"]}
                                        for v in val["valid"]],
                        })
                    if not saved_groups:
                        return self._json({
                            "ok": False,
                            "error": "过滤无效联系人后没有可用目标",
                            "invalid": all_invalid,
                            "filtered_out": all_invalid,
                        }, 400)
                    autorun_mod.save_task(DATA_DIR, accounts=saved_groups,
                                          targets=[
                                              t for g in saved_groups
                                              for t in g["targets"]])
                    return self._json({"ok": True,
                                       "accounts": len(saved_groups),
                                       "invalid": all_invalid,
                                       "filtered_out": all_invalid,
                                       **AUTORUN.status()})

                raw_targets = body.get("targets")
                if raw_targets is None or (isinstance(raw_targets, (list, tuple)) and len(raw_targets) == 0):
                    return self._json({
                        "ok": False,
                        "error": "目标名单为空",
                        "invalid": [],
                    }, 400)
                if not isinstance(raw_targets, (list, tuple)):
                    val_err = contacts_mod.validate_contacts(
                        body.get("account"),
                        raw_targets,
                        check_live_uia=check_live,
                    )
                    return self._json({
                        "ok": False,
                        "error": val_err["summary"],
                        "invalid": val_err["invalid"],
                    }, 400)
                val = contacts_mod.validate_contacts(
                    body.get("account"),
                    raw_targets,
                    check_live_uia=check_live,
                )
                if val["invalid"] and not filter_invalid:
                    return self._json({
                        "ok": False,
                        "error": val["summary"],
                        "invalid": val["invalid"],
                    }, 400)
                if not val["valid"]:
                    return self._json({
                        "ok": False,
                        "error": "过滤无效联系人后没有可用目标：" + val["summary"],
                        "invalid": val["invalid"],
                        "filtered_out": val["invalid"],
                    }, 400)
                entries = [
                    {"name": v["name"], "username": v["username"]}
                    for v in val["valid"]
                ]
                autorun_mod.save_task(DATA_DIR, targets=entries, accounts=[])
                return self._json({
                    "ok": True,
                    "saved": len(entries),
                    "filtered_out": val["invalid"],
                    **AUTORUN.status(),
                })

            if p == "/api/auto/run-now":
                # 立刻按自动任务的配置跑一轮（用于验证，不等时间点）
                task = autorun_mod.load_task(DATA_DIR)
                if not ((task.get("targets") or [])
                        or (task.get("accounts") or [])):
                    return self._json({"ok": False,
                                       "error": "自动任务还没有目标，请先保存名单"}, 400)
                if RT.running:
                    return self._json({"ok": False, "error": "已有任务在执行"}, 409)
                fired = _auto_run(task, run_now=True)
                if not fired:
                    return self._json({"ok": False,
                                       "error": "未能启动（详见运行日志）"}, 500)
                return self._json({"ok": True, "started": True})

            if p == "/api/auto/reset-day":
                # 清掉「今天已跑过」的标记，允许今天再跑一次
                autorun_mod.save_task(DATA_DIR, last_run_day="", last_result="")
                return self._json({"ok": True, **AUTORUN.status()})

            if p == "/api/cleanup":
                # 手动清理一次（界面上的「立即清理」按钮）
                return self._json({"ok": True, **_housekeep("手动")})

            if p == "/api/backup/export":
                # 立即备份一次，返回包路径与清单
                return self._json(backup_mod.export(DATA_DIR))

            if p == "/api/backup/import":
                # 从备份恢复（导入前会自动快照当前状态）
                body = body or {}
                path = str(body.get("path") or "")
                if not path:
                    return self._json({"ok": False, "error": "缺少备份文件路径"}, 400)
                if RT.running:
                    return self._json({"ok": False,
                                       "error": "任务执行中，请先停止再恢复"}, 409)
                r = backup_mod.import_(DATA_DIR, path)
                return self._json(r, 200 if r.get("ok") else 400)

            if p == "/api/targets/state":
                # 设置目标投放状态：active / reduced / paused
                body = body or {}
                names = body.get("targets") or []
                if isinstance(names, str):
                    names = [names]
                mode = str(body.get("mode") or "")
                if mode not in targets_mod.MODES:
                    return self._json({"ok": False,
                                       "error": "mode 必须是 active/reduced/paused"}, 400)
                n = targets_mod.set_mode(DATA_DIR, names, mode,
                                         str(body.get("reason") or ""))
                return self._json({"ok": True, "changed": n,
                                   "targets": targets_mod.describe(DATA_DIR)})

            if p == "/api/targets/apply-cuts":
                # 把报告的砍群建议一键落成状态（默认降频，不直接暂停）
                body = body or {}
                mode = str(body.get("mode") or targets_mod.MODE_REDUCED)
                if mode not in targets_mod.MODES:
                    return self._json({"ok": False, "error": "mode 非法"}, 400)
                cands = report_mod.weekly_report(DATA_DIR).get("cut_candidates") or []
                n = targets_mod.apply_cut_candidates(DATA_DIR, cands, mode)
                return self._json({"ok": True, "applied": n,
                                   "targets": targets_mod.describe(DATA_DIR)})

            if p == "/api/update/download":
                # 下载新版本安装包到 temp/update/。
                # 注意：**不接受前端传 URL**，只接受资产名，服务端自己去 Release 里取，
                # 避免这个接口被当成 SSRF 跳板。
                body = body or {}
                name = str(body.get("asset") or "")
                # 传「用户数据根目录」：安装包落 <根>/updates，不在 $INSTDIR 内
                # （NSIS 覆盖安装会删光安装目录）
                return self._json(update_mod.start_download(ROOT, name))

            if p == "/api/myhistory/dump":
                # 只读探测：把当前微信窗口的 UIA 控件树写到 logs/，
                # 用于校准「更多 / 查找聊天内容 / 群成员」的候选名。
                return self._json(myhistory_mod.dump_trees(LOG_DIR))
            if p == "/api/myhistory/stop":
                return self._json(myhistory_mod.stop())
            if p == "/api/myhistory/start":
                body = body or {}
                mode = str(body.get("mode") or "ui")
                if mode not in ("ui", "db", "both"):
                    return self._json({"ok": False, "error": "mode 非法"}, 400)
                targets = body.get("targets") or []
                if not targets:
                    return self._json({"ok": False, "error": "还没勾选群"}, 400)
                if mode in ("ui", "both") and not bool(
                        settings_mod.get(DATA_DIR, "shot_enabled")):
                    return self._json({
                        "ok": False,
                        "error": "截图存档已关闭，请先在设置里开启「发送后自动截图存档」，"
                                 "或改用「本地库导出」"}, 400)
                pages = int(body.get("pages") or 3)
                pages = max(1, min(10, pages))
                acc_hist = (body.get("account") or "").strip() or None
                try:
                    return self._json(myhistory_mod.start(
                        targets, str(body.get("nickname") or ""), mode, pages,
                        SHOT_DIR, DATA_DIR, LOG_DIR, account=acc_hist))
                except TypeError:
                    return self._json(myhistory_mod.start(
                        targets, str(body.get("nickname") or ""), mode, pages,
                        SHOT_DIR, DATA_DIR, LOG_DIR))

            if p == "/api/notify/ack":
                # 标记已通知，避免同一线索反复弹窗
                body = body or {}
                ids = body.get("ids") or []
                if isinstance(ids, str):
                    ids = [ids]
                n = leads_mod.mark_notified(DATA_DIR, ids)
                return self._json({"ok": True, "acked": n})

            if p == "/api/failures/retry":
                # 一键补发
                if RT.running:
                    return self._json({"ok": False, "error": "已有任务在执行"}, 409)
                fired = _retry_run()
                if not fired:
                    return self._json({"ok": False,
                                       "error": "没有待补发的记录，或未找到微信窗口"}, 400)
                return self._json({"ok": True, "started": True})

            if p == "/api/failures/clear":
                # 清理失败记录（默认只删已解决的）
                body = body or {}
                n = failures_mod.clear(DATA_DIR,
                                       only_resolved=bool(body.get("only_resolved", True)))
                return self._json({"ok": True, "cleared": n,
                                   "stats": failures_mod.stats(DATA_DIR)})

            if p == "/api/media":
                # 预览素材：只收集不发送，让用户确认选对了
                spec = body.get("media") or body or {}
                items = media_mod.collect(spec)
                return self._json({"ok": True, "media": media_mod.describe(items)})

            if p == "/api/schedule":
                body = body or {}
                # 只挑出调度相关字段，校验与写入交给 settings 模块
                keys = ("start_at", "hook_delay_minutes", "weekly_cap", "daily_cap",
                        "run_cap", "max_fail_streak", "interval_unit",
                        "interval_min", "interval_max",
                        "cooldown_every", "cooldown_seconds", "retry_times",
                        "retry_delay_seconds", "verify_timeout", "clear_input_before",
                        "auto_enabled", "auto_check_seconds", "inbox_auto_poll",
                        "inbox_poll_seconds", "hook_days", "run_days",
                        "enforce_window", "send_window_start", "send_window_end",
                        "log_keep_days", "shot_keep_days",
                        "keywords_need", "keywords_hook")
                patch = {k: body[k] for k in keys if k in body}
                r = write_settings(**patch) if patch else {"ok": True, "errors": {}}
                if not r.get("ok"):
                    return self._json({"ok": False, "error": "设置有非法值",
                                       "errors": r.get("errors")}, 400)
                return self._json({"ok": True, **schedule_config()})

            if p == "/api/schedule/reset":
                # 清空本周投放计数（比如手动重跑当天）
                state = scheduler.load_state(DATA_DIR)
                wk = scheduler.week_key()
                (state.get("weekly") or {}).pop(wk, None)
                scheduler.save_state(DATA_DIR, state)
                return self._json({"ok": True, "week": wk})

            if p == "/api/inbox/poll":
                # 轮询私聊新消息（读库，不注入进程）
                body = body or {}
                st = settings_mod.load(DATA_DIR)
                r = inbox_mod.poll_new(
                    account=body.get("account"),
                    data_dir=DATA_DIR,
                    include_history=bool(body.get("include_history")),
                    need_keywords=st.get("keywords_need"),
                    hook_keywords=st.get("keywords_hook"),
                )
                if r.get("error"):
                    return self._json({"ok": False, "error": r["error"]}, 500)
                items = r.get("items") or []
                # 命中的线索登记进线索表
                try:
                    r["added"] = leads_mod.add_items(items, DATA_DIR)
                except Exception as exc:
                    r["leads_error"] = str(exc)
                    r["added"] = 0
                r.pop("state", None)
                return self._json({"ok": True, **r})

            if p == "/api/inbox/reset":
                n = inbox_mod.reset_cursors(DATA_DIR)
                return self._json({"ok": True, "cleared": n})

            if p == "/api/leads/update":
                body = body or {}
                lid = str(body.get("id") or "")
                if not lid:
                    return self._json({"ok": False, "error": "缺少 id"}, 400)
                patch = {k: body[k] for k in ("status", "note", "source_group", "name")
                         if k in body}
                if not leads_mod.update_lead(DATA_DIR, lid, **patch):
                    return self._json({"ok": False,
                                       "error": "线索不存在或状态非法"}, 400)
                return self._json({"ok": True,
                                   "lead": leads_mod.get_lead(DATA_DIR, lid)})

            if p == "/api/leads/export":
                body = body or {}
                # 默认导到安装目录下的 data/，用户可指定其它路径
                out = body.get("path") or os.path.join(DATA_DIR, "leads.csv")
                r = leads_mod.export_csv(DATA_DIR, out,
                                         status=body.get("status"))
                return self._json(r, 200 if r.get("ok") else 500)

            if p == "/api/start":
                body = body or {}
                # jobs 契约（双微信批量启动）：[{account, plan}, ...]
                # 语义：先对全部 job 做预检，任何一个 invalid 且未开 filter
                # 就整体 400（一个都不启动）；通过后逐个起线程。
                jobs = body.get("jobs")
                if isinstance(jobs, list):
                    if not jobs:
                        return self._json({"ok": False, "error": "jobs 为空"}, 400)
                    code, res = _start_jobs(
                        jobs, filter_invalid=bool(body.get("filter_invalid", False)))
                    return self._json(res, code)
                raw_plan = body.get("plan")
                if raw_plan is not None and not isinstance(raw_plan, dict):
                    return self._json({"ok": False, "error": "计划格式非法"}, 400)
                plan = raw_plan or RT.plan
                plan_acc = plan.get("account") if isinstance(plan, dict) else ""
                account = (body.get("account") or plan_acc or "").strip() or None
                # 409 只挡「同一个账号重复启动」；另一个账号可以同时跑
                # （双微信并发是 v2.0.5 的核心需求）。
                # 必须在慢速预检（validate_contacts / _live_window_for PBKDF2）
                # 之前原子占位，彻底消除并发 /api/start 的 TOCTOU 重入。
                if not RT.try_reserve(account):
                    return self._json(
                        {"ok": False,
                         "error": ("账号 %s 的任务已在运行中" % account)
                         if account else "任务已在运行中"},
                        409)
                reserved = True

                def _fail_start(payload: Dict[str, Any], status: int = 400):
                    nonlocal reserved
                    if reserved:
                        RT.release_reserve(account)
                        reserved = False
                    return self._json(payload, status)

                try:
                    if not isinstance(plan, dict) or not (plan.get("assignments") or plan.get("events")):
                        return _fail_start({"ok": False, "error": "计划为空"}, 400)

                    # 先做联系人可查性与存在性预检（在 find_wechat_window 之前，保证无窗口环境也能拦截）
                    extracted = _extract_plan_targets(plan)
                    if not extracted:
                        return _fail_start({
                            "ok": False,
                            "error": "计划中没有可发送的消息条目（请先确认已填写消息内容并生成计划）",
                        }, 400)

                    filter_invalid = bool(body.get("filter_invalid", False))
                    val = contacts_mod.validate_contacts(
                        account,
                        extracted,
                        check_live_uia=bool(body.get("check_live", False)),
                    )
                    if val["invalid"] and not filter_invalid:
                        return _fail_start({
                            "ok": False,
                            "error": val["summary"],
                            "invalid": val["invalid"],
                        }, 400)
                    if not val["valid"]:
                        return _fail_start({
                            "ok": False,
                            "error": "过滤无效联系人后计划为空",
                            "invalid": val["invalid"],
                            "filtered_out": val["invalid"],
                        }, 400)

                    plan, has_items = _prune_plan_targets(plan, val)
                    if not has_items:
                        return _fail_start({
                            "ok": False,
                            "error": "过滤无效联系人后计划为空",
                            "invalid": val["invalid"],
                            "filtered_out": val["invalid"],
                        }, 400)

                    live = _live_window_for(account)
                    if live is None:
                        msg = ("未找到%s的微信窗口，请先登录微信"
                               % ("账号 %s " % account if account else "微信"))
                        return _fail_start({"ok": False, "error": msg}, 400)
                    RT.plan = plan
                    reserved = False
                    ok_spawn = _spawn_account_thread(plan, account)
                    return self._json({"ok": True, "account": account,
                                       "stopped_before_start": not ok_spawn,
                                       "filtered_out": val["invalid"]})
                finally:
                    if reserved:
                        RT.release_reserve(account)

            if p == "/api/stop":
                # body.account 指定只停该账号；空 = 全部（全局急停）
                acc = ((body or {}).get("account") or "").strip() or None
                hit = RT.stop_account(acc)
                RT.log("WARN", ("已请求停止%s" %
                       ("账号 %s" % acc if acc else "全部任务"))
                       + ("（该账号当前未在运行）" if not hit and acc else ""))
                return self._json({"ok": True, "stopped": bool(hit),
                                   "account": acc})

            if p == "/api/dev/clear":
                DEV_DIAG.clear()
                return self._json({"ok": True})
            if p == "/api/eula/accept":
                os.makedirs(DATA_DIR, exist_ok=True)
                eula_path = os.path.join(DATA_DIR, "eula_accepted.json")
                payload = {
                    "accepted": True,
                    "accepted_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "version": APP_VERSION or "dev",
                }
                with open(eula_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                return self._json({"ok": True, **payload})

            return self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as exc:
            tb = traceback.format_exc()
            try:
                DEV_DIAG.record_error("POST " + p, str(exc), tb, **_dev_redact_kw())
            except Exception:
                pass
            return self._json({"error": str(exc), "trace": tb}, 500)


def main(host="127.0.0.1", port=8791, token="", quiet=False, version=""):
    """启动服务。port=0 表示由系统分配空闲端口（Electron 用这种模式）。"""
    global AUTH_TOKEN, APP_VERSION
    AUTH_TOKEN = token or ""
    APP_VERSION = (version or "").strip().lstrip("vV") or DEFAULT_APP_VERSION

    srv = ThreadingHTTPServer((host, port), Handler)
    actual_port = srv.server_address[1]

    # 拉起自动运行守护。它每轮自己读设置里的 auto_enabled，
    # 所以这里无条件启动 —— 用户中途打开开关无需重启程序。
    try:
        AUTORUN.start()
        if schedule_config().get("auto_enabled"):
            print("  自动运行: 已启用，到点自动执行", flush=True)
    except Exception as exc:
        print("  自动运行守护启动失败: %s" % exc, flush=True)

    # 启动时按保留天数回收一次（长期常驻程序，磁盘不能只涨不落）
    try:
        _housekeep("启动")
    except Exception:
        pass

    # 自动轮询私聊（同样自己读开关，用户中途打开无需重启）
    try:
        INBOX_POLLER.start()
    except Exception as exc:
        print("  自动轮询启动失败: %s" % exc, flush=True)

    # Electron 主进程靠这一行拿到端口
    print("PORT=%d" % actual_port, flush=True)
    if not quiet:
        print("  浏览器打开:  http://%s:%d" % (host, actual_port), flush=True)
        print("  用户文件目录: %s" % userdata.data_root(), flush=True)
        print("  关闭此窗口即停止服务", flush=True)
        print("-" * 64, flush=True)

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="微信定时群发控制台 - 本地服务")
    ap.add_argument("port", nargs="?", type=int, default=8791,
                    help="端口，0 表示自动分配（默认 8791）")
    ap.add_argument("--token", default="", help="API 鉴权 token（留空则不校验）")
    ap.add_argument("--data-root", default="", help="用户文件根目录（默认安装目录）")
    ap.add_argument("--quiet", action="store_true", help="只输出 PORT=")
    ap.add_argument("--version", default="",
                    help="当前程序版本（Electron 传 app.getVersion()，用于检查更新）")
    args = ap.parse_args()

    if args.data_root:
        os.environ["WCS_DATA_ROOT"] = args.data_root
        userdata.configure(args.data_root)

    main(port=args.port, token=args.token, quiet=args.quiet,
         version=args.version)
