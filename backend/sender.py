# -*- coding: utf-8 -*-
"""发送引擎：基于 UIA 语义控件驱动微信客户端（不使用鼠标坐标 / 不依赖窗口位置）。

核心机制：
1. 热激活微信 Qt accessibility gate（Weixin.dll 里的 active byte），让 mmui:: 控件树
   实体化。微信重启/升级/重登后该字节会重置为 0，因此每次运行前都必须重写并校验。
2. 通过 AutomationId 定位控件（session_list / chat_input_field / 发送按钮），
   用 InvokePattern / ValuePattern 语义调用 —— 窗口移动、缩放完全不影响。
3. 打开会话**只用显示名**，不用 wxid：微信搜索框不认 wxid，输入它只会命中
   「搜索网络结果」并打开搜一搜面板。wxid 仅用于发送后的数据库回读校验。
4. 发送后可选做数据库回读校验（真实落库才算成功），并截图存档。
"""
from __future__ import annotations

import ctypes
import difflib
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import uiautomation as auto

try:
    import win32gui
    import win32con
except Exception:  # pragma: no cover
    win32gui = None
    win32con = None

try:
    import win32process
except Exception:  # pragma: no cover
    win32process = None

try:
    from clipboard import INTERACTION_LOCK as INTERACTION_LOCK  # type: ignore
except Exception:  # pragma: no cover
    INTERACTION_LOCK = threading.RLock()


def _resolve_lock(lock: Any = None):
    return lock if lock is not None else INTERACTION_LOCK

WECHAT_MAIN_CLASS = "Qt51514QWindowIcon"
# 注意：类名里的数字是 **Qt 版本**（Qt51514 = Qt 5.15.14，Qt624 = Qt 6.24），
# 微信换 Qt 版本时这个类名就会变（实测 4.1.15.13 是 Qt51514QWindowIcon）。
# 所以窗口匹配不能认死一个类名，改为「类名含 QWindowIcon」+ 标题含微信 + 尺寸够大；
# 同时兼容微信 3.x 主窗口类 ``WeChatMainWndForPC``。
WECHAT_4X_CLASS_HINT = "QWindowIcon"
WECHAT_CLASS_HINT = WECHAT_4X_CLASS_HINT
WECHAT_3X_CLASS = "WeChatMainWndForPC"
WECHAT_TITLE_HINTS = ("微信", "Weixin", "WeChat")
# 主窗口最小边长。窗口被拖小是常态（实测见过 296x388），门槛定高了会「找不到微信」。
MIN_WINDOW_SIDE = 200
PW_RENDERFULLCONTENT = 0x00000002
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020


def detect_wechat_client_type(cls_name: str) -> str:
    """根据 Win32 窗口类名识别微信客户端大版本：``'3x'`` / ``'4x'`` / ``''``。"""
    cls = cls_name or ""
    if WECHAT_3X_CLASS in cls:
        return "3x"
    if WECHAT_4X_CLASS_HINT in cls and "QWindowTool" not in cls:
        return "4x"
    return ""


def _window_client_type(hwnd: int) -> str:
    """查询窗口句柄对应的客户端大版本，失败时默认按 ``'4x'`` 处理。"""
    if win32gui is not None and hwnd and hasattr(win32gui, "GetClassName"):
        try:
            ctype = detect_wechat_client_type(win32gui.GetClassName(hwnd) or "")
            if ctype:
                return ctype
        except Exception:
            pass
    return "4x"


# ---------------------------------------------------------------------------
# 名称归一化：微信搜索框对长名字 / emoji / 特殊符号很不友好
# ---------------------------------------------------------------------------
# 去掉空白、零宽字符、emoji、以及各种中英文装饰符号。
# 群名里常见的 【】& 1️⃣ 之类会让「整名搜索」搜不到，
# 所以改成「渐进短关键词检索 + 精确/归一化候选识别」。
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\u2060]+")
_CHAT_NAME_TAIL_RE = re.compile(r"(?:(?:长按|按住)鼠标\s*)?语音输入(?:文字)?$")
_MEMBER_COUNT_TAIL_RE = re.compile(r"\s*[（(]\d+[)）]$")
_CORE_DECOR_RE = re.compile(r"[^\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9\-]+")
_TOKEN_SPLIT_RE = re.compile(r"[\s\-]+")

_STRIP_RE = re.compile(
    r"[\s\u200b-\u200f\u2028-\u202f\u20d0-\u20ff\u2600-\u27bf\ufe0e\ufe0f"
    r"\U0001F000-\U0001FAFF"
    r"【】\[\]（）()<>《》「」『』·、，,。.：:；;！!？?…\-—_=+*#@/\\|~^&%$'\"`^]+"
)


def normalize_name(s: Optional[str]) -> str:
    """把名称压成「只剩实义字符」的形式，用于搜索与比较。"""
    return _STRIP_RE.sub("", s or "")


def _strip_chat_suffixes(name: Optional[str], strip_member_count: bool = True) -> str:
    """剥离会话标题/输入框附带的语音输入尾注与可选群成员数 ``(N)``。"""
    s = _INVISIBLE_CHARS_RE.sub("", name or "").strip()
    if not s:
        return ""
    s = _CHAT_NAME_TAIL_RE.sub("", s).strip()
    if strip_member_count:
        s = _MEMBER_COUNT_TAIL_RE.sub("", s).strip()
    return s


def _titles_match(candidate_name: str, target_names: List[str]) -> int:
    """比较候选标题与目标名称列表，返回匹配度（0=不匹配，3=精确原文，2=剥离成员数精确，1=归一化匹配）。"""
    cand_raw = _strip_chat_suffixes(candidate_name, strip_member_count=False)
    if not cand_raw:
        return 0
    best = 0
    for tgt in target_names:
        tgt_raw = _strip_chat_suffixes(tgt, strip_member_count=False)
        if not tgt_raw:
            continue
        if cand_raw == tgt_raw:
            return 3
        tgt_has_count = bool(_MEMBER_COUNT_TAIL_RE.search(tgt_raw))
        if not tgt_has_count:
            cand_stripped = _strip_chat_suffixes(cand_raw, strip_member_count=True)
            tgt_stripped = _strip_chat_suffixes(tgt_raw, strip_member_count=True)
            if cand_stripped and cand_stripped == tgt_stripped:
                best = max(best, 2)
                continue
        else:
            cand_stripped = cand_raw
            tgt_stripped = tgt_raw
        cn = normalize_name(cand_stripped)
        tn = normalize_name(tgt_stripped)
        if cn and tn and cn == tn:
            best = max(best, 1)
    return best


def _is_raw_wx_id(val: Optional[str]) -> bool:
    s = _INVISIBLE_CHARS_RE.sub("", val or "").strip()
    if not s:
        return False
    return (
        s.endswith(("@chatroom", "@openim"))
        or s.startswith(("wxid_", "gh_"))
        or s == "filehelper"
    )


