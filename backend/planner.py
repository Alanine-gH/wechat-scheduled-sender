# -*- coding: utf-8 -*-
"""调度器：按「日期种子」生成每日随机发送计划，并按间隔执行。

计划规则（用户需求）：
- 消息内容来自 data/messages.txt，一行一条
- 每天 30 条 × 5 轮 ≈ 150 条，约 2.5 小时发完
- 轮与轮之间随机间隔，均值约 5 分钟
- 随机数种子 = 当天日期（YYYY-MM-DD），保证同一天的计划可复现
"""
from __future__ import annotations

import datetime as _dt
import random
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import campaign as _campaign
import scheduler as _scheduler
import settings as _settings
import targets as _targets

DEFAULT_ROUNDS = 1          # 轮数：默认 1 轮
DEFAULT_PER_ROUND = 0       # 每轮条数：0 = 跟随已选目标数（每个目标恰好 1 条）
DEFAULT_INTERVAL_MIN: int = _settings.DEFAULT_INTERVAL_MIN  # 消息间隔下限（整数秒）
DEFAULT_INTERVAL_MAX: int = _settings.DEFAULT_INTERVAL_MAX  # 消息间隔上限（整数秒）


@dataclass
class PlanRound:
    index: int
    delay_seconds: int            # 相对上一轮/本轮内等待总秒数（整数秒）
    messages: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        sec = int(round(self.delay_seconds))
        return {
            "index": self.index,
            "delay_seconds": sec,
            "delay_minutes": round(sec / 60.0, 2),
            "messages": self.messages,
            "count": len(self.messages),
        }


# 多行消息的分隔符：一条消息 = 两个 --- 之间的内容（块内换行会被完整保留）
MESSAGE_SEPARATOR = "---"

MODE_LINE = "line"            # 每行一条消息
MODE_SEPARATOR = "separator"  # --- 分隔，块内换行保留


def parse_messages(text: str, mode: Optional[str] = None) -> tuple:
    """解析消息池文本，返回 (messages, mode)。

    由 ``mode`` 显式指定（推荐，行为确定）：

    * ``"line"``：每行一条消息，忽略空行与 ``#`` 开头的注释行。
    * ``"separator"``：以独立的 ``---`` 行分隔消息，**块内换行原样保留**，
      所以「一条多行消息」不会被拆开。

    ``mode`` 为 None 时自动判断：文件里出现 ``---`` 就按 separator，否则按 line。
    """
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    if mode not in (MODE_LINE, MODE_SEPARATOR):
        mode = MODE_SEPARATOR if any(
            ln.strip() == MESSAGE_SEPARATOR for ln in raw_lines
        ) else MODE_LINE

    if mode == MODE_LINE:
        out = []
        for ln in raw_lines:
            if not ln.strip():
                continue
            if ln.lstrip().startswith("#"):
                continue
            out.append(ln)
        return out, MODE_LINE

    messages: List[str] = []
    buf: List[str] = []
    for ln in raw_lines:
        if ln.strip() == MESSAGE_SEPARATOR:
            block = "\n".join(buf).strip("\n")
            if block.strip():
                messages.append(block)
            buf = []
            continue
        buf.append(ln)
    tail = "\n".join(buf).strip("\n")
    if tail.strip():
        messages.append(tail)
    return messages, MODE_SEPARATOR


def load_messages(path: str, mode: Optional[str] = None) -> List[str]:
    """从 txt 读取消息池。"""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return []
    return parse_messages(text, mode)[0]


def load_messages_detail(path: str, mode: Optional[str] = None) -> Dict[str, Any]:
    """读取消息池并附带解析模式，供前端展示。"""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {"text": "", "messages": [], "count": 0, "mode": mode or MODE_LINE}
    msgs, used = parse_messages(text, mode)
    return {"text": text, "messages": msgs, "count": len(msgs), "mode": used}