def search_keys(
    target: str,
    display: Optional[str] = None,
    max_keys: int = 5,
) -> List[str]:
    """生成有序、去重、最多 ``max_keys`` 个渐进搜索词。

    顺序：
      1. 完整显示名（如 ``测试``、``╰‿╯山西☜☞陕西-物流信息群``）
      2. 装饰符号替换为单空格后的核心文本（如 ``山西 陕西-物流信息群``）
      3. 长度 >= 2 的连续实义词（按长度降序，如 ``物流信息群``、``山西``、``陕西``）
      4. 当核心纯实义串长度 >= 4 时补充前缀切片（``[:8]``、``[:4]``、``[:2]``）
    """
    if isinstance(display, int):
        # 兼容极少数把 max_len 当作第 2 参数的旧调用
        display = None
    disp_clean = _INVISIBLE_CHARS_RE.sub("", (display or "")).strip()
    tgt_clean = _INVISIBLE_CHARS_RE.sub("", (target or "")).strip()
    if disp_clean and not _is_raw_wx_id(disp_clean):
        primary = disp_clean
    elif tgt_clean and not _is_raw_wx_id(tgt_clean):
        primary = tgt_clean
    else:
        primary = disp_clean or tgt_clean

    if not primary:
        return []

    cands: List[str] = [primary]

    # 2) 装饰符号替换为空格并折叠空白
    core = _CORE_DECOR_RE.sub(" ", primary)
    core = re.sub(r"\s+", " ", core).strip(" -")
    if core and core != primary:
        cands.append(core)

    # 3) 最长连续 CJK/alnum 词（长度 >= 2），按长度降序保序
    raw_tokens = [tok.strip("-") for tok in _TOKEN_SPLIT_RE.split(core or primary) if tok.strip("-")]
    seen_tok: List[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok not in seen_tok:
            seen_tok.append(tok)
    seen_tok.sort(key=lambda t: -len(t))
    cands.extend(seen_tok)

    # 4) 纯实义前缀切片
    compact = re.sub(r"[^A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff]+", "", core or primary)
    if len(compact) >= 4:
        for plen in (8, 4, 2):
            if len(compact) > plen:
                cands.append(compact[:plen])

    out: List[str] = []
    for k in cands:
        k = (k or "").strip()
        if k and k not in out:
            out.append(k)
            if len(out) >= max_keys:
                break
    return out


# ---------------------------------------------------------------------------
# 窗口
# ---------------------------------------------------------------------------
def init_com() -> None:
    """在当前线程初始化 COM。

    uiautomation 依赖 COM；在后台线程里创建控件对象前必须调用，
    否则会拿不到控件树（表现为「gate 未生效」）。可重复调用。
    """
    try:
        ctypes.windll.ole32.CoInitializeEx(0, 0x2)  # COINIT_APARTMENTTHREADED
    except Exception:
        pass


def _get_window_pid(hwnd: int) -> int:
    """获取窗口所属进程 PID（优先 win32process，退化走 ctypes）。"""
    try:
        if win32process is not None:
            _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid:
                return int(pid)
    except Exception:
        pass
    try:
        pid_val = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(
            ctypes.c_void_p(hwnd), ctypes.byref(pid_val)
        )
        return int(pid_val.value or 0)
    except Exception:
        return 0


def find_wechat_windows(
    restore: bool = True,
    include_iconic: bool = False,
    lock: Any = None,
) -> List[Dict[str, Any]]:
    """枚举当前所有微信主窗口（支持多开），按面积降序、hwnd 升序排列。

    每项包含 ``{"hwnd", "pid", "title", "cls", "rect", "area"}``。
    注意最小化的情况：窗口最小化时 GetWindowRect 会返回图标尺寸（实测 160x28），
    ``restore=True`` 时先恢复再重新量尺寸；``restore=False`` 且 ``include_iconic=True``
    时保留最小化窗口，供后台账号绑定使用。
    """
    if win32gui is None:
        return []
    found: List[Dict[str, Any]] = []

    def _rect(hwnd):
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        return int(l), int(t), int(r), int(b)

    def _cb(hwnd, _):
        try:
            cls = win32gui.GetClassName(hwnd)
            # 兼容微信 4.x（Qt51514QWindowIcon / Qt624QWindowIcon …）与微信 3.x（WeChatMainWndForPC）
            ctype = detect_wechat_client_type(cls)
            if not ctype:
                return True
            title = win32gui.GetWindowText(hwnd)
            if not any(x in title for x in WECHAT_TITLE_HINTS):
                return True

            l, t, r, b = _rect(hwnd)
            w, h = r - l, b - t
            is_iconic = False
            is_hidden = False
            try:
                is_iconic = bool(win32gui.IsIconic(hwnd))
            except Exception:
                is_iconic = False
            try:
                if hasattr(win32gui, "IsWindowVisible"):
                    is_hidden = not bool(win32gui.IsWindowVisible(hwnd))
            except Exception:
                is_hidden = False

            if (w < 300 or h < 300) and restore and (is_iconic or is_hidden):
                # 最小化或藏入托盘（SW_HIDE）→ 先恢复，再重新量尺寸
                try:
                    with _resolve_lock(lock):
                        if win32con is not None:
                            if is_hidden and hasattr(win32con, "SW_SHOW"):
                                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                            if hasattr(win32con, "SW_RESTORE"):
                                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                    time.sleep(0.35)
                except Exception:
                    pass
                l, t, r, b = _rect(hwnd)
                w, h = r - l, b - t
                try:
                    is_iconic = bool(win32gui.IsIconic(hwnd))
                except Exception:
                    is_iconic = False
                try:
                    if hasattr(win32gui, "IsWindowVisible"):
                        is_hidden = not bool(win32gui.IsWindowVisible(hwnd))
                except Exception:
                    is_hidden = False

            # 门槛不能定太高：窗口被拖小是常态（实测见过 296x388），
            # 只要是个能用的窗口就收进来（或后台绑定允许保留最小化/托盘隐藏窗口）。
            if w < MIN_WINDOW_SIDE or h < MIN_WINDOW_SIDE:
                if not (include_iconic and not restore and (is_iconic or is_hidden)):
                    return True

            pid = _get_window_pid(hwnd)
            found.append({
                "hwnd": int(hwnd),
                "pid": int(pid),
                "title": title,
                "cls": cls,
                "rect": (l, t, r, b),
                "area": int(max(0, w) * max(0, h)),
                "client_type": ctype,
                "is_iconic": is_iconic,
                "is_hidden": is_hidden,
            })
        except Exception:
            pass
        return True

    win32gui.EnumWindows(_cb, None)
    found.sort(key=lambda item: (-item["area"], item["hwnd"]))
    # 同一微信进程（pid > 0）只保留面积最大的主窗口，避免独立聊天窗等子窗口被当成多个在线实例
    deduped: List[Dict[str, Any]] = []
    seen_pids: set = set()
    for item in found:
        pid = item.get("pid", 0)
        if pid and pid > 0:
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
        deduped.append(item)
    return deduped


def find_wechat_window(restore: bool = True, lock: Any = None) -> Optional[int]:
    """找到微信主窗口句柄（向后兼容单实例调用，返回面积最大的主窗口）。"""
    windows = (
        find_wechat_windows(restore=restore, lock=lock)
        if lock is not None
        else find_wechat_windows(restore=restore)
    )
    return windows[0]["hwnd"] if windows else None


def bind_wechat_instances(
    db_dir: Optional[str] = None,
    windows: Optional[List[Dict[str, Any]]] = None,
    restore: bool = True,
    refresh: bool = False,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """延迟转发至 ``contacts.bind_wechat_instances``，避免模块级循环导入。"""
    import contacts as _contacts_mod
    return _contacts_mod.bind_wechat_instances(
        db_dir=db_dir,
        windows=windows,
        restore=restore,
        refresh=bool(refresh or force_refresh),
    )


def _attach_and_foreground(hwnd: int) -> None:
    """尝试把 hwnd 切到前台；受 Windows 前台锁定时用 AttachThreadInput 兜底。

    调用方必须已持有交互锁。
    """
    if win32gui is None or not hwnd:
        return
    try:
        win32gui.SetForegroundWindow(hwnd)
        return
    except Exception:
        pass
    try:
        fg = win32gui.GetForegroundWindow()
        cur = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = ctypes.windll.user32.GetWindowThreadProcessId(fg, None)
        if fg_tid and fg_tid != cur:
            ctypes.windll.user32.AttachThreadInput(cur, fg_tid, True)
        try:
            win32gui.SetForegroundWindow(hwnd)
            if hasattr(win32gui, "BringWindowToTop"):
                win32gui.BringWindowToTop(hwnd)
        finally:
            if fg_tid and fg_tid != cur:
                ctypes.windll.user32.AttachThreadInput(cur, fg_tid, False)
    except Exception:
        pass


def ensure_window_visible(
    hwnd: int,
    lock: Any = None,
    fast_if_visible: bool = False,
) -> bool:
    """把微信窗口真正叫到前台，返回是否成功。

    微信最小化到托盘时窗口是 ``SW_HIDE``（不是 IsIconic），此时 Qt 不会
    构建 mmui 子控件树，gate 再怎么写也拿不到控件 —— 这是「控件树未能
    实体化」最常见的原因。必须 SHOW + RESTORE + 前台三重保险，并**验证**
    IsWindowVisible；SetForegroundWindow 受 Windows 前台锁定限制会失败，
    用 AttachThreadInput 兜底，失败也不能静默吞掉。

    锁纪律：ShowWindow / SetForegroundWindow 在锁内原子执行；只有从
    最小化/隐藏状态实际恢复时才在**锁外**静置 0.8s，绝不持锁睡眠。
    """
    if win32gui is None or not hwnd:
        return False
    if hasattr(win32gui, "IsWindow"):
        try:
            if not win32gui.IsWindow(hwnd):
                return False
        except Exception:
            return False
    need_wait = False
    visible = False
    try:
        with _resolve_lock(lock):
            was_iconic = bool(win32gui.IsIconic(hwnd)) if hasattr(win32gui, "IsIconic") else False
            was_visible = bool(win32gui.IsWindowVisible(hwnd)) if hasattr(win32gui, "IsWindowVisible") else True
            need_wait = bool(was_iconic or not was_visible)
            if (was_iconic or not was_visible) and win32con is not None:
                if not was_visible and hasattr(win32con, "SW_SHOW"):
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                if hasattr(win32con, "SW_RESTORE"):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if (not fast_if_visible or need_wait) and win32con is not None:
                if hasattr(win32con, "SW_SHOW"):
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                if hasattr(win32con, "SW_SHOWNORMAL"):
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNORMAL)
            fg = 0
            if hasattr(win32gui, "GetForegroundWindow"):
                try:
                    fg = win32gui.GetForegroundWindow()
                except Exception:
                    fg = 0
            if not fast_if_visible or need_wait or fg != hwnd:
                _attach_and_foreground(hwnd)
            if need_wait and hasattr(win32gui, "UpdateWindow"):
                try:
                    win32gui.UpdateWindow(hwnd)
                except Exception:
                    pass
            visible = bool(win32gui.IsWindowVisible(hwnd)) if hasattr(win32gui, "IsWindowVisible") else True
    except Exception:
        return False
    if need_wait:
        time.sleep(0.8)
    return visible


def capture_window_state(hwnd: int) -> Dict[str, Any]:
    """记录操作前微信窗口的可见/最小化状态以及用户当前的前台窗口句柄。"""
    state: Dict[str, Any] = {
        "prev_fg": 0,
        "was_iconic": False,
        "was_visible": True,
    }
    if win32gui is None:
        return state
    try:
        if hasattr(win32gui, "GetForegroundWindow"):
            fg = int(win32gui.GetForegroundWindow() or 0)
            if fg and fg != int(hwnd or 0):
                state["prev_fg"] = fg
    except Exception:
        pass
    if hwnd:
        try:
            if hasattr(win32gui, "IsIconic"):
                state["was_iconic"] = bool(win32gui.IsIconic(hwnd))
        except Exception:
            pass
        try:
            if hasattr(win32gui, "IsWindowVisible"):
                state["was_visible"] = bool(win32gui.IsWindowVisible(hwnd))
        except Exception:
            pass
    return state


def restore_window_state(
    hwnd: int,
    state: Optional[Dict[str, Any]],
    lock: Any = None,
) -> None:
    """在原子临界区内把微信退回操作前状态，并尽量恢复用户原前台窗口。"""
    if not state or win32gui is None or not hwnd:
        return
    try:
        with _resolve_lock(lock):
            if hasattr(win32gui, "IsWindow") and not win32gui.IsWindow(hwnd):
                return
            if not state.get("was_visible", True):
                if win32con is not None and hasattr(win32con, "SW_HIDE"):
                    win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
            elif state.get("was_iconic", False):
                if win32con is not None and hasattr(win32con, "SW_MINIMIZE"):
                    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            elif state.get("prev_fg") and win32con is not None and hasattr(win32gui, "SetWindowPos") and hasattr(win32con, "HWND_BOTTOM"):
                try:
                    win32gui.SetWindowPos(
                        hwnd,
                        win32con.HWND_BOTTOM,
                        0, 0, 0, 0,
                        getattr(win32con, "SWP_NOMOVE", 2)
                        | getattr(win32con, "SWP_NOSIZE", 1)
                        | getattr(win32con, "SWP_NOACTIVATE", 16),
                    )
                except Exception:
                    pass
            prev_fg = int(state.get("prev_fg") or 0)
            if prev_fg and prev_fg != int(hwnd):
                if not hasattr(win32gui, "IsWindow") or win32gui.IsWindow(prev_fg):
                    _attach_and_foreground(prev_fg)
    except Exception:
        pass


# 已实测能正常热激活 gate 并物化出 mmui 控件树的微信版本。
# 版本只用于诊断信息，不参与放行判断 —— 能不能用一律看 _uia_ready()。
VERIFIED_WECHAT_VERSIONS = ("4.1.15.13", "4.1.15.53", "4.2.0.13")


_VERSION_DIR_RE = re.compile(r"^\[?(\d+\.\d+(?:\.\d+)*)\]?$")


def _pe_file_version(path: str) -> Optional[str]:
    """从 PE 文件资源读取版本号（失败返回 None）。"""
    if not path or not os.path.isfile(path):
        return None
    try:
        ver_dll = ctypes.windll.version
        size = ver_dll.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver_dll.GetFileVersionInfoW(path, 0, size, buf):
            return None

        class _VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", ctypes.c_uint32),
                ("dwStrucVersion", ctypes.c_uint32),
                ("dwFileVersionMS", ctypes.c_uint32),
                ("dwFileVersionLS", ctypes.c_uint32),
                ("dwProductVersionMS", ctypes.c_uint32),
                ("dwProductVersionLS", ctypes.c_uint32),
                ("dwFileFlagsMask", ctypes.c_uint32),
                ("dwFileFlags", ctypes.c_uint32),
                ("dwFileOS", ctypes.c_uint32),
                ("dwFileType", ctypes.c_uint32),
                ("dwFileSubtype", ctypes.c_uint32),
                ("dwFileDateMS", ctypes.c_uint32),
                ("dwFileDateLS", ctypes.c_uint32),
            ]

        ptr = ctypes.POINTER(_VS_FIXEDFILEINFO)()
        ln = ctypes.c_uint(0)
        if not ver_dll.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(ln)):
            return None
        ffi = ptr.contents
        if ffi.dwSignature != 0xFEEF04BD:
            return None
        return "%d.%d.%d.%d" % (
            (ffi.dwFileVersionMS >> 16) & 0xFFFF,
            ffi.dwFileVersionMS & 0xFFFF,
            (ffi.dwFileVersionLS >> 16) & 0xFFFF,
            ffi.dwFileVersionLS & 0xFFFF,
        )
    except Exception:
        return None


def detect_wechat_version() -> Optional[str]:
    """推断正在运行的微信版本（同时支持 4.x ``Weixin.exe`` 与 3.x ``WeChat.exe``）。"""
    try:
        import psutil
    except Exception:
        return None

    exe_4x = None
    exe_3x = None
    try:
        for p in psutil.process_iter(["name", "exe"]):
            try:
                pname = (p.info.get("name") or "").lower()
                e = p.info.get("exe")
                if not e:
                    continue
                if pname.startswith("weixin") and exe_4x is None:
                    exe_4x = e
                elif (pname == "wechat.exe" or pname == "wechat" or pname.startswith("wechat.")) and exe_3x is None:
                    exe_3x = e
            except Exception:
                continue
    except Exception:
        return None

    for exe, dll_name in ((exe_4x, "Weixin.dll"), (exe_3x, "WeChatWin.dll")):
        if not exe:
            continue
        base = os.path.dirname(exe)
        # 情况 A：exe 自身就在版本目录里（含 3.x `[3.9.10.27]`）
        m_base = _VERSION_DIR_RE.match(os.path.basename(base))
        if m_base:
            return m_base.group(1)

        # 情况 B：启动器旁边按版本命名的子目录（4.x Weixin.dll / 3.x [3.9.x]\WeChatWin.dll）
        try:
            cands = []
            for n in os.listdir(base):
                full = os.path.join(base, n)
                m = _VERSION_DIR_RE.match(n)
                if not (os.path.isdir(full) and m):
                    continue
                dll = os.path.join(full, dll_name)
                cands.append((os.path.getmtime(dll) if os.path.exists(dll) else 0, m.group(1)))
            if cands:
                cands.sort(reverse=True)
                return cands[0][1]
        except Exception:
            pass

        # 情况 C：回退读取 DLL / EXE 文件版本信息
        for fp in (os.path.join(base, dll_name), exe):
            ver = _pe_file_version(fp)
            if ver:
                return ver
    return None


# ---------------------------------------------------------------------------
# UIA gate 热激活 & 就绪探测（兼容 4.x Qt gate 与 3.x 原生 MSAA/UIA）
# ---------------------------------------------------------------------------
def _3x_tree_ready(root) -> bool:
    """微信 3.x 原生窗口无 mmui::MainView，存在有效子控件或 Edit/List 即就绪。"""
    if root is None:
        return False
    try:
        children = root.GetChildren()
        if children:
            return True
    except Exception:
        pass
    try:
        ed = root.EditControl(searchDepth=12)
        if ed is not None and ed.Exists(0.2):
            return True
    except Exception:
        pass
    try:
        lst = root.ListControl(searchDepth=12)
        if lst is not None and lst.Exists(0.2):
            return True
    except Exception:
        pass
    return False


def wake_accessibility(hwnd: int, retries: int = 3, lock: Any = None, skip_visible: bool = False) -> bool:
    """热激活 accessibility gate 并校验控件树是否实体化（3.x 原生直通，4.x 唤醒 Qt gate）。"""
    ctype = _window_client_type(hwnd)
    for i in range(retries):
        # ensure_window_visible 自己管理短临界区，restore 静置 0.8s 在锁外完成；
        # 此处绝不可把 ensure_window_visible 包在 _resolve_lock(lock) 里，否则
        # 0.8s 睡眠会持锁阻塞另一实例。
        if not skip_visible:
            ensure_window_visible(hwnd, lock=lock, fast_if_visible=True)
        if ctype != "3x":
            with _resolve_lock(lock):
                try:
                    from wechatauto import accessibility as _acc
                    try:
                        _acc.wake([hwnd], set_flag=True, verify=True)
                    except Exception:
                        pass
                except Exception:
                    pass

        if _uia_ready(hwnd, timeout=4.0, lock=lock):
            return True
        if i + 1 < retries:
            time.sleep(1.0)
    return False


def _count_mmui(root, max_depth: int = 4) -> int:
    """统计树里出现多少个 mmui:: 控件（gate 生效的直接证据）。"""
    n = 0
    stack = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            children = node.GetChildren()
        except Exception:
            continue
        for ch in children:
            try:
                if (ch.ClassName or "").startswith("mmui::"):
                    n += 1
            except Exception:
                pass
            stack.append((ch, depth + 1))
    return n


def _uia_ready(hwnd: int, timeout: float = 5.0, need: int = 3, lock: Any = None) -> bool:
    """检查控件树是否已实体化。3.x 只需有效子控件树，4.x 需 MainView 或 >= need 个 mmui:: 控件。"""
    ctype = _window_client_type(hwnd)
    deadline = time.time() + timeout
    # 只读树探测绝不能持有全局 INTERACTION_LOCK（Exists(0.4) 轮询会阻塞
    # 另一微信实例的发送）；只有调用方显式传入自定义 per-engine lock 时
    # 才用该局部锁做树读取互斥。
    tree_lock = lock if (lock is not None and lock is not INTERACTION_LOCK) else None

    def _probe(root_ctrl) -> bool:
        if root_ctrl is None:
            return False
        if ctype == "3x":
            return _3x_tree_ready(root_ctrl)
        if root_ctrl.GroupControl(searchDepth=30, AutomationId="MainView").Exists(0.4):
            return True
        if _count_mmui(root_ctrl, 6) >= need:
            return True
        return False

    while time.time() < deadline:
        try:
            root = auto.ControlFromHandle(hwnd)
            if root is not None:
                if tree_lock is not None:
                    with tree_lock:
                        if _probe(root):
                            return True
                else:
                    if _probe(root):
                        return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


# ---------------------------------------------------------------------------
# 截图
# ---------------------------------------------------------------------------
def capture_window(hwnd: int, out_path: str) -> bool:
    """PrintWindow 全内容渲染截图（不依赖窗口是否在前台/被遮挡）。"""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    try:
        from PIL import Image
        import win32ui
    except Exception:
        return False
    if win32gui is None:
        return False

    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        return False

    hwnd_dc = mfc_dc = save_dc = None
    try:
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)

        ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), PW_RENDERFULLCONTENT)
        if not ok:
            ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)

        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits,
                               "raw", "BGRX", 0, 1)
        img.save(out_path, "PNG")
        return True
    except Exception:
        return False
    finally:
        try:
            if save_dc:
                save_dc.DeleteDC()
            if mfc_dc:
                mfc_dc.DeleteDC()
            if hwnd_dc:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 透明渲染层穿透点击（兼容 Win32 4.x MMUIRenderSubWindowHW 与无参 Mock.Click）
# ---------------------------------------------------------------------------
def _clear_transparent_chain(x: int, y: int, target_hwnd: int = 0) -> List[Tuple[int, int]]:
    """摘掉目标窗口在 ``(x, y)`` 处子窗口链上的 ``WS_EX_TRANSPARENT``。"""
    if not target_hwnd:
        return []
    try:
        from ctypes import wintypes
        u = ctypes.windll.user32
        if not u.IsWindow(int(target_hwnd)):
            return []
        target_pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(int(target_hwnd), ctypes.byref(target_pid))
        cur = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    except Exception:
        return []
    saved: List[Tuple[int, int]] = []
    for _ in range(6):
        if not cur:
            break
        try:
            if target_pid.value:
                cpid = ctypes.c_ulong(0)
                u.GetWindowThreadProcessId(int(cur), ctypes.byref(cpid))
                if cpid.value and cpid.value != target_pid.value:
                    break
            ex = ctypes.c_long(u.GetWindowLongW(int(cur), GWL_EXSTYLE)).value & 0xFFFFFFFF
            if ex & WS_EX_TRANSPARENT:
                u.SetWindowLongW(int(cur), GWL_EXSTYLE, ex & ~WS_EX_TRANSPARENT)
                saved.append((int(cur), ex))
            cur = u.GetParent(int(cur))
        except Exception:
            break
    if saved:
        time.sleep(0.03)
    return saved


def _restore_transparent_chain(saved: List[Tuple[int, int]]) -> None:
    if not saved:
        return
    try:
        u = ctypes.windll.user32
        for h, ex in saved:
            try:
                u.SetWindowLongW(int(h), GWL_EXSTYLE, int(ex))
            except Exception:
                pass
    except Exception:
        pass


def _click_control(ctrl: Any, hwnd: int = 0) -> bool:
    """用零参数 ``ctrl.Click()`` 点击控件，并在真实 4.x 窗口上处理 ``WS_EX_TRANSPARENT``。"""
    if ctrl is None:
        return False
    saved: List[Tuple[int, int]] = []
    try:
        rect = getattr(ctrl, "BoundingRectangle", None)
        if rect is not None and hwnd:
            cx = int((rect.left + rect.right) / 2)
            cy = int((rect.top + rect.bottom) / 2)
            if (rect.right - rect.left) > 0 and (rect.bottom - rect.top) > 0:
                saved = _clear_transparent_chain(cx, cy, target_hwnd=hwnd)
        ctrl.Click()
        return True
    except Exception:
        return False
    finally:
        _restore_transparent_chain(saved)