def _normalize_target_entries(
    targets: Any,
    target_entries: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, str]], List[str]]:
    """把目标列表（字符串或 {name, username, kind} 字典）统一归一化。

    返回 ``(entries, names)``，其中 ``entries`` 保留每个目标各自的 ``username``，
    即使多个联系人同名也不会在字典映射里互相覆盖。
    """
    source = target_entries if target_entries is not None else targets
    entries: List[Dict[str, str]] = []
    names: List[str] = []
    for t in (source or []):
        if isinstance(t, dict):
            name = str(t.get("name") or t.get("target") or "").strip()
            username = str(t.get("username") or "").strip()
            kind = str(t.get("kind") or "").strip()
        elif isinstance(t, str):
            name = t.strip()
            username = ""
            kind = ""
        else:
            name = str(t or "").strip()
            username = ""
            kind = ""
        if not name:
            continue
        entries.append({"name": name, "username": username, "kind": kind})
        names.append(name)
    return entries, names


def build_plan(
    messages: List[str],
    targets: List[Any],
    seed_date: Optional[str] = None,
    rounds: int = DEFAULT_ROUNDS,
    per_round: int = DEFAULT_PER_ROUND,
    interval_min: int = DEFAULT_INTERVAL_MIN,
    interval_max: int = DEFAULT_INTERVAL_MAX,
    media_by_target: Optional[Dict[str, List[str]]] = None,
    media_first: bool = True,
    target_entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """生成当日发送计划。

    ``per_round`` 传 0（默认）时自动取「已选目标数」，即**每个目标恰好发 1 条**，
    不会把同一条消息对同一个群反复刷。

    每轮从 messages 里随机抽 per_round 条（不足则循环取），
    再轮转分配给 targets；消息间隔按整数秒用日期种子随机生成，当天可复现。

    ``media_by_target``：{目标名: [素材路径, ...]}。每条消息按目标取一条素材，
    第 r 轮取 pool[(r-1) % len(pool)]，这样多轮时素材会轮换。
    ``media_first`` 决定素材与文字的先后。
    """
    ok_iv, i_min, i_max, err_iv = _settings.validate_interval_bounds(
        interval_min, interval_max
    )
    if not ok_iv:
        raise ValueError(err_iv)
    assert i_min is not None and i_max is not None

    entries, names = _normalize_target_entries(targets, target_entries)
    seed_date = seed_date or _dt.date.today().isoformat()
    rng = random.Random(seed_date)  # 种子 = 日期，稳定可复现

    per_round = int(per_round or 0)
    if per_round <= 0:
        per_round = max(1, len(names))
    rounds = max(1, int(rounds or 1))
    media_by_target = media_by_target or {}

    # 间隔是「相邻两次发送之间」的等待时间（不是轮与轮之间）：
    # 30 个群 × 约 5 分钟 ≈ 150 分钟 ≈ 2.5 小时，符合原始需求。
    delay_rng = random.Random("%s|delay" % seed_date)

    plan_rounds: List[PlanRound] = []
    for r in range(rounds):
        if not messages:
            # 消息池为空时不能直接产出 0 条 —— 否则「只发素材」模式发不出去。
            # 有素材就按 per_round 补齐空文字占位，真正的内容由 media_path 承担。
            if media_by_target and per_round > 0:
                picked = [""] * per_round
            else:
                picked = []
        elif len(messages) >= per_round:
            picked = rng.sample(messages, per_round)
        else:
            picked = [messages[rng.randrange(len(messages))] for _ in range(per_round)]
        plan_rounds.append(PlanRound(index=r + 1, delay_seconds=0, messages=picked))

    # 把每轮消息轮转分配给目标（随机起点，保证每个目标都被覆盖），
    # 并给每一条消息分配随机等待时间。
    assignments: List[Dict[str, Any]] = []
    tcount = max(1, len(entries))
    first_send = True
    media_count = 0
    for pr in plan_rounds:
        rng2 = random.Random("%s|%d" % (seed_date, pr.index))
        start = rng2.randrange(tcount)
        pairs = []
        if entries:
            for i, msg in enumerate(pr.messages):
                entry = entries[(start + i) % len(entries)]
                tgt = entry["name"]
                uname = entry["username"]
                if first_send:
                    wait = 0              # 第一条立即发
                    first_send = False
                else:
                    wait = int(delay_rng.randint(i_min, i_max))
                pool = (
                    (media_by_target.get(uname) if uname else None)
                    or media_by_target.get(tgt)
                    or []
                )
                media_path = ""
                if pool:
                    media_path = pool[(pr.index - 1) % len(pool)]
                    media_count += 1
                pairs.append({
                    "target": tgt,
                    "username": uname,
                    "text": msg,
                    "media_path": media_path,
                    "media_first": bool(media_first),
                    "delay_seconds": int(wait),
                })
        pr.delay_seconds = int(sum(p["delay_seconds"] for p in pairs))
        assignments.append({"index": pr.index, "pairs": pairs})

    total = sum(len(a["pairs"]) for a in assignments)
    total_seconds = int(sum(pp["delay_seconds"] for a in assignments for pp in a["pairs"]))
    username_of = {e["name"]: e["username"] for e in entries if e.get("username")}

    return {
        "seed_date": seed_date,
        "rounds": rounds,
        "per_round": per_round,
        "targets": names,
        "target_entries": entries,
        "username_of": username_of,
        "target_count": len(names),
        "message_pool": len(messages),
        "total_messages": total,
        "media_count": media_count,
        "estimated_seconds": int(round(total_seconds)),
        "estimated_minutes": round(total_seconds / 60.0, 1),
        "round_plans": [pr.to_dict() for pr in plan_rounds],
        "assignments": assignments,
    }


# ---------------------------------------------------------------------------
# 内容编排计划（绝对时间 + 双波次剧本）
# ---------------------------------------------------------------------------
def build_campaign_plan(targets: List[Any],
                        campaign_obj,
                        day: Optional[_dt.date] = None,
                        start_at: str = _scheduler.DEFAULT_START_AT,
                        interval_min: int = DEFAULT_INTERVAL_MIN,
                        interval_max: int = DEFAULT_INTERVAL_MAX,
                        hook_delay_min: float = _scheduler.DEFAULT_HOOK_DELAY_MIN,
                        hook_days: Optional[List[str]] = None,
                        media_by_target: Optional[Dict[str, List[str]]] = None,
                        weekly_cap: int = _scheduler.DEFAULT_WEEKLY_CAP,
                        daily_cap: int = 0,
                        run_cap: int = 0,
                        enforce_window: bool = False,
                        window_start: Optional[str] = "08:00",
                        window_end: Optional[str] = "22:00",
                        data_dir: str = "",
                        media_first: bool = True,
                        now: Optional[_dt.datetime] = None,
                        target_entries: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """生成「按星期内容 + 固定时间 + 双波次」的投放计划。

    与 `build_plan` 的区别：这里产出的是**绝对时间事件表**
    （主文案 + 各自的钩子），而不是「两条之间的相对等待」。
    方案要求固定晚 8 点发、30 分钟后补钩子，相对等待做不到这一点。

    ``weekly_cap`` / ``daily_cap`` > 0 时按上限过滤目标（状态记在 data_dir）。
    ``run_cap`` > 0 时截断事件总数（防手滑一次发太多）。
    启用 ``enforce_window`` 时，落在时段外的事件会被剔除并记录原因。
    """
    ok_iv, i_min, i_max, err_iv = _settings.validate_interval_bounds(
        interval_min, interval_max
    )
    if not ok_iv:
        raise ValueError(err_iv)
    assert i_min is not None and i_max is not None

    entries, names = _normalize_target_entries(targets, target_entries)
    day = day or (now or _dt.datetime.now()).date()
    media_by_target = media_by_target or {}

    # 先按「暂停 / 降频」过滤：这类目标今天根本不该发，
    # 放在上限过滤之前，省得把额度浪费在已经不投的群上
    mode_skipped: Dict[str, str] = {}
    if data_dir:
        names, mode_skipped = _targets.filter_targets(data_dir, names, day)

    # 频次过滤：达到本周/本日上限的群本轮跳过
    skipped: List[str] = []
    skip_detail: Dict[str, str] = {}
    if data_dir and (weekly_cap > 0 or daily_cap > 0):
        skip_detail = _scheduler.skip_reasons(names, data_dir, weekly_cap,
                                              daily_cap, day)
        allowed = _scheduler.filter_by_caps(names, data_dir, weekly_cap,
                                            daily_cap, day)
        skipped = [t for t in names if t not in allowed]
        names = allowed

    # 按过滤后保留下来的 names 顺序重建对应的条目，保留重名目标各自的 username
    by_name_q: Dict[str, deque] = {}
    for e in entries:
        by_name_q.setdefault(e["name"], deque()).append(e)
    surviving_entries: List[Dict[str, str]] = []
    for nm in names:
        q = by_name_q.get(nm)
        if q:
            surviving_entries.append(q.popleft())
        else:
            surviving_entries.append({"name": nm, "username": "", "kind": ""})

    by_name_surv: Dict[str, List[Dict[str, str]]] = {}
    for e in surviving_entries:
        by_name_surv.setdefault(e["name"], []).append(e)
    main_idx: Dict[str, int] = {}
    hook_idx: Dict[str, int] = {}

    events = _scheduler.build_events(
        names, campaign_obj, day=day, start_at=start_at,
        interval_min=i_min, interval_max=i_max,
        hook_delay_min=hook_delay_min, hook_days=hook_days,
        media_by_target=media_by_target,
        seed=day.isoformat(), now=now,
        enforce_window=enforce_window,
        window_start=window_start, window_end=window_end,
    )

    # 时段外事件先剔除（带原因），再逐个序列化，同时绑定逐条 username
    out_events: List[Dict[str, Any]] = []
    window_skipped: List[Dict[str, str]] = []
    for e in events:
        tgt = e["target"]
        ev_kind = e["kind"]
        idx_map = hook_idx if ev_kind == "hook" else main_idx
        cur_i = idx_map.get(tgt, 0)
        idx_map[tgt] = cur_i + 1
        cands = by_name_surv.get(tgt) or []
        ev_username = cands[cur_i]["username"] if cur_i < len(cands) else ""

        if e.get("skip_reason"):
            window_skipped.append({
                "target": tgt, "kind": ev_kind,
                "at": e["at"].isoformat(timespec="seconds"),
                "reason": e["skip_reason"],
            })
            continue
        out_events.append({
            "at": e["at"].isoformat(timespec="seconds"),
            "target": tgt,
            "username": ev_username,
            "kind": ev_kind,
            "text": e["text"],
            "media_path": e.get("media_path") or "",
            # 必须跟随用户的「素材与文字顺序」设置。
            # 这里原来硬编码 True，导致编排/自动运行模式下界面选了「先发文字」
            # 也被静默忽略，永远先发素材。
            "media_first": bool(media_first),
        })

    # 单次运行上限：截断事件表并如实报告截掉了多少
    truncated = 0
    if run_cap and run_cap > 0 and len(out_events) > run_cap:
        truncated = len(out_events) - run_cap
        out_events = out_events[:run_cap]

    main_count = sum(1 for e in out_events if e["kind"] == "main")
    hook_count = sum(1 for e in out_events if e["kind"] == "hook")
    span = 0.0
    if out_events:
        first = _dt.datetime.fromisoformat(out_events[0]["at"])
        last = _dt.datetime.fromisoformat(out_events[-1]["at"])
        span = (last - first).total_seconds()

    camp = campaign_obj
    username_of = {e["name"]: e["username"] for e in surviving_entries if e.get("username")}
    return {
        "mode": "campaign",
        "seed_date": day.isoformat(),
        "weekday": _campaign.weekday_key(day),
        "weekday_cn": _campaign.weekday_cn(_campaign.weekday_key(day)),
        "start_at": start_at,
        "hook_delay_minutes": hook_delay_min,
        "hook_today": bool(hook_count),
        "targets": names,
        "target_entries": surviving_entries,
        "username_of": username_of,
        "target_count": len(names),
        "skipped_by_cap": skipped,
        "skipped_detail": skip_detail,
        "skipped_by_mode": mode_skipped,
        "weekly_cap": weekly_cap,
        "daily_cap": daily_cap,
        "run_cap": run_cap,
        "truncated_by_run_cap": truncated,
        "window_skipped": window_skipped,
        "enforce_window": bool(enforce_window),
        "window": "%s~%s" % (window_start, window_end) if enforce_window else "",
        "total_messages": len(out_events),
        "main_count": main_count,
        "hook_count": hook_count,
        "span_seconds": int(round(span)),
        "estimated_seconds": int(round(span)),
        "span_minutes": round(span / 60.0, 1),
        "estimated_minutes": round(span / 60.0, 1),
        "campaign": camp.to_dict() if camp is not None else {},
        "main_preview": camp.compose(day) if camp is not None else "",
        "hook_preview": (camp.hook(day) or "") if camp is not None else "",
        "events": out_events,
    }