# ---------------------------------------------------------------------------
# 发送引擎
# ---------------------------------------------------------------------------
class SendEngine:
    @property
    def client_type(self) -> str:
        cached = getattr(self, "_client_type", None)
        if cached in ("3x", "4x"):
            return cached
        hwnd = getattr(self, "hwnd", 0)
        if win32gui is not None and hwnd and hasattr(win32gui, "GetClassName"):
            try:
                ctype = detect_wechat_client_type(win32gui.GetClassName(hwnd) or "")
                if ctype:
                    return ctype
            except Exception:
                pass
        root = getattr(self, "root", None)
        if root is not None:
            try:
                cls = getattr(root, "ClassName", "") or ""
                if WECHAT_3X_CLASS in cls:
                    return "3x"
            except Exception:
                pass
        return "4x"

    def _window_rect(self) -> Tuple[int, int, int, int]:
        hwnd = getattr(self, "hwnd", 0)
        if win32gui is not None and hwnd and hasattr(win32gui, "GetWindowRect"):
            try:
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                return int(l), int(t), int(r), int(b)
            except Exception:
                pass
        return (0, 0, 0, 0)

    def _dpi_scale(self) -> float:
        hwnd = getattr(self, "hwnd", 0)
        try:
            u = ctypes.windll.user32
            if hwnd and hasattr(u, "GetDpiForWindow"):
                dpi = u.GetDpiForWindow(int(hwnd))
                if dpi and dpi > 0:
                    return float(dpi) / 96.0
        except Exception:
            pass
        return 1.0

    def _lock(self):
        return getattr(self, "interaction_lock", None) or INTERACTION_LOCK

    def _locked(self):
        return self._lock()

    def _reassert_foreground(self) -> bool:
        """在已持交互锁的临界区内快速确认窗口可见并切回 OS 前台，绝不在锁内 sleep。

        Route 2A（DWMWA_CLOAK + 进程内消息）模式下严禁抢全局前台，直接返回 True。
        """
        if getattr(self, "_no_foreground_mode", False):
            return True
        hwnd = getattr(self, "hwnd", None)
        if win32gui is None or not hwnd:
            return False
        if hasattr(win32gui, "IsWindow"):
            try:
                if not win32gui.IsWindow(hwnd):
                    return False
            except Exception:
                return False
        try:
            if hasattr(win32gui, "IsIconic") and win32gui.IsIconic(hwnd):
                if hasattr(win32gui, "ShowWindow") and win32con is not None:
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if hasattr(win32gui, "IsWindowVisible") and not win32gui.IsWindowVisible(hwnd):
                if hasattr(win32gui, "ShowWindow") and win32con is not None:
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            fg = 0
            if hasattr(win32gui, "GetForegroundWindow"):
                try:
                    fg = win32gui.GetForegroundWindow()
                except Exception:
                    fg = 0
            if fg != hwnd:
                _attach_and_foreground(hwnd)
            return True
        except Exception:
            return False

    def _get_db(self):
        injected = getattr(self, "db", None)
        if injected is not None:
            return injected
        acc = getattr(self, "account", None)
        db_dir = getattr(self, "db_dir", None)
        if db_dir:
            try:
                import contacts as C
                return C.get_db(acc, db_dir=db_dir)
            except TypeError:
                from wechatauto import WeChatDB
                db = WeChatDB(db_dir=db_dir, account=acc) if acc else WeChatDB(db_dir=db_dir)
                if acc and getattr(db, "account", None) != acc:
                    raise RuntimeError("账号 %s 数据库不匹配" % acc)
                return db
        import contacts as C
        return C.get_db(acc)

    def _uia_alive(self) -> bool:
        """控件树现在还在不在（廉价只读检查，不持全局 INTERACTION_LOCK）。"""
        try:
            ctype = self.client_type
            lock = self._lock()
            tree_lock = lock if (lock is not None and lock is not INTERACTION_LOCK) else None

            def _check(root_ctrl) -> bool:
                if root_ctrl is None:
                    return False
                if ctype == "3x":
                    return _3x_tree_ready(root_ctrl)
                if _count_mmui(root_ctrl, 4) >= 1:
                    return True
                return root_ctrl.GroupControl(searchDepth=30,
                                              AutomationId="MainView").Exists(0.25)

            if tree_lock is not None:
                with tree_lock:
                    return _check(auto.ControlFromHandle(self.hwnd))
            return _check(auto.ControlFromHandle(self.hwnd))
        except Exception:
            return False

    def ensure_alive(self) -> bool:
        """确保控件树可用；不在就重新唤醒 gate（自愈）。

        实测（微信 4.2.0.11）：界面状态变化之后（按 Esc 关浮层、打开搜一搜
        面板等），微信会重建 MMUI 渲染子窗口，控件树随之消失。
        这不是"版本不支持"，因为**重新写一次 gate 字节就能恢复**，
        不必重启微信 —— 所以不能只在启动时唤醒一次。
        """
        if self._uia_alive():
            return True
        lock = self._lock()
        for _ in range(3):
            try:
                init_com()
                wake_accessibility(self.hwnd, retries=1, lock=lock)
            except Exception:
                pass
            time.sleep(1.2)
            if self._uia_alive():
                return True
        return False

    def __init__(
        self,
        hwnd: Optional[int] = None,
        account: Optional[str] = None,
        db_dir: Optional[str] = None,
        should_stop=None,
        interaction_lock: Any = None,
        db: Any = None,
        silent_send: bool = True,
        silent_hook: bool = False,
        log_fn=None,
    ):
        # 兼容极少数把 should_stop 当作第 2 个位置参数的旧调用
        if callable(account) and should_stop is None:
            should_stop = account
            account = None

        # 必须先在当前线程初始化 COM，否则后台线程拿不到控件树
        init_com()
        self.account = (account or "").strip() or None
        self.db_dir = db_dir
        self.db = db
        self.interaction_lock = interaction_lock if interaction_lock is not None else INTERACTION_LOCK
        self.silent_send = bool(silent_send)
        self.silent_hook = bool(silent_hook)
        self.log_fn = log_fn
        self._send_count = 0
        self._no_foreground_mode = False

        resolved_hwnd = hwnd
        if not resolved_hwnd and self.account:
            try:
                bindings = bind_wechat_instances(db_dir=self.db_dir, restore=False)
                for item in bindings:
                    if item.get("bound") and item.get("account") == self.account and item.get("hwnd"):
                        resolved_hwnd = int(item["hwnd"])
                        break
            except Exception:
                resolved_hwnd = None
            if not resolved_hwnd:
                raise RuntimeError("未找到账号 %s 对应的微信主窗口，请确认该微信已登录" % self.account)
        if not resolved_hwnd:
            wins = find_wechat_windows(restore=False, include_iconic=True)
            resolved_hwnd = wins[0]["hwnd"] if wins else find_wechat_window()
        self.hwnd = resolved_hwnd
        if not self.hwnd:
            raise RuntimeError("未找到微信主窗口，请先启动并登录微信")
        self.root = None
        if win32gui is not None and hasattr(win32gui, "GetClassName"):
            try:
                ctype = detect_wechat_client_type(win32gui.GetClassName(self.hwnd) or "")
                if ctype:
                    self._client_type = ctype
            except Exception:
                pass
        # 最近一次成功打开的会话 username，避免重名联系人连续发送时误判为已在目标会话
        self._last_opened_username: Optional[str] = None
        # 最近一次 open_chat 失败的原因与诊断 token（供日志与排查展示）
        self.last_open_error: Optional[str] = None
        self.last_open_reason: Optional[str] = None
        self.last_session_error: Optional[str] = None
        # 取消回调：一次发送最长可能几十秒，不能只在「两条之间」判停止，
        # 必须能在发送过程内部被叫停（否则点了停止还会继续发下一条）。
        self.should_stop = should_stop or (lambda: False)
        import silent_hook as _sh
        init_ctx = _sh.enter_silent_session(
            self.hwnd,
            silent_send=self.silent_send,
            use_hook=self.silent_hook,
            lock=self._lock(),
        )
        self._no_foreground_mode = (init_ctx.get("tier") == _sh.TIER_1A_DWM)
        try:
            self._ensure_uia()
        finally:
            self._no_foreground_mode = False
            _sh.exit_silent_session(init_ctx, lock=self._lock())

    def _log(self, level: str, msg: str) -> None:
        fn = getattr(self, "log_fn", None)
        if callable(fn):
            try:
                fn(level, msg)
            except Exception:
                pass

    def _ensure_visible(self) -> None:
        if getattr(self, "_no_foreground_mode", False):
            return
        ensure_window_visible(self.hwnd, lock=self._lock(), fast_if_visible=True)

    def _click(self, ctrl: Any) -> bool:
        if getattr(self, "_no_foreground_mode", False):
            import silent_hook as _sh
            return _sh.inproc_click_control(self.hwnd, ctrl)
        return _click_control(ctrl, hwnd=self.hwnd)

    def _send_vk(self, vk: int, ctrl: bool = False, fallback_keys: str = "", target_ctrl: Any = None, wait_s: float = 0.08) -> None:
        if getattr(self, "_no_foreground_mode", False):
            import silent_hook as _sh
            _sh.inproc_send_key(self.hwnd, vk, ctrl=ctrl)
            return
        tgt = target_ctrl if target_ctrl is not None else auto
        tgt.SendKeys(fallback_keys, waitTime=wait_s)

    def _send_chars(self, text: str, target_ctrl: Any = None, wait_s: float = 0.03) -> None:
        if getattr(self, "_no_foreground_mode", False):
            import silent_hook as _sh
            _sh.inproc_send_text(self.hwnd, text)
            return
        tgt = target_ctrl if target_ctrl is not None else auto
        tgt.SendKeys(text, waitTime=wait_s)

    def cancelled(self) -> bool:
        try:
            return bool(self.should_stop())
        except Exception:
            return False

    def _ensure_uia(self) -> None:
        """确保控件树可用。

        实测：gate 的唤醒**首次经常失败、隔几秒重试才成功**
        （用户日志里就是 16:13:57 失败、16:14:57 成功）。
        所以这里分多轮尝试，每轮之间给微信一点时间，
        而不是一次失败就把整个任务判死。
        """
        lock = self._lock()
        # 可见性切换内部的原子段自带短锁（只有从最小化/隐藏恢复时才在锁外等 0.8s）
        self._ensure_visible()
        for attempt in range(1, 5):
            if wake_accessibility(self.hwnd, retries=1, lock=lock, skip_visible=bool(getattr(self, "_no_foreground_mode", False))):
                with lock:
                    self.root = auto.ControlFromHandle(self.hwnd)
                if self.root is not None:
                    return
            if attempt < 4:
                time.sleep(2.5)
        self.root = None

        # 4 轮都失败。这里的表述必须准确且可操作：
        # 不再说「版本不支持 / 请退回旧版」（4.2.0.13 实测可用），
        # 而是给出真正能解决问题的三步，并说明本地库导出不受影响。
        ver = detect_wechat_version()
        hint = ("\n检测到的微信版本：%s" % (ver or "未知"))
        raise RuntimeError(
            "微信控件树没能物化出可操作的 mmui 子控件（gate 已写入但树仍是空壳）。"
            "请依次试：\n"
            "  1. 把微信窗口从托盘点开、保持在屏幕前台，别最小化；\n"
            "  2. 完全退出微信后重新登录（冷启动会重建控件树），再点「探测控件树」；\n"
            "  3. 仍不行就重启一次本程序。\n"
            "本地库导出不依赖控件树，可以照常使用。" + hint
        )

    # -- 控件查找 ----------------------------------------------------------
    SEARCH_EDIT_EXCLUDE_ANCESTORS = (
        "chat_history",
        "group_member",
        "chat_detail",
        "Forward",
        "search_record",
        "聊天记录",
        "查找聊天内容",
        "ChatHistory",
    )
    NETWORK_ROW_HINTS = (
        "搜索网络结果",
        "搜一搜",
        "网络查找",
        "查找微信号",
        "微信号/手机号",
        "网络结果",
        "搜索文章",
    )
    STOP_SECTION_HINTS = ("聊天记录",) + NETWORK_ROW_HINTS
    SKIP_SECTION_HEADERS = {
        "最常使用",
        "最近使用",
        "联系人",
        "群聊",
        "公众号",
        "企业微信联系人",
        "功能",
        "更多联系人",
        "更多群聊",
    }

    @classmethod
    def _has_excluded_ancestor(cls, ctrl: Any, max_hops: int = 8) -> bool:
        cur = ctrl
        for hop in range(max_hops):
            if cur is None:
                return False
            try:
                aid = str(getattr(cur, "AutomationId", "") or "")
                cname = str(getattr(cur, "ClassName", "") or "")
                nm = str(getattr(cur, "Name", "") or "")
                if hop == 0 and (cname == "mmui::ChatInputField" or nm in ("输入", "Input")):
                    return True
                for bad in cls.SEARCH_EDIT_EXCLUDE_ANCESTORS:
                    if bad in aid or bad in cname or bad in nm:
                        return True
                if not hasattr(cur, "GetParentControl"):
                    return False
                nxt = cur.GetParentControl()
                if nxt is None or nxt is cur:
                    return False
                cur = nxt
            except Exception:
                return False
        return False

    def _walk_controls(self, root: Any, max_depth: int = 12):
        if root is None or not hasattr(root, "GetChildren"):
            return
        stack = [(root, 0)]
        while stack:
            node, depth = stack.pop(0)
            if depth > max_depth:
                continue
            try:
                children = node.GetChildren() or []
            except Exception:
                continue
            for ch in children:
                yield ch
                if depth + 1 <= max_depth:
                    stack.append((ch, depth + 1))

    def _search_box(self, min_width: int = 24):
        """取搜索输入框（兼容 4.x mmui 与 3.x 原生窗口）；不可用或折叠时返回 None。"""
        if self.root is None:
            return None
        ctype = self.client_type
        wl, wt, wr, wb = self._window_rect()
        ww, wh = wr - wl, wb - wt
        cands = []
        try:
            if ctype == "3x":
                for aid in ("search_input", "search_field", "search_edit"):
                    cands.append(self.root.EditControl(searchDepth=30, AutomationId=aid))
                for nm in ("搜索", "Search"):
                    cands.append(self.root.EditControl(searchDepth=30, Name=nm))
                for ch in self._walk_controls(self.root, max_depth=10):
                    try:
                        if getattr(ch, "ControlTypeName", "") == "EditControl":
                            ch_nm = (getattr(ch, "Name", "") or "").strip()
                            ch_aid = (getattr(ch, "AutomationId", "") or "").strip()
                            if ch_nm in ("搜索", "Search") or ch_aid in ("search_input", "search_field", "search_edit"):
                                cands.append(ch)
                    except Exception:
                        continue
            else:
                for aid in ("search_input", "search_field", "search_edit"):
                    cands.append(self.root.EditControl(searchDepth=30, AutomationId=aid))
                cands.append(self.root.EditControl(
                    searchDepth=30, ClassName="mmui::XValidatorTextEdit"))
                cands.append(self.root.EditControl(searchDepth=30, Name="搜索"))
                sf = self.root.GroupControl(searchDepth=30, ClassName="mmui::XSearchField")
                if sf is not None and sf.Exists(0.2):
                    cands.append(sf.EditControl(searchDepth=6))
        except Exception:
            return None

        for ed in cands:
            try:
                if ed is None or not ed.Exists(0.25):
                    continue
                if self._has_excluded_ancestor(ed):
                    continue
                ed_aid = str(getattr(ed, "AutomationId", "") or "")
                ed_cls = str(getattr(ed, "ClassName", "") or "")
                ed_nm = str(getattr(ed, "Name", "") or "")
                has_search_id = (
                    ed_aid in ("search_input", "search_field", "search_edit")
                    or ed_cls == "mmui::XValidatorTextEdit"
                    or ed_nm in ("搜索", "Search")
                )
                r = getattr(ed, "BoundingRectangle", None)
                if r is not None:
                    if (r.right - r.left) < min_width or (r.bottom - r.top) < 10:
                        continue
                    if ctype == "3x" and ww > 0 and wh > 0:
                        if r.top > wt + int(wh * 0.28) or r.left > wl + int(ww * 0.58):
                            continue
                elif not has_search_id:
                    continue
                if not has_search_id and ed_cls == "mmui::ChatInputField":
                    continue
                return ed
            except Exception:
                continue
        return None

    def _click_search_icon(self) -> bool:
        if self.root is None:
            return False
        c = self._search_field_container()
        if c is not None:
            try:
                for ch in (c.GetChildren() or []):
                    if getattr(ch, "ControlTypeName", "") == "ButtonControl" and not self._has_excluded_ancestor(ch):
                        with self._lock():
                            self._reassert_foreground()
                            self._click(ch)
                        return True
            except Exception:
                pass
        try:
            btn = self.root.ButtonControl(searchDepth=30, Name="搜索")
            if btn is not None and btn.Exists(0.25) and not self._has_excluded_ancestor(btn):
                with self._lock():
                    self._reassert_foreground()
                    self._click(btn)
                return True
        except Exception:
            pass
        return False

    def _activate_chat_tab(self) -> bool:
        if self.root is None:
            return False
        for tab_name in ("微信", "聊天", "Chats"):
            try:
                tab = self.root.ButtonControl(searchDepth=30, Name=tab_name)
                if tab is not None and tab.Exists(0.3):
                    with self._lock():
                        self._reassert_foreground()
                        self._click(tab)
                    return True
            except Exception:
                continue
        return False

    def _geometric_search_focus(self) -> bool:
        """窄窗/DPI/无 UIA 搜索框的相对几何兜底点击 + Ctrl+F（仅真实 OS 窗口执行）。"""
        hwnd = getattr(self, "hwnd", 0)
        if not hwnd:
            return False
        try:
            u = ctypes.windll.user32
            if not u.IsWindow(int(hwnd)):
                return False
        except Exception:
            return False
        wl, wt, wr, wb = self._window_rect()
        ww, wh = wr - wl, wb - wt
        if ww < MIN_WINDOW_SIDE or wh < MIN_WINDOW_SIDE:
            return False
        dpi_scale = self._dpi_scale()
        x = wl + min(int(ww * 0.22), max(110, int(150 * dpi_scale)))
        y = wt + max(30, min(52, int(wh * 0.05)))
        x = max(wl + 8, min(wr - 8, x))
        y = max(wt + 8, min(wb - 8, y))
        with self._lock():
            self._reassert_foreground()
            saved = _clear_transparent_chain(x, y, target_hwnd=hwnd)
            try:
                ctypes.windll.user32.SetCursorPos(int(x), int(y))
                time.sleep(0.05)
                ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)
                time.sleep(0.03)
                ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)
            except Exception:
                pass
            finally:
                _restore_transparent_chain(saved)
            try:
                auto.SendKeys("{Ctrl}f", waitTime=0.15)
            except Exception:
                pass
        return True

    def _ensure_search_box(self, timeout: float = 4.5):
        """尽最大努力拿到可用的搜索框，失败返回 None（兼容窄窗/折叠图标/3.x/DPI）。"""
        if self.root is None:
            return None
        deadline = time.monotonic() + timeout

        def ok():
            box = self._search_box()
            return box if box is not None and box.Exists(0.2) else None

        box = ok()
        if box is not None:
            return box

        def _send_ctrl_f():
            with self._lock():
                self._reassert_foreground()
                self._send_vk(0x46, ctrl=True, fallback_keys="{Ctrl}f", wait_s=0.15)

        def _tab_then_ctrl_f():
            self._activate_chat_tab()
            time.sleep(0.3)
            _send_ctrl_f()

        wl, wt, wr, wb = self._window_rect()
        ww, wh = wr - wl, wb - wt
        is_narrow = (ww > 0 and wh > 0) and (ww < 560 or wh >= int(ww * 1.15))

        attempts = [
            ("Ctrl+F 唤出搜索", _send_ctrl_f),
            ("点击放大镜图标", self._click_search_icon),
            ("点击搜索框容器", self._click_search_field),
            ("切回聊天栏并Ctrl+F", _tab_then_ctrl_f),
        ]
        if is_narrow:
            # 窄屏下先试放大镜/切标签页也可加速展开
            attempts = [
                ("Ctrl+F 唤出搜索", _send_ctrl_f),
                ("点击放大镜图标", self._click_search_icon),
                ("切回聊天栏并Ctrl+F", _tab_then_ctrl_f),
                ("点击搜索框容器", self._click_search_field),
            ]
        attempts.append(("DPI相对坐标兜底", self._geometric_search_focus))

        for _name, act in attempts:
            if time.monotonic() >= deadline or self.cancelled():
                break
            try:
                act()
            except Exception:
                pass
            time.sleep(0.35)
            box = ok()
            if box is not None:
                return box

        while time.monotonic() < deadline and not self.cancelled():
            box = ok()
            if box is not None:
                return box
            time.sleep(0.2)
        return None

    def _search_field_container(self):
        if self.root is None:
            return None
        c = self.root.GroupControl(searchDepth=30, ClassName="mmui::XSearchField")
        return c if c is not None and c.Exists(0.3) else None

    def _click_search_field(self) -> None:
        c = self._search_field_container()
        if c is not None:
            try:
                with self._lock():
                    self._reassert_foreground()
                    self._click(c)
            except Exception:
                pass

    def _search_list(self, allow_walk: bool = False):
        if self.root is None:
            return None
        try:
            lst = self.root.ListControl(searchDepth=30, AutomationId="search_list")
            if lst is not None and lst.Exists(0.18):
                return lst
        except Exception:
            pass
        if self.client_type == "3x":
            for nm in ("搜索结果", "Search Results"):
                try:
                    lst = self.root.ListControl(searchDepth=30, Name=nm)
                    if lst is not None and lst.Exists(0.18):
                        return lst
                except Exception:
                    continue
        if allow_walk:
            for ch in self._walk_controls(self.root, max_depth=8):
                try:
                    if getattr(ch, "ControlTypeName", "") == "ListControl":
                        aid = str(getattr(ch, "AutomationId", "") or "")
                        nm = str(getattr(ch, "Name", "") or "")
                        if aid == "search_list" or aid.endswith(".search_list"):
                            if ch.Exists(0.15):
                                return ch
                        if self.client_type == "3x" and nm in ("搜索结果", "Search Results") and ch.Exists(0.15):
                            return ch
                except Exception:
                    continue
        return None

    def _session_list(self):
        if self.root is None:
            return None
        lst = self.root.ListControl(searchDepth=30, AutomationId="session_list")
        if lst is not None and lst.Exists(0.3):
            return lst
        if self.client_type == "3x":
            for nm in ("会话", "会话列表", "Chats"):
                try:
                    lst3 = self.root.ListControl(searchDepth=30, Name=nm)
                    if lst3 is not None and lst3.Exists(0.3):
                        return lst3
                except Exception:
                    continue
        return None

    def _input_field(self):
        if self.root is None:
            return None
        if self.client_type == "3x":
            for nm in ("输入", "Input"):
                try:
                    ed = self.root.EditControl(searchDepth=30, Name=nm)
                    if ed is not None and ed.Exists(0.3) and not self._has_excluded_ancestor(ed, max_hops=8):
                        return ed
                except Exception:
                    pass
            wl, wt, wr, wb = self._window_rect()
            ww, wh = wr - wl, wb - wt
            for ch in self._walk_controls(self.root, max_depth=12):
                try:
                    if getattr(ch, "ControlTypeName", "") != "EditControl":
                        continue
                    aid = str(getattr(ch, "AutomationId", "") or "")
                    nm = str(getattr(ch, "Name", "") or "").strip()
                    if aid in ("search_input", "search_field", "search_edit") or nm in ("搜索", "Search"):
                        continue
                    r = getattr(ch, "BoundingRectangle", None)
                    if r is not None and ww > 0 and wh > 0:
                        if r.top <= wt + int(wh * 0.28) and r.left <= wl + int(ww * 0.58):
                            continue
                    if ch.Exists(0.2):
                        return ch
                except Exception:
                    continue
            return None
        ed = self.root.EditControl(searchDepth=30, ClassName="mmui::ChatInputField")
        return ed if ed is not None and ed.Exists(0.3) else None

    def current_chat_name(self) -> Optional[str]:
        """读取当前会话名（4.x 来自输入框 Name，3.x 优先输入框非常规 Name 否则读右栏会话标题）。"""
        try:
            f = self._input_field()
            if f is not None:
                nm = (getattr(f, "Name", None) or "").strip()
                if nm and not (self.client_type == "3x" and nm in ("输入", "Input")):
                    return nm
            if self.client_type == "3x" and self.root is not None:
                if hasattr(self.root, "TextControl"):
                    try:
                        hdr = self.root.TextControl(searchDepth=30, AutomationId="chat_header")
                        if hdr is not None and hdr.Exists(0.2):
                            hnm = (getattr(hdr, "Name", None) or "").strip()
                            if hnm:
                                return hnm
                    except Exception:
                        pass
                wl, wt, wr, wb = self._window_rect()
                ww, wh = wr - wl, wb - wt
                skip_names = {"微信", "通讯录", "收藏", "聊天文件", "朋友圈", "搜索", "Search", "输入", "聊天信息", "更多", "..."}
                for ch in self._walk_controls(self.root, max_depth=10):
                    try:
                        ctype_nm = getattr(ch, "ControlTypeName", "")
                        if ctype_nm not in ("TextControl", "ButtonControl"):
                            continue
                        nm = (getattr(ch, "Name", None) or "").strip()
                        if not nm or nm in skip_names or nm.isdigit():
                            continue
                        r = getattr(ch, "BoundingRectangle", None)
                        if r is not None and ww > 0 and wh > 0:
                            if r.left >= wl + int(ww * 0.28) and wt <= r.top <= wt + int(wh * 0.20):
                                return nm
                    except Exception:
                        continue
        except Exception:
            pass
        return None

    def _is_network_view_active(self) -> bool:
        cur = self.current_chat_name() or ""
        if any(h in cur for h in ("搜一搜", "搜索网络结果")):
            return True
        if self.root is None:
            return False
        for cls in ("mmui::SearchContentPopover", "mmui::SearchContentView"):
            try:
                c = self.root.GroupControl(searchDepth=30, ClassName=cls)
                if c is not None and c.Exists(0.15):
                    return True
            except Exception:
                pass
        return False

    def _panel_present(self) -> bool:
        """当前是否盖着搜索下拉列表 / 搜一搜面板。"""
        try:
            if self._search_list() is not None:
                return True
            for cls in ("mmui::SearchContentPopover", "mmui::SearchContentView"):
                c = self.root.GroupControl(searchDepth=30, ClassName=cls)
                if c is not None and c.Exists(0.2):
                    return True
        except Exception:
            pass
        return False

    def _escape_panels(self, times: int = 3) -> None:
        """按 Esc 关掉已打开的浮层/搜一搜面板。没有浮层时什么也不做。"""
        if not self._panel_present():
            return
        for _ in range(times):
            try:
                with self._lock():
                    self._reassert_foreground()
                    self._send_vk(0x1B, ctrl=False, fallback_keys="{Esc}", wait_s=0.15)
            except Exception:
                pass
            time.sleep(0.25)
            if not self._panel_present():
                return

    def _dismiss_popover(self) -> None:
        """确保搜索浮层干净，若搜索框缺失则切回聊天标签页（微信/聊天/Chats）。"""
        if self._search_box() is not None:
            return
        self._escape_panels(2)
        if self._search_box() is None:
            if self._activate_chat_tab():
                time.sleep(0.6)
        return

    # -- 原生搜索与打开会话 ------------------------------------------------
    @staticmethod
    def _is_id_suffix(val: str) -> bool:
        """判断字符串是否像微信内部账号 ID（wxid_ / gh_ / @chatroom / @openim / filehelper）。"""
        s = (val or "").strip()
        if not s:
            return False
        return (
            s.startswith(("wxid_", "gh_"))
            or s.endswith(("@chatroom", "@openim"))
            or s == "filehelper"
        )

    @staticmethod
    def _extract_item_names(it) -> List[str]:
        """提取列表项的候选显示名（兼容置顶前缀行或名称在子控件中的情况）。"""
        raw_name = (getattr(it, "Name", None) or "").strip()
        if raw_name:
            lines = [ln.strip() for ln in raw_name.splitlines() if ln.strip()]
            if not lines:
                return []
            if len(lines) >= 2 and lines[0] in ("置顶", "已置顶", "[置顶]", "免打扰", "[免打扰]"):
                return [lines[1], lines[0]]
            return [lines[0]]
        names: List[str] = []
        if hasattr(it, "GetChildren"):
            try:
                for ch in (it.GetChildren() or []):
                    nm = (getattr(ch, "Name", None) or "").strip()
                    if nm:
                        names.append(nm.splitlines()[0].strip())
            except Exception:
                pass
        return names

    def _collect_search_candidates(self, lst) -> Tuple[List[Tuple[Any, str, str, str]], bool]:
        """从搜索下拉列表提取本地候选行，遇到网络搜索/聊天记录分段立即截断。

        返回 ``(candidates, saw_out_of_scope)``，每项为
        ``(ctrl, raw_name, clean_title, item_username)``。
        """
        candidates: List[Tuple[Any, str, str, str]] = []
        saw_out_of_scope = False
        try:
            items = lst.GetChildren() or []
        except Exception:
            return candidates, saw_out_of_scope

        for it in items:
            try:
                raw_name = (getattr(it, "Name", None) or "").strip()
                if not raw_name and hasattr(it, "GetChildren"):
                    child_names = []
                    for ch in (it.GetChildren() or []):
                        cn = (getattr(ch, "Name", None) or "").strip()
                        if cn:
                            child_names.append(cn)
                    raw_name = "\n".join(child_names).strip()
            except Exception:
                continue
            if not raw_name:
                continue

            names_cand = self._extract_item_names(it)
            first_line = names_cand[0] if names_cand else raw_name.splitlines()[0].strip()

            # 硬截断：碰到「聊天记录」「搜索网络结果」「搜一搜」等外部区块立即停止
            if any(h in raw_name or h in first_line for h in self.STOP_SECTION_HINTS):
                saw_out_of_scope = True
                break

            aid = (getattr(it, "AutomationId", None) or "").strip()
            if aid.startswith("search_item_"):
                item_username = aid[len("search_item_"):].strip()
            elif aid.startswith("session_item_"):
                item_username = aid[len("session_item_"):].strip()
            else:
                item_username = ""

            # 跳过纯分组头（无 item_username 且匹配已知分组标签）
            if not item_username and first_line in self.SKIP_SECTION_HEADERS:
                continue

            clean_title = _strip_chat_suffixes(first_line, strip_member_count=True)
            candidates.append((it, raw_name, clean_title, item_username))

        return candidates, saw_out_of_scope

    def _rank_search_candidates(
        self,
        candidates: List[Tuple[Any, str, str, str]],
        kw: str,
        display: Optional[str],
        uname: Optional[str],
        queries: List[str],
        query_used: str,
    ) -> List[Tuple[int, Tuple[Any, str, str, str]]]:
        """按 Tier 1 (wxid精确) -> Tier 2 (标题精确/成员数剥离) -> Tier 3 (渐进关键词核心匹配) 筛选候选。

        返回 ``[(local_idx, candidate_tuple), ...]``。
        """
        if not candidates:
            return []
        target_names = [t for t in (display, kw) if t]
        primary = _strip_chat_suffixes(display or kw, strip_member_count=True)
        primary_norm = normalize_name(primary)
        has_any_id_aid = any(self._is_id_suffix(c[3]) for c in candidates)

        # Tier 1: 精确内部 ID 匹配
        if uname:
            for idx, cand in enumerate(candidates):
                item_u = cand[3]
                if self._is_id_suffix(item_u) and item_u == uname:
                    return [(idx, cand)]
            # 若列表已暴露真实 wxid/@chatroom 后缀但无一等于 uname，绝不误点重名行
            if has_any_id_aid:
                return []

        # Tier 2: 精确标题匹配（含成员数后缀 (3)/(4) 剥离与归一化）
        tier2: List[Tuple[int, int, Tuple[Any, str, str, str]]] = []
        for idx, cand in enumerate(candidates):
            first_line = (self._extract_item_names(cand[0]) or [cand[2]])[0]
            q_score = _titles_match(first_line, target_names)
            if q_score <= 0 and cand[2]:
                q_score = _titles_match(cand[2], target_names)
            if q_score > 0:
                tier2.append((q_score, idx, cand))
        if tier2:
            tier2.sort(key=lambda x: (-x[0], x[1]))
            if not uname:
                return [(tier2[0][1], tier2[0][2])]
            return [(idx, cand) for _s, idx, cand in tier2]

        # Tier 3: 渐进短关键词回退匹配（仅当 Tier 1/2 均空且使用了短关键词时；严禁误选不相关重名群）
        if query_used != (queries[0] if queries else "") and primary_norm:
            key_tokens = [
                normalize_name(k)
                for k in queries[1:]
                if normalize_name(k) and len(normalize_name(k)) >= 2
            ]
            tier3: List[Tuple[int, Tuple[Any, str, str, str]]] = []
            for idx, cand in enumerate(candidates):
                cn = normalize_name(cand[2])
                if not cn:
                    continue
                if cn == primary_norm:
                    tier3.append((idx, cand))
                    continue
                # 仅允许截断长群名（cand 为 primary 前缀且 >= 4 字）或同时包含全部关键实义词
                trimmed = cand[2].rstrip(".").rstrip("…").strip()
                tn = normalize_name(trimmed)
                if tn and len(tn) >= 4 and primary_norm.startswith(tn):
                    tier3.append((idx, cand))
                    continue
                if key_tokens and all(kt in cn for kt in key_tokens):
                    tier3.append((idx, cand))
            if tier3 and (not uname or not has_any_id_aid):
                return tier3 if uname else [tier3[0]]

        return []

    def _already_in_chat(self, kw: str, display: Optional[str],
                         username: Optional[str] = None) -> bool:
        """当前是否已经就在目标会话里（含成员数后缀剥离与重名 username 隔离）。"""
        uname = (username or "").strip()
        last_u = getattr(self, "_last_opened_username", None)
        # 指定了 username 时，必须确知上次打开的就是它；全新引擎（last_u 为空）
        # 无法分辨当前打开的是哪个同名群，宁可重新搜索也不能误判已在目标会话。
        if uname and last_u != uname:
            return False
        cur = self.current_chat_name()
        if not cur or self._is_network_view_active():
            return False
        names = [n for n in (display, kw) if n]
        # 仅接受精确/剥离成员数后的精确/归一化相等，禁止子串模糊匹配
        # （「山西旅游」≠「山西旅游群」、「测试群(2)」≠「测试群(1)」）。
        return _titles_match(cur, names) > 0

    def _read_search_edit_text(self, box: Any) -> Optional[str]:
        if box is None or not hasattr(box, "GetValuePattern"):
            return None
        try:
            vp = box.GetValuePattern()
            if vp is not None:
                val = getattr(vp, "Value", None)
                return str(val) if val is not None else ""
        except Exception:
            pass
        return None

    def _enter_search_query(self, box: Any, query: str) -> Tuple[bool, Optional[int], bool]:
        """原子清空并写入搜索词。返回 ``(entered, clip_seq, used_clipboard)``。"""
        lock = self._lock()
        clip_seq: Optional[int] = None
        used_clipboard = False
        vp_ok = False
        entered = False

        with lock:
            self._reassert_foreground()
            if box is not None:
                self._click(box)
            else:
                try:
                    self._send_vk(0x46, ctrl=True, fallback_keys="{Ctrl}f", wait_s=0.1)
                except Exception:
                    pass
            try:
                if getattr(self, "_no_foreground_mode", False):
                    self._send_vk(0x41, ctrl=True)
                    self._send_vk(0x08, ctrl=False)
                else:
                    auto.SendKeys("{Ctrl}a{BackSpace}", waitTime=0.03)
            except Exception:
                pass

            # 优先走剪贴板 Ctrl+V / 键盘输入，确保 Qt 搜索框真正触发搜索列表弹窗；
            # 仅在剪贴板与键盘路径不可用时才退回 ValuePattern.SetValue（4.2.1.11 上 SetValue 常不触发搜索下拉）
            if getattr(self, "_no_foreground_mode", False):
                try:
                    import silent_hook as _sh
                    if _sh.inproc_send_text(self.hwnd, query):
                        entered = True
                except Exception:
                    entered = False

            if not entered:
                try:
                    import clipboard as CB
                except Exception:
                    CB = None
                clip_ok = False
                if CB is not None and hasattr(CB, "set_text"):
                    clip_res = CB.set_text(query, lock=lock)
                    if isinstance(clip_res, tuple):
                        clip_ok = bool(clip_res[0])
                        clip_seq = clip_res[1] if len(clip_res) > 1 else None
                    elif isinstance(clip_res, bool):
                        clip_ok = clip_res
                        clip_seq = CB.current_seq() if clip_ok and hasattr(CB, "current_seq") else None
                    else:
                        clip_ok = bool(clip_res)
                        clip_seq = clip_res if isinstance(clip_res, int) else (
                            CB.current_seq() if clip_ok and hasattr(CB, "current_seq") else None
                        )
                if clip_ok:
                    used_clipboard = True
                    try:
                        self._send_vk(0x56, ctrl=True, fallback_keys="{Ctrl}v", wait_s=0.05)
                        entered = True
                    except Exception:
                        entered = False

            if not entered:
                try:
                    self._send_chars(query, wait_s=0.05)
                    entered = True
                except Exception:
                    entered = False

            # 若剪贴板/按键后回读仍不等于 query（如测试桩或部分控件），再补一次 ValuePattern.SetValue
            rb_after = self._read_search_edit_text(box) if box is not None else None
            if (not entered or (rb_after is not None and rb_after != query)) and box is not None and hasattr(box, "GetValuePattern"):
                try:
                    vp = box.GetValuePattern()
                    if vp is not None:
                        vp.SetValue(query)
                        readback = getattr(vp, "Value", None)
                        if readback == query:
                            vp_ok = True
                            entered = True
                except Exception:
                    vp_ok = False

        # 锁外等待剪贴板粘贴生效后再安全清理（绝不在锁内粘贴后立刻 EmptyClipboard）
        if used_clipboard and clip_seq is not None:
            wait_end = time.monotonic() + 0.25
            while time.monotonic() < wait_end:
                rb = self._read_search_edit_text(box)
                if rb == query or self._search_list() is not None:
                    break
                time.sleep(0.05)
            try:
                import clipboard as CB
                if hasattr(CB, "clear_if_owner"):
                    CB.clear_if_owner(clip_seq, lock=lock)
            except Exception:
                pass

        return entered, clip_seq, used_clipboard

    def _cleanup_search_ui(self) -> None:
        """离开失败搜索前清空搜索框并 Esc 收起下拉面板。"""
        try:
            box = self._search_box(min_width=1)
            panel = self._panel_present()
            if box is None and not panel:
                return
            with self._lock():
                self._reassert_foreground()
                if box is not None:
                    self._click(box)
                try:
                    if getattr(self, "_no_foreground_mode", False):
                        self._send_vk(0x41, ctrl=True)
                        self._send_vk(0x08, ctrl=False)
                    else:
                        auto.SendKeys("{Ctrl}a{BackSpace}", waitTime=0.03)
                except Exception:
                    pass
                try:
                    self._send_vk(0x1B, ctrl=False, fallback_keys="{Esc}", wait_s=0.12)
                except Exception:
                    pass
            time.sleep(0.15)
            if self._panel_present():
                with self._lock():
                    self._reassert_foreground()
                    try:
                        self._send_vk(0x1B, ctrl=False, fallback_keys="{Esc}", wait_s=0.12)
                    except Exception:
                        pass
        except Exception:
            pass

    def _activate_search_candidate(
        self,
        ctrl: Any,
        local_idx: int,
        kw: str,
        display: Optional[str],
        item_username: str,
        uname: Optional[str],
    ) -> Tuple[bool, bool]:
        """点击并校验候选结果。返回 ``(verified, did_attempt)``。"""
        lock = self._lock()
        clicked = False
        with lock:
            self._reassert_foreground()
            clicked = self._click(ctrl)
        if clicked and self._verify_chat(kw, display, timeout=1.5):
            return True, True

        # 兜底 1：InvokePattern
        invoked = False
        if hasattr(ctrl, "GetInvokePattern"):
            with lock:
                self._reassert_foreground()
                try:
                    inv = ctrl.GetInvokePattern()
                    if inv is not None:
                        inv.Invoke()
                        invoked = True
                except Exception:
                    invoked = False
        if invoked and self._verify_chat(kw, display, timeout=1.0):
            return True, True

        # 兜底 2：已确认 UIA 列表项时的受控键盘选择（{Down}*(idx+1) + {Enter}）
        if local_idx >= 0 and not self.cancelled():
            with lock:
                self._reassert_foreground()
                try:
                    if getattr(self, "_no_foreground_mode", False):
                        for _ in range(local_idx + 1):
                            self._send_vk(0x28, ctrl=False)
                        self._send_vk(0x0D, ctrl=False)
                    else:
                        auto.SendKeys(("{Down}" * (local_idx + 1)) + "{Enter}", waitTime=0.08)
                except Exception:
                    pass
            if self._verify_chat(kw, display, timeout=1.2):
                return True, True
            if self._is_network_view_active():
                with lock:
                    self._reassert_foreground()
                    try:
                        self._send_vk(0x1B, ctrl=False, fallback_keys="{Esc}", wait_s=0.1)
                    except Exception:
                        pass

        return False, bool(clicked or invoked or local_idx >= 0)

    def _try_open_from_visible_session_list(
        self,
        kw: str,
        display: Optional[str],
        uname: Optional[str],
        max_items: int = 15,
        strict_fast: bool = True,
    ) -> bool:
        """在不滚动的前提下检查当前可见 #session_list 顶部条目是否命中目标。"""
        if self.root is None or self.cancelled():
            return False
        try:
            slst = self._session_list()
            if slst is None or not hasattr(slst, "GetChildren"):
                return False
            items = (slst.GetChildren() or [])[:max_items]
            matches = []
            for sit in items:
                s_aid = (getattr(sit, "AutomationId", None) or "").strip()
                s_uname = s_aid[len("session_item_"):].strip() if s_aid.startswith("session_item_") else ""
                if uname and s_uname and s_uname != uname:
                    continue
                if uname and s_uname == uname:
                    matches.append((3, sit, s_uname))
                    break
                s_names = self._extract_item_names(sit)
                score = max((_titles_match(sn, [kw, display or ""]) for sn in s_names), default=0)
                min_score = 3 if strict_fast else 2
                if score >= min_score:
                    matches.append((score, sit, s_uname))
            if not matches:
                return False
            if strict_fast and not uname and len(matches) > 1:
                return False
            _score, sit, s_uname = matches[0]
            with self._lock():
                self._reassert_foreground()
                self._click(sit)
            if self._verify_chat(kw, display, timeout=1.4):
                self._last_opened_username = uname or (s_uname if self._is_id_suffix(s_uname) else None)
                if self._panel_present():
                    self._escape_panels(2)
                self.last_open_error = None
                self.last_open_reason = None
                return True
        except Exception:
            return False
        return False

    def open_chat(self, target: str, display: Optional[str] = None,
                  username: Optional[str] = None,
                  timeout: float = 12.0) -> Tuple[bool, str]:
        """通过微信原生搜索打开目标会话。返回 ``(ok, error_reason)``，不抛未处理异常。"""
        search_touched = False
        try:
            kw = (display or target or "").strip()
            kw_clean = _ZERO_WIDTH_RE.sub("", kw).strip()
            if not kw_clean:
                self.last_open_reason = "search_invalid_target"
                self.last_open_error = "目标为空，无法打开会话"
                return False, self.last_open_error

            if kw_clean.endswith(("@chatroom", "@openim")) or kw_clean.startswith(("wxid_", "gh_")):
                self.last_open_reason = "search_id_without_display"
                self.last_open_error = "只给了 id（%s），没有可用显示名" % kw_clean
                return False, self.last_open_error

            if not getattr(self, "_skip_ensure_alive", False):
                self.ensure_alive()

            if self.cancelled():
                self.last_open_reason = "cancelled"
                self.last_open_error = "已取消"
                return False, self.last_open_error

            uname = (username or "").strip() or None
            deadline = time.monotonic() + max(3.0, float(timeout))
            had_os_window = False
            if win32gui is not None and hasattr(win32gui, "IsWindow"):
                try:
                    had_os_window = bool(win32gui.IsWindow(self.hwnd))
                except Exception:
                    had_os_window = False

            self._ensure_visible()

            # Step 0: 已在目标会话快路径
            if self._already_in_chat(kw, display, username=uname):
                if self._panel_present():
                    self._escape_panels(2)
                if uname:
                    self._last_opened_username = uname
                self.last_open_error = None
                self.last_open_reason = None
                return True, ""

            if self.root is None:
                self._last_opened_username = None
                self.last_open_reason = "search_focus_lost"
                self.last_open_error = "search_focus_lost: 控件树未就绪，无法打开「%s」" % kw
                return False, self.last_open_reason

            # Step 0.5: 若目标就在当前可见会话列表顶部且精确唯一命中，直接点击打开（免去 Ctrl+F 搜索）
            if self._try_open_from_visible_session_list(kw, display, uname, max_items=15, strict_fast=True):
                return True, ""

            # Step 1: 生成渐进搜索词序列
            queries = search_keys(target, display=display, max_keys=5)
            if not queries:
                self.last_open_reason = "search_invalid_target"
                self.last_open_error = "目标为空，无法生成搜索词"
                return False, self.last_open_error

            # Step 2: 清理残余浮层并定位搜索框
            self._dismiss_popover()
            box = self._ensure_search_box(timeout=min(4.5, max(1.5, deadline - time.monotonic())))

            saw_network_only = False
            saw_focus_lost = False
            saw_header_mismatch = False
            saw_ambiguous_no_list = False

            # Step 3 & 4: 逐词原子写入 + 锁外轮询 + 候选消歧与点击校验
            for q_idx, q in enumerate(queries):
                if self.cancelled():
                    self.last_open_reason = "cancelled"
                    self.last_open_error = "已取消"
                    return False, self.last_open_error
                if time.monotonic() >= deadline:
                    break

                if box is None or not box.Exists(0.15):
                    box = self._ensure_search_box(timeout=min(2.0, max(0.5, deadline - time.monotonic())))
                if box is None and q_idx > 0:
                    saw_focus_lost = True
                    continue

                search_touched = True
                entered, _clip_seq, _used_cb = self._enter_search_query(box, q)
                if not entered:
                    saw_focus_lost = True
                    continue

                # 锁外轮询搜索结果列表（稳定计数 2 次或命中后立即进入选择）
                poll_end = min(deadline, time.monotonic() + 1.4)
                candidates: List[Tuple[Any, str, str, str]] = []
                out_of_scope = False
                last_cnt = -1
                stable_hits = 0
                refocused_once = False

                poll_iter = 0
                while time.monotonic() < poll_end and not self.cancelled():
                    if had_os_window and win32gui is not None and hasattr(win32gui, "IsWindow"):
                        try:
                            if not win32gui.IsWindow(self.hwnd):
                                break
                        except Exception:
                            pass
                    lst = self._search_list(allow_walk=(poll_iter == 0 or poll_iter % 8 == 0))
                    poll_iter += 1
                    if lst is not None:
                        candidates, out_of_scope = self._collect_search_candidates(lst)
                        cur_cnt = len(candidates)
                        if cur_cnt > 0:
                            if cur_cnt == last_cnt:
                                stable_hits += 1
                            else:
                                stable_hits = 1
                            last_cnt = cur_cnt
                            if stable_hits >= 2:
                                break
                        elif out_of_scope:
                            # 只有网络结果/聊天记录，早停进入下一个渐进关键词
                            break
                    else:
                        # 检查是否刚写入时焦点被抢导致搜索框仍空
                        rb = self._read_search_edit_text(box)
                        if not refocused_once and rb is not None and rb == "":
                            refocused_once = True
                            with self._lock():
                                self._reassert_foreground()
                                try:
                                    self._send_vk(0x46, ctrl=True, fallback_keys="{Ctrl}f", wait_s=0.1)
                                except Exception:
                                    pass
                            self._enter_search_query(box, q)
                    time.sleep(0.12)

                if not candidates:
                    if out_of_scope:
                        saw_network_only = True
                        continue

                    # 列表无任何子节点时的键盘兜底：仅限无重名歧义且完整首词
                    if uname:
                        saw_ambiguous_no_list = True
                        continue
                    if q_idx == 0 and len(q) >= 2 and time.monotonic() < deadline:
                        rb = self._read_search_edit_text(box)
                        if rb is None or rb == q:
                            with self._lock():
                                self._reassert_foreground()
                                try:
                                    if getattr(self, "_no_foreground_mode", False):
                                        self._send_vk(0x28, ctrl=False)
                                        self._send_vk(0x0D, ctrl=False)
                                    else:
                                        auto.SendKeys("{Down}{Enter}", waitTime=0.08)
                                except Exception:
                                    pass
                            if self._verify_chat(kw, display, timeout=min(1.2, max(0.3, deadline - time.monotonic()))):
                                self._last_opened_username = None
                                if self._panel_present():
                                    self._escape_panels(2)
                                self.last_open_error = None
                                self.last_open_reason = None
                                search_touched = False
                                return True, ""
                            # 键盘兜底打开错误页面或搜一搜，按 Esc 退回
                            with self._lock():
                                self._reassert_foreground()
                                try:
                                    self._send_vk(0x1B, ctrl=False, fallback_keys="{Esc}", wait_s=0.1)
                                except Exception:
                                    pass
                            saw_header_mismatch = True
                    continue

                ranked = self._rank_search_candidates(
                    candidates, kw=kw, display=display, uname=uname,
                    queries=queries, query_used=q,
                )
                if not ranked:
                    continue

                for local_idx, (ctrl, _raw_nm, _clean_title, item_u) in ranked:
                    if self.cancelled() or time.monotonic() >= deadline:
                        break
                    verified, did_attempt = self._activate_search_candidate(
                        ctrl=ctrl,
                        local_idx=local_idx,
                        kw=kw,
                        display=display,
                        item_username=item_u,
                        uname=uname,
                    )
                    if verified:
                        self._last_opened_username = uname or (
                            item_u if self._is_id_suffix(item_u) else None
                        )
                        if self._panel_present():
                            self._escape_panels(2)
                        self.last_open_error = None
                        self.last_open_reason = None
                        search_touched = False
                        return True, ""
                    if did_attempt:
                        saw_header_mismatch = True

            # Step 4.5: 若原生搜索未命中但目标就在当前可见会话列表（如置顶「测试」群），做一次快速会话列表兜底
            if not self.cancelled() and self._try_open_from_visible_session_list(kw, display, uname, max_items=30, strict_fast=False):
                search_touched = False
                return True, ""

            # Step 5: 失败统一清理搜索框并给出明确诊断 token
            if search_touched:
                self._cleanup_search_ui()
                search_touched = False

            if self.cancelled():
                reason = "cancelled"
            elif saw_ambiguous_no_list:
                reason = "search_ambiguous_no_list"
            elif saw_header_mismatch:
                reason = "search_header_mismatch"
            elif saw_network_only:
                reason = "search_network_only"
            elif box is None or saw_focus_lost:
                reason = "search_focus_lost"
            elif time.monotonic() >= deadline:
                reason = "search_timeout"
            else:
                reason = "search_not_found"

            self._last_opened_username = None
            self.last_open_reason = reason
            self.last_open_error = "%s: 未找到「%s」" % (reason, kw)
            return False, reason
        except Exception as exc:
            if search_touched:
                self._cleanup_search_ui()
            self.last_open_reason = "search_error"
            self.last_open_error = str(exc) or "打开会话异常"
            return False, self.last_open_error

    def _verify_chat(self, kw: str, display: Optional[str] = None, timeout: float = 12.0) -> bool:
        """校验当前会话是否为目标（自动剥离语音输入尾注与群成员数 (3)/(4)）。"""
        names = [n for n in (display, kw) if n]
        deadline = time.time() + timeout
        while time.time() < deadline:
            cur = self.current_chat_name()
            if cur and not self._is_network_view_active():
                # 仅精确/归一化相等；禁止子串模糊匹配与目标成员数后缀被误剥离
                if _titles_match(cur, names) > 0:
                    return True
            if self.cancelled():
                return False
            time.sleep(0.25)
        return False

    # -- 发送 --------------------------------------------------------------
    def _send_button(self):
        """定位发送按钮（兼容 4.x mmui::XOutlineButton 与 3.x 发送(S)/发送）。"""
        if self.root is None:
            return None
        if self.client_type == "3x":
            for nm in ("发送(S)", "发送"):
                try:
                    btn = self.root.ButtonControl(searchDepth=30, Name=nm)
                    if btn is not None and btn.Exists(0.3):
                        return btn
                except Exception:
                    continue
            return None
        iv = self.root.GroupControl(searchDepth=30, ClassName="mmui::ChatInputView")
        if iv is None or not iv.Exists(0.3):
            return None
        btn = iv.ButtonControl(searchDepth=6, Name="发送")
        if btn is not None and btn.Exists(0.4):
            return btn
        # 退化：按类名找
        btn = iv.ButtonControl(searchDepth=6, ClassName="mmui::XOutlineButton")
        return btn if btn is not None and btn.Exists(0.3) else None

    def send_text(self, text: str) -> bool:
        """写入输入框并触发发送。返回 True 表示已触发（不代表已落库）。

        锁纪律：每个 OS 原子操作（清空/写入/点击/回车）单独进临界区，
        每次进锁先重申前台焦点；操作之间的等待 sleep 一律在锁外。
        """
        lock = self._lock()
        self._ensure_visible()
        field = self._input_field()
        if field is None:
            raise RuntimeError("未找到输入框 chat_input_field")
        with lock:
            self._reassert_foreground()
            self._click(field)
        time.sleep(0.2)

        # 清空 + 写入（无睡眠间隔，同临界区原子完成，避免并发穿插）
        wrote = False
        clip_seq: Optional[int] = None
        used_clipboard = False
        with lock:
            self._reassert_foreground()
            try:
                field.GetValuePattern().SetValue("")
            except Exception:
                try:
                    if getattr(self, "_no_foreground_mode", False):
                        self._send_vk(0x41, ctrl=True)
                        self._send_vk(0x2E, ctrl=False)
                    else:
                        field.SendKeys("{Ctrl}a", waitTime=0.05)
                        field.SendKeys("{Delete}", waitTime=0.05)
                except Exception:
                    pass
            try:
                field.GetValuePattern().SetValue(text)
                wrote = True
            except Exception:
                if getattr(self, "_no_foreground_mode", False):
                    try:
                        import silent_hook as _sh
                        if _sh.inproc_send_text(self.hwnd, text):
                            wrote = True
                    except Exception:
                        wrote = False
                if not wrote:
                    try:
                        import clipboard as CB
                        clip_res = CB.set_text(text, lock=lock)
                        if isinstance(clip_res, tuple):
                            ok_clip = bool(clip_res[0])
                            clip_seq = clip_res[1] if len(clip_res) > 1 else None
                        elif isinstance(clip_res, bool):
                            ok_clip = clip_res
                            clip_seq = CB.current_seq() if ok_clip and hasattr(CB, "current_seq") else None
                        else:
                            ok_clip = bool(clip_res)
                            clip_seq = clip_res if isinstance(clip_res, int) else (
                                CB.current_seq() if ok_clip and hasattr(CB, "current_seq") else None
                            )
                        if ok_clip:
                            used_clipboard = True
                            self._send_vk(0x56, ctrl=True, fallback_keys="{Ctrl}v", target_ctrl=field, wait_s=0.05)
                            wrote = True
                    except Exception:
                        wrote = False
                if not wrote:
                    try:
                        self._send_chars(text, target_ctrl=field, wait_s=0.02)
                        wrote = True
                    except Exception:
                        wrote = False
        if not wrote:
            if used_clipboard and clip_seq is not None:
                try:
                    import clipboard as CB
                    CB.clear_if_owner(clip_seq, lock=lock)
                except Exception:
                    pass
            return False

        if used_clipboard and clip_seq is not None:
            time.sleep(0.2)
            try:
                import clipboard as CB
                if hasattr(CB, "clear_if_owner"):
                    CB.clear_if_owner(clip_seq, lock=lock)
            except Exception:
                pass

        # 等待按钮渲染出来（锁外）
        time.sleep(0.6)
        btn = self._send_button()

        # 实测结论：该按钮的 InvokePattern 无效（输入框不会清空），
        # 必须用 Click（控件级点击，仍由 UIA 定位，不依赖屏幕坐标）或回车。
        if btn is not None:
            clicked = False
            with lock:
                self._reassert_foreground()
                clicked = self._click(btn)
            if clicked:
                time.sleep(0.5)
                if self.input_is_empty():
                    return True

        # 退化：回车发送
        with lock:
            self._reassert_foreground()
            try:
                if not getattr(self, "_no_foreground_mode", False):
                    field.SetFocus()
                self._send_vk(0x0D, ctrl=False, fallback_keys="{Enter}", target_ctrl=field, wait_s=0.1)
                sent = True
            except Exception:
                sent = False
        time.sleep(0.5)
        return sent

    def clear_input(self) -> None:
        """清空输入框。

        发送前必须清：上一轮如果中途失败，输入框可能残留文字或素材预览，
        不清就会和这一条混在一起发出去（实测「纯图片」被上一轮的文件残留
        干扰，判成功失败）。

        锁纪律：SetFocus 与 Ctrl+A/Delete 各自短临界区且重申前台，静置 sleep 锁外。
        """
        try:
            f = self._input_field()
            if f is None:
                return
            lock = self._lock()
            with lock:
                self._reassert_foreground()
                f.SetFocus()
            time.sleep(0.2)
            with lock:
                self._reassert_foreground()
                f.SendKeys("{Ctrl}a", waitTime=0.05)
                f.SendKeys("{Delete}", waitTime=0.05)
            time.sleep(0.3)
        except Exception:
            pass

    def verify_media_in_db(self, username: Optional[str], kind: str = "image",
                           timeout: float = 10.0) -> bool:
        """回读数据库，确认最近一条是图片/文件（不持有交互锁）。

        纯素材发送没有文字可回读，只能按类型判断：发送后最近一条消息
        如果是「图片」或「文件/链接/卡片」，就认为发出去了。
        3.x 或无本地 4.x SQLCipher4 库时直接返回 False，走 UI 清空校验。
        """
        if not username:
            return False
        if self.client_type == "3x" and getattr(self, "db", None) is None:
            return False
        try:
            db = self._get_db()
        except Exception:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msgs = db.get_messages(username, limit=3)
            except Exception:
                msgs = []
            for m in msgs or []:
                t = (m.get("type") or "")
                if kind == "image" and "图片" in t:
                    return True
                if kind != "image" and ("文件" in t or "卡片" in t or "链接" in t):
                    return True
            if self.cancelled():
                return False
            time.sleep(1.0)
        return False

    def input_is_empty(self) -> bool:
        """检查输入框是否已清空（发送成功的强信号）。"""
        try:
            f = self._input_field()
            if f is None:
                return False
            try:
                vp = f.GetValuePattern()
                val = vp.Value
            except Exception:
                try:
                    lp = f.GetLegacyIAccessiblePattern()
                    val = lp.Value
                except Exception:
                    return False
            return not (val or "").strip()
        except Exception:
            return False

    def verify_in_db(self, username: Optional[str], text: str,
                     timeout: float = 8.0) -> bool:
        """数据库回读校验：确认消息真的落库（绑定实例账号，不持有交互锁）。

        3.x 或缺失 4.x SQLCipher4 库时立即回退返回 False，由调用方按输入框清空与会话头确认。
        """
        if not username:
            return False
        if self.client_type == "3x" and getattr(self, "db", None) is None:
            return False
        probe = (text or "")[:16]
        if not probe:
            return False
        db = None
        if getattr(self, "db", None) is None and not getattr(self, "account", None):
            try:
                db = self._get_db()
            except Exception:
                return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.cancelled():
                return False
            try:
                if db is None:
                    db = self._get_db()
                for m in db.get_messages(username, limit=6):
                    if probe in (m.get("content") or ""):
                        return True
            except Exception:
                db = None
            if self.cancelled():
                return False
            time.sleep(1.0)
        return False

    def send_media(self, path: str, kind: Optional[str] = None) -> bool:
        """把图片或文件发到**当前已打开**的会话。

        机制：放进剪贴板 -> 输入框 Ctrl+V -> 点「发送」。
        为什么不用「发送文件」按钮：那会弹系统文件对话框，要多层 UIA 操作；
        而剪贴板粘贴是纯语义路径，实测图片/文件都能发出去并落库
        （图片落库 type=图片，文件落库 type=文件/链接/卡片）。

        注意：微信输入区工具栏**没有「发送图片」入口**，图片只能粘贴或拖拽，
        拖拽需要精确坐标（本项目的红线），所以剪贴板是唯一可行路径。
        """
        if self.cancelled():
            return False
        try:
            import clipboard as CB
        except Exception:
            return False

        if not path or not os.path.isfile(path):
            return False

        if kind is None:
            try:
                import media as MD
                kind = MD.classify(path)
            except Exception:
                kind = "image" if path.lower().endswith(
                    (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")) else "file"

        lock = self._lock()
        self._ensure_visible()
        field = self._input_field()
        if field is None:
            return False

        def _safe_clear_clip(seq: Optional[int]) -> None:
            if hasattr(CB, "clear_if_owner") and seq is not None:
                CB.clear_if_owner(seq, lock=lock)
            else:
                CB.clear(lock=lock)

        # 1+2) 前台确认 -> 写剪贴板 -> 聚焦输入框 -> 短静置 -> Ctrl+V 粘贴：
        # 必须在同一把锁内原子完成，否则另一线程会在写剪贴板与 Ctrl+V 之间覆盖/清空剪贴板！
        pasted = False
        clip_seq: Optional[int] = None
        with lock:
            self._reassert_foreground()
            ok = CB.set_image(path, lock=lock) if kind == "image" else CB.set_files([path], lock=lock)
            if not ok:
                return False
            if hasattr(CB, "current_seq"):
                clip_seq = CB.current_seq()
            try:
                if getattr(self, "_no_foreground_mode", False):
                    self._click(field)
                else:
                    field.SetFocus()
                time.sleep(0.15)
                self._send_vk(0x56, ctrl=True, fallback_keys="{Ctrl}v", target_ctrl=field, wait_s=0.1)
                pasted = True
            except Exception:
                pasted = False
                _safe_clear_clip(clip_seq)
        if not pasted:
            return False

        # 3) 等微信渲染预览（锁外轮询；发送按钮只在输入框有内容时才渲染，
        #    「按钮出现」就是粘贴成功的直接证据）
        deadline = time.time() + 8.0
        btn = None
        while time.time() < deadline:
            if self.cancelled():
                _safe_clear_clip(clip_seq)
                return False
            btn = self._send_button()
            if btn is not None:
                break
            time.sleep(0.5)
        if btn is None:
            _safe_clear_clip(clip_seq)
            return False

        # 4) 点发送（进锁先重申前台，原子点击）
        clicked = False
        with lock:
            self._reassert_foreground()
            clicked = self._click(btn)
            if not clicked:
                try:
                    btn.GetInvokePattern().Invoke()
                    clicked = True
                except Exception:
                    clicked = False
        time.sleep(1.5)
        # 仅当剪贴板仍归属本次写入时才清空，避免误删并发线程刚写入的素材
        _safe_clear_clip(clip_seq)
        return clicked

    def send_to(self, target: str, text: str, display: Optional[str] = None,
                username: Optional[str] = None,
                shot_path: Optional[str] = None,
                verify: bool = True,
                media_path: Optional[str] = None,
                media_kind: Optional[str] = None,
                media_first: bool = True,
                verify_timeout: float = 8.0,
                clear_before: bool = True,
                silent: Optional[bool] = None) -> Dict[str, Any]:
        """打开会话 -> 校验目标 -> 发送（可选先/后发素材）-> 回读校验 -> 截图。

        判定成功的条件：打开成功 + 已触发发送 + (输入框已清空 或 回读命中)
        UI 交互阶段（前台、打开会话、清输入框、剪贴板与发送触发）全程持锁保证原子性；
        触发完成后立即释放交互锁（静默模式下同时把微信退回原最小化/托盘/后台并切回原前台窗口），
        再执行超时轮询与数据库回读校验。
        """
        res: Dict[str, Any] = {"target": display or target, "ok": False}
        use_silent = getattr(self, "silent_send", False) if silent is None else bool(silent)
        use_hook = bool(getattr(self, "silent_hook", True))
        import silent_hook as _sh
        s_ctx = _sh.enter_silent_session(
            self.hwnd,
            silent_send=use_silent,
            use_hook=use_hook,
            lock=self._lock(),
        )
        res["silent_tier"] = s_ctx.get("tier")
        self._no_foreground_mode = (s_ctx.get("tier") == _sh.TIER_1A_DWM)
        restored_win = False
        try:
            # 取消检查要放在最前面：一条发送最长可能几十秒，
            # 点了停止之后绝不能还继续往下发。
            if self.cancelled():
                res["error"] = "已取消"
                res["cancelled"] = True
                return res

            has_text = bool((text or "").strip())
            has_media = bool(media_path)
            if not has_text and not has_media:
                res["error"] = "发送内容为空（文字和素材均为空）"
                return res

            # 控件树自愈必须在持锁前执行，避免 ensure_alive() 退避重试阻塞第二个微信实例
            kw_probe = _ZERO_WIDTH_RE.sub("", (display or target or "").strip()).strip()
            if kw_probe and not (
                kw_probe.endswith(("@chatroom", "@openim")) or kw_probe.startswith(("wxid_", "gh_"))
            ):
                ensure_fn = getattr(self, "ensure_alive", None)
                if callable(ensure_fn):
                    ensure_fn()
                if self.cancelled():
                    res["error"] = "已取消"
                    res["cancelled"] = True
                    return res

            # 锁纪律（v2.0.5 双微信）：不再整条消息持锁。open_chat /
            # clear_input / send_text / send_media 的每个 OS 原子操作
            # （SetFocus/Click/SendKeys/SetValue/剪贴板）在子函数内部
            # 各自进短临界区，操作间的等待 sleep 全部锁外。这样两个
            # 微信实例的原子操作全局互斥（不重叠、不抢前台/剪贴板），
            # 但单条消息的等待时间不再把另一个实例串行阻塞住。
            self._skip_ensure_alive = True
            try:
                opened_res = self.open_chat(target, display=display, username=username)
            finally:
                self._skip_ensure_alive = False
            if isinstance(opened_res, tuple):
                opened = bool(opened_res[0])
                open_err = str(opened_res[1] or "") if len(opened_res) > 1 else ""
            else:
                opened = bool(opened_res)
                open_err = str(self.last_open_error or "")

            # 若在 Tier 1A（DWMWA_CLOAK 零抢焦点）下打开会话失败，先自动降级到 Tier 1B（WS_EX_LAYERED 透明可见）重试
            if not opened and not self.cancelled() and s_ctx.get("tier") == _sh.TIER_1A_DWM:
                self._log("WARN", "隐身模式(%s)打开「%s」未成功（%s），自动降级重试…" % (s_ctx.get("tier"), display or target, open_err or "timeout"))
                if _sh.degrade_to_tier1b(s_ctx, lock=self._lock()):
                    self._no_foreground_mode = False
                    res["silent_tier"] = s_ctx.get("tier")
                    self._skip_ensure_alive = True
                    try:
                        opened_res = self.open_chat(target, display=display, username=username)
                    finally:
                        self._skip_ensure_alive = False
                    if isinstance(opened_res, tuple):
                        opened = bool(opened_res[0])
                        open_err = str(opened_res[1] or "") if len(opened_res) > 1 else ""
                    else:
                        opened = bool(opened_res)
                        open_err = str(self.last_open_error or "")

            # 若在 Tier 1A/1B/2（隐身/透明）下打开会话仍失败，立即自动降级到 Tier 3（可见归位）重试一次
            if not opened and not self.cancelled() and s_ctx.get("tier") in (_sh.TIER_1A_DWM, _sh.TIER_1_CLOAK, _sh.TIER_2_LAYERED):
                self._log("WARN", "透明/隐身模式(%s)打开「%s」未成功（%s），自动降级到可见归位模式重试…" % (s_ctx.get("tier"), display or target, open_err or "timeout"))
                _sh.degrade_to_tier3(s_ctx, lock=self._lock())
                self._no_foreground_mode = False
                res["silent_tier"] = s_ctx.get("tier")
                self._skip_ensure_alive = True
                try:
                    opened_res = self.open_chat(target, display=display, username=username)
                finally:
                    self._skip_ensure_alive = False
                if isinstance(opened_res, tuple):
                    opened = bool(opened_res[0])
                    open_err = str(opened_res[1] or "") if len(opened_res) > 1 else ""
                else:
                    opened = bool(opened_res)
                    open_err = str(self.last_open_error or "")
            if not opened:
                if self.cancelled():
                    res["error"] = "已取消"
                    res["cancelled"] = True
                    return res
                res["error"] = "打开会话失败：%s" % (
                    open_err or self.last_open_error or "未能校验目标（可能重名或名称变更）")
                return res

            if self.cancelled():
                res["error"] = "已取消"
                res["cancelled"] = True
                return res

            # 发送前先清空输入框，避免上一轮的残留混进来。
            # 清完要等一下并确认真的空了 —— 微信清空是异步的，
            # 立刻粘贴会和残留混在一起（纯素材发送就踩过这个坑）。
            # clear_before=False 时跳过（少数情况下用户想保留草稿）。
            if clear_before:
                self.clear_input()
                for _ in range(6):
                    if self.input_is_empty():
                        break
                    time.sleep(0.4)

            def _do_media() -> bool:
                if not has_media:
                    return True
                if self.cancelled():
                    return False
                return self.send_media(media_path, media_kind)

            def _do_text() -> bool:
                if not has_text:
                    return True
                if self.cancelled():
                    return False
                return self.send_text(text)

            if media_first:
                media_ok = _do_media()
                if has_media:
                    res["media"] = media_ok
                if has_media and not media_ok:
                    res["error"] = "发送素材失败（%s）" % os.path.basename(media_path or "")
                    return res
                if has_text:
                    time.sleep(1.0)      # 素材和文字之间留点间隔，避免挤在一起
                text_ok = _do_text()
            else:
                text_ok = _do_text()
                if has_text:
                    time.sleep(1.0)
                media_ok = _do_media()
                if has_media:
                    res["media"] = media_ok
                if has_media and not media_ok:
                    res["error"] = "发送素材失败（%s）" % os.path.basename(media_path or "")
                    return res

            if not text_ok and not self.cancelled() and s_ctx.get("tier") in (_sh.TIER_1A_DWM, _sh.TIER_1_CLOAK, _sh.TIER_2_LAYERED):
                _sh.degrade_to_tier3(s_ctx, lock=self._lock())
                self._no_foreground_mode = False
                res["silent_tier"] = s_ctx.get("tier")
                text_ok = _do_text()
            if not text_ok:
                res["error"] = "写入输入框或触发发送失败"
                return res

            cleared = self.input_is_empty()
            btn_gone = self._send_button() is None

            # --- 以下轮询、数据库回读校验与截图均为只读/非交互 ---
            if not cleared:
                deadline = time.time() + float(verify_timeout)
                while time.time() < deadline:
                    if self.input_is_empty():
                        cleared = True
                        break
                    if self.cancelled():
                        break
                    time.sleep(0.6)
                btn_gone = self._send_button() is None
            res["cleared"] = cleared
            res["btn_gone"] = btn_gone

            shot_taken = False
            if shot_path and (cleared or not verify):
                if s_ctx.get("tier") in (_sh.TIER_1A_DWM, _sh.TIER_1_CLOAK, _sh.TIER_2_LAYERED):
                    # 截图前先临时解除隐身/半透明，保证抓到完整聊天画面后再恢复原窗口
                    _sh.exit_silent_session(
                        {"tier": s_ctx["tier"], "hwnd": self.hwnd, "orig_ex": s_ctx.get("orig_ex"), "win_state": None},
                        lock=self._lock(),
                    )
                res["shot"] = shot_path if capture_window(self.hwnd, shot_path) else None
                shot_taken = True
                if s_ctx.get("win_state") is not None:
                    restore_window_state(self.hwnd, s_ctx["win_state"], lock=self._lock())
                restored_win = True

            if not restored_win:
                _sh.exit_silent_session(s_ctx, lock=self._lock())
                restored_win = True

            verified = False
            # 回读校验也要能被取消叫停（它最长等 verify_timeout）
            if verify and username and not self.cancelled() and (text or "").strip():
                verified = self.verify_in_db(username, text or "")
            res["verified"] = verified

            # 纯素材发送没有文字可回读，按「最近一条是不是图片/文件」判断。
            # 这是纯素材唯一可靠的落地证据（输入框清空也可能是残留被清掉）。
            media_verified = False
            if has_media and not has_text and username and not self.cancelled():
                media_verified = self.verify_media_in_db(
                    username, media_kind or "image",
                    timeout=float(verify_timeout))
            res["media_verified"] = media_verified

            if shot_path and not shot_taken:
                if use_silent and restored_win:
                    self._ensure_visible()
                res["shot"] = shot_path if capture_window(self.hwnd, shot_path) else None
                if use_silent and s_ctx.get("win_state") is not None:
                    restore_window_state(self.hwnd, s_ctx["win_state"], lock=self._lock())

            # 输入框已清空 = 微信把内容发走了（文字/图片/文件都适用）
            if cleared or verified or media_verified:
                res["ok"] = True
            elif has_text:
                res["error"] = "已触发发送，但输入框仍有内容且数据库未回读（可能发送失败）"
            else:
                res["error"] = "素材已触发发送，但输入区仍有内容（可能没发出去）"
            return res
        except Exception as exc:
            res["error"] = str(exc)
            return res
        finally:
            self._no_foreground_mode = False
            if not restored_win:
                _sh.exit_silent_session(s_ctx, lock=self._lock())
            self._send_count = getattr(self, "_send_count", 0) + 1
            _sh.trim_memory(deep=(self._send_count % 20 == 0))


def get_live_session_snapshot(hwnd: Optional[int] = None, lock: Any = None) -> Dict[str, Any]:
    """非侵入式读取当前微信窗口 #session_list 中的可见会话项。

    供 contacts.get_contacts(check_live_uia=True) 补充实时可查性；
    无窗口或控件树未就绪时返回 available=False 与空集合，不抛异常。
    """
    usernames = set()
    names = set()
    try:
        tree_lock = lock if (lock is not None and lock is not INTERACTION_LOCK) else None

        def _scan() -> Dict[str, Any]:
            init_com()
            target_hwnd = hwnd or find_wechat_window(restore=False)
            if not target_hwnd:
                return {"available": False, "usernames": usernames, "names": names}
            root = auto.ControlFromHandle(target_hwnd)
            if root is None:
                return {"available": False, "usernames": usernames, "names": names}
            lst = root.ListControl(searchDepth=30, AutomationId="session_list")
            if (lst is None or not lst.Exists(0.3)) and _window_client_type(target_hwnd) == "3x":
                for nm in ("会话", "会话列表", "Chats"):
                    cand_lst = root.ListControl(searchDepth=30, Name=nm)
                    if cand_lst is not None and cand_lst.Exists(0.3):
                        lst = cand_lst
                        break
            if lst is None or not lst.Exists(0.3):
                return {"available": False, "usernames": usernames, "names": names}
            for it in (lst.GetChildren() or []):
                try:
                    aid = (it.AutomationId or "").strip()
                    if aid.startswith("session_item_"):
                        u = aid[len("session_item_"):].strip()
                        if u:
                            usernames.add(u)
                    raw_nm = (it.Name or "").strip()
                    if raw_nm:
                        names.add(raw_nm)
                        first_nm = raw_nm.split("\n")[0].strip()
                        if first_nm:
                            names.add(first_nm)
                except Exception:
                    continue
            return {"available": True, "usernames": usernames, "names": names}

        if tree_lock is not None:
            with tree_lock:
                return _scan()
        return _scan()
    except Exception:
        return {"available": False, "usernames": usernames, "names": names}
