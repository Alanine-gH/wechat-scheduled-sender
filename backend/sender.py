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
# 所以窗口匹配不能认死一个类名，改为「类名含 QWindowIcon」+ 标题含微信 + 尺寸够大。
WECHAT_CLASS_HINT = "QWindowIcon"
WECHAT_TITLE_HINTS = ("微信", "Weixin", "WeChat")
# 主窗口最小边长。窗口被拖小是常态（实测见过 296x388），门槛定高了会「找不到微信」。
MIN_WINDOW_SIDE = 200
PW_RENDERFULLCONTENT = 0x00000002


# ---------------------------------------------------------------------------
# 名称归一化：微信搜索框对长名字 / emoji / 特殊符号很不友好
# ---------------------------------------------------------------------------
# 去掉空白、零宽字符、emoji、以及各种中英文装饰符号。
# 群名里常见的 【】& 1️⃣ 之类会让「整名搜索」搜不到，
# 所以改成「用归一化后的短关键词检索，再用模糊匹配认行」。
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")

_STRIP_RE = re.compile(
    r"[\s\u200b-\u200f\u2028-\u202f\u20d0-\u20ff\u2600-\u27bf\ufe0e\ufe0f"
    r"\U0001F000-\U0001FAFF"
    r"【】\[\]（）()<>《》「」『』·、，,。.：:；;！!？?…\-—_=+*#@/\\|~^&%$'\"`^]+"
)


def normalize_name(s: Optional[str]) -> str:
    """把名称压成「只剩实义字符」的形式，用于搜索与比较。"""
    return _STRIP_RE.sub("", s or "")


def search_keys(name: str, max_len: int = 6) -> List[str]:
    """给一个显示名，产出若干个检索词（按可用性排序）。

    优先用归一化后的前几个字（区分度通常最高）；不行再试尾部和原文。
    """
    norm = normalize_name(name)
    out: List[str] = []
    cands = []
    if norm:
        cands.append(norm[:max_len])
        if len(norm) > max_len:
            cands.append(norm[-max_len:])
        cands.append(norm)
    # 注意：不要把「带符号的原文」作为候选。
    # 输入 `上海财税-【` 这类残缺符号串时，微信只会给「搜索网络结果」，
    # 点进去就是搜一搜面板（实测）。
    for k in cands:
        k = (k or "").strip()
        if k and k not in out:
            out.append(k)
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
            # 兼容不同 Qt 版本的类名（Qt51514QWindowIcon / Qt624QWindowIcon …）
            if WECHAT_CLASS_HINT not in cls or "QWindowTool" in cls:
                return True
            title = win32gui.GetWindowText(hwnd)
            if not any(x in title for x in WECHAT_TITLE_HINTS):
                return True

            l, t, r, b = _rect(hwnd)
            w, h = r - l, b - t
            is_iconic = False
            try:
                is_iconic = bool(win32gui.IsIconic(hwnd))
            except Exception:
                is_iconic = False

            if (w < 300 or h < 300) and restore and is_iconic:
                # 最小化 → 先恢复，再重新量尺寸
                try:
                    with _resolve_lock(lock):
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

            # 门槛不能定太高：窗口被拖小是常态（实测见过 296x388），
            # 只要是个能用的窗口就收进来（或后台绑定允许保留最小化窗口）。
            if w < MIN_WINDOW_SIDE or h < MIN_WINDOW_SIDE:
                if not (include_iconic and not restore and is_iconic):
                    return True

            pid = _get_window_pid(hwnd)
            found.append({
                "hwnd": int(hwnd),
                "pid": int(pid),
                "title": title,
                "cls": cls,
                "rect": (l, t, r, b),
                "area": int(max(0, w) * max(0, h)),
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
            if was_iconic and win32con is not None:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if (not fast_if_visible or need_wait) and win32con is not None:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWNORMAL)
            fg = 0
            if hasattr(win32gui, "GetForegroundWindow"):
                try:
                    fg = win32gui.GetForegroundWindow()
                except Exception:
                    fg = 0
            if not fast_if_visible or need_wait or fg != hwnd:
                _attach_and_foreground(hwnd)
            visible = bool(win32gui.IsWindowVisible(hwnd)) if hasattr(win32gui, "IsWindowVisible") else True
    except Exception:
        return False
    if need_wait:
        time.sleep(0.8)
    return visible


# 已实测能正常热激活 gate 并物化出 mmui 控件树的微信版本。
# 版本只用于诊断信息，不参与放行判断 —— 能不能用一律看 _uia_ready()。
VERIFIED_WECHAT_VERSIONS = ("4.1.15.13", "4.1.15.53", "4.2.0.13")


_VERSION_DIR_RE = re.compile(r"^\d+\.\d+(\.\d+)*$")


def detect_wechat_version() -> Optional[str]:
    """推断正在运行的微信版本（形如 ``4.2.0.11``）。

    微信 4.x 有两种安装结构，两种都要认：
      * ``<安装目录>\\<版本>\\Weixin.exe``     —— exe 就在版本目录里
      * ``<安装目录>\\Weixin.exe`` + ``<安装目录>\\<版本>\\Weixin.dll``
        —— exe 是启动器，真正带版本的是子目录里的 Weixin.dll
        （本机就是这种：``C:\\soft\\Weixin\\Weixin.exe`` 与 ``4.2.0.11\\``）
    """
    try:
        import psutil
    except Exception:
        return None

    exe = None
    try:
        for p in psutil.process_iter(["name", "exe"]):
            try:
                if (p.info.get("name") or "").lower().startswith("weixin"):
                    e = p.info.get("exe")
                    if e:
                        exe = e
                        break
            except Exception:
                continue
    except Exception:
        return None
    if not exe:
        return None

    base = os.path.dirname(exe)
    # 情况 A：exe 自身就在版本目录里
    if _VERSION_DIR_RE.match(os.path.basename(base)):
        return os.path.basename(base)

    # 情况 B：启动器旁边按版本命名的子目录，取 Weixin.dll 最新的那个
    try:
        cands = []
        for n in os.listdir(base):
            full = os.path.join(base, n)
            if not (os.path.isdir(full) and _VERSION_DIR_RE.match(n)):
                continue
            dll = os.path.join(full, "Weixin.dll")
            cands.append((os.path.getmtime(dll) if os.path.exists(dll) else 0, n))
        if cands:
            cands.sort(reverse=True)
            return cands[0][1]
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# UIA gate 热激活
# ---------------------------------------------------------------------------
def wake_accessibility(hwnd: int, retries: int = 3, lock: Any = None) -> bool:
    """热激活 accessibility gate 并校验控件树是否实体化。

    微信重启/升级/重登后 gate byte 会重置为 0，控件树退回空壳；
    这里做多次重试，每次重新写入并校验。

    注意：第三方 ``wake(verify=True)`` 的「UIA 树已物化」只要求根控件
    ClassName 以 mmui:: 开头，**空壳也算成功**，不能拿它当结果。
    一律以本项目 ``_uia_ready``（要求 MainView 或 >=3 个 mmui 子控件）为准，
    否则会放行空壳树，重演 v2.0.2「47 张全群消息」误截事故。
    """
    for i in range(retries):
        # ensure_window_visible 自己管理短临界区，restore 静置 0.8s 在锁外完成；
        # 此处绝不可把 ensure_window_visible 包在 _resolve_lock(lock) 里，否则
        # 0.8s 睡眠会持锁阻塞另一实例。
        ensure_window_visible(hwnd, lock=lock, fast_if_visible=True)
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
    """检查控件树是否已实体化（gate 是否生效）。

    判定用两个信号，命中任一即可：

    1. 能按 AutomationId 找到主容器 ``MainView``。它是各页面（聊天/通讯录/
       朋友圈）共同的根容器，gate 生效就必然存在 —— 最可靠。
    2. 树里出现 >= need 个 ``mmui::`` 控件。

    注意第 2 条必须数到第 6 层：``mmui::MainView`` 本身就在第 4 层
    （窗口 → Pane → QWidget → QStackedWidget → MainView），
    只数 4 层会得到很少的计数，从而把「已就绪」误判成「gate 未生效」。
    """
    deadline = time.time() + timeout
    # 只读树探测绝不能持有全局 INTERACTION_LOCK（Exists(0.4) 轮询会阻塞
    # 另一微信实例的发送）；只有调用方显式传入自定义 per-engine lock 时
    # 才用该局部锁做树读取互斥。
    tree_lock = lock if (lock is not None and lock is not INTERACTION_LOCK) else None
    while time.time() < deadline:
        try:
            root = auto.ControlFromHandle(hwnd)
            if root is not None:
                if tree_lock is not None:
                    with tree_lock:
                        if root.GroupControl(searchDepth=30, AutomationId="MainView").Exists(0.4):
                            return True
                        if _count_mmui(root, 6) >= need:
                            return True
                else:
                    if root.GroupControl(searchDepth=30, AutomationId="MainView").Exists(0.4):
                        return True
                    if _count_mmui(root, 6) >= need:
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
# 发送引擎
# ---------------------------------------------------------------------------
class SendEngine:
    def _lock(self):
        return getattr(self, "interaction_lock", None) or INTERACTION_LOCK

    def _locked(self):
        return self._lock()

    def _reassert_foreground(self) -> bool:
        """在已持交互锁的临界区内快速确认窗口可见并切回 OS 前台，绝不在锁内 sleep。

        防止解锁睡眠期间另一线程抢走前台焦点，导致随后紧接的 SendKeys /
        Control.Click 落到错误的微信窗口。
        """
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
            lock = self._lock()
            tree_lock = lock if (lock is not None and lock is not INTERACTION_LOCK) else None
            if tree_lock is not None:
                with tree_lock:
                    root = auto.ControlFromHandle(self.hwnd)
                    if root is None:
                        return False
                    if _count_mmui(root, 4) >= 1:
                        return True
                    return root.GroupControl(searchDepth=30,
                                             AutomationId="MainView").Exists(0.25)
            root = auto.ControlFromHandle(self.hwnd)
            if root is None:
                return False
            if _count_mmui(root, 4) >= 1:
                return True
            return root.GroupControl(searchDepth=30,
                                     AutomationId="MainView").Exists(0.25)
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

        resolved_hwnd = hwnd
        if not resolved_hwnd and self.account:
            try:
                bindings = bind_wechat_instances(db_dir=self.db_dir)
                for item in bindings:
                    if item.get("bound") and item.get("account") == self.account and item.get("hwnd"):
                        resolved_hwnd = int(item["hwnd"])
                        break
            except Exception:
                resolved_hwnd = None
            if not resolved_hwnd:
                raise RuntimeError("未找到账号 %s 对应的微信主窗口，请确认该微信已登录" % self.account)
        if not resolved_hwnd:
            resolved_hwnd = find_wechat_window()
        self.hwnd = resolved_hwnd
        if not self.hwnd:
            raise RuntimeError("未找到微信主窗口，请先启动并登录微信")
        self.root = None
        # 最近一次成功打开的会话 username，避免重名联系人连续发送时误判为已在目标会话
        self._last_opened_username: Optional[str] = None
        # 最近一次 open_chat 失败的原因（供日志展示，便于定位）
        self.last_open_error: Optional[str] = None
        # 会话列表找不到目标时的具体原因（翻了几屏、扫了几项）
        self.last_session_error: Optional[str] = None
        # 取消回调：一次发送最长可能几十秒，不能只在「两条之间」判停止，
        # 必须能在发送过程内部被叫停（否则点了停止还会继续发下一条）。
        self.should_stop = should_stop or (lambda: False)
        self._ensure_uia()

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
        ensure_window_visible(self.hwnd, lock=lock, fast_if_visible=True)
        for attempt in range(1, 5):
            if wake_accessibility(self.hwnd, retries=1, lock=lock):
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
    def _search_box(self, min_width: int = 24):
        """取搜索输入框；不可用时返回 None（不抛异常）。

        微信 4.2.x 起搜索框控件可能换了类名，所以**不认死一个类名**，
        按可靠性依次尝试多种定位方式。

        另外搜索框会「缩起来」：窗口变窄、或拖动分隔条把会话列表压窄时，
        会折叠成只剩一个放大镜图标。这种控件宽度接近 0，
        SendKeys 打不进字却会让调用方以为「已经输入了关键词」，所以要拒绝。
        """
        if self.root is None:
            return None
        cands = []
        try:
            cands.append(self.root.EditControl(
                searchDepth=30, ClassName="mmui::XValidatorTextEdit"))
            # 4.2.x 备选：按 AutomationId 找
            for aid in ("search_input", "search_field", "search_edit"):
                cands.append(self.root.EditControl(searchDepth=30, AutomationId=aid))
            # 再备选：搜索容器里的任意 EditControl
            sf = self.root.GroupControl(searchDepth=30, ClassName="mmui::XSearchField")
            if sf.Exists(0.2):
                cands.append(sf.EditControl(searchDepth=6))
        except Exception:
            return None

        for ed in cands:
            try:
                if ed is None or not ed.Exists(0.25):
                    continue
                r = ed.BoundingRectangle
                if (r.right - r.left) < min_width or (r.bottom - r.top) < 10:
                    continue
                return ed
            except Exception:
                continue
        return None

    def _ensure_search_box(self, timeout: float = 6.0):
        """尽最大努力拿到可用的搜索框，失败返回 None。

        依次尝试：
          1. 直接找（搜索框正常展开时命中）
          2. Ctrl+F —— 微信的「搜索」快捷键，会把搜索框唤出并聚焦
          3. 点 ``mmui::XSearchField`` 容器（把折叠状态展开）
          4. 点容器里的放大镜图标按钮
        每一步之后都重新检查一次，全部失败才放弃。
        """
        deadline = time.time() + timeout

        def ok():
            box = self._search_box()
            return box if box is not None and box.Exists(0.2) else None

        box = ok()
        if box is not None:
            return box

        def _send_ctrl_f():
            with self._lock():
                self._reassert_foreground()
                auto.SendKeys("{Ctrl}f", waitTime=0.15)

        attempts = (
            ("Ctrl+F 唤出搜索", _send_ctrl_f),
            ("点击搜索框容器", lambda: self._click_search_field()),
            ("点击放大镜图标", lambda: self._click_search_icon()),
        )
        for name, act in attempts:
            if time.time() >= deadline:
                break
            try:
                act()
            except Exception:
                pass
            time.sleep(0.9)
            box = ok()
            if box is not None:
                return box

        # 最后再等一等（有些布局要等动画结束才把 EditControl 渲染出来）
        while time.time() < deadline:
            box = ok()
            if box is not None:
                return box
            time.sleep(0.3)
        return None

    def _search_field_container(self):
        if self.root is None:
            return None
        c = self.root.GroupControl(searchDepth=30, ClassName="mmui::XSearchField")
        return c if c.Exists(0.3) else None

    def _click_search_field(self) -> None:
        c = self._search_field_container()
        if c is not None:
            try:
                with self._lock():
                    self._reassert_foreground()
                    c.Click()
            except Exception:
                pass

    def _click_search_icon(self) -> None:
        c = self._search_field_container()
        if c is None:
            return
        try:
            for ch in c.GetChildren():
                if ch.ControlTypeName == "ButtonControl":
                    with self._lock():
                        self._reassert_foreground()
                        ch.Click()
                    return
        except Exception:
            pass

    def _search_list(self):
        if self.root is None:
            return None
        lst = self.root.ListControl(searchDepth=30, AutomationId="search_list")
        return lst if lst.Exists(0.3) else None

    def _session_list(self):
        if self.root is None:
            return None
        lst = self.root.ListControl(searchDepth=30, AutomationId="session_list")
        return lst if lst.Exists(0.3) else None

    def _input_field(self):
        if self.root is None:
            return None
        ed = self.root.EditControl(searchDepth=30, ClassName="mmui::ChatInputField")
        return ed if ed.Exists(0.3) else None

    def current_chat_name(self) -> Optional[str]:
        """输入框的 Name 会反映当前会话名，用作发送前校验。"""
        try:
            f = self._input_field()
            if f is not None:
                return (f.Name or "").strip() or None
        except Exception:
            pass
        return None

    # 搜索结果里属于「网络搜索」的入口行。点中它们会打开搜一搜面板
    # （返回公众号文章），而不是打开会话。必须跳过。
    NETWORK_ROW_HINTS = ("搜索网络结果", "搜一搜", "网络结果", "搜索文章", "查找")

    def _panel_present(self) -> bool:
        """当前是否盖着搜索浮层 / 搜一搜面板。

        只在真的有时才按 Esc —— 无脑按 Esc 会把可用的搜索框一起收掉，
        还会让微信重建渲染子窗口、把控件树弄没（实测）。
        """
        try:
            lst = self.root.ListControl(searchDepth=30, AutomationId="search_list")
            if lst.Exists(0.2):
                return True
            for cls in ("mmui::SearchContentPopover", "mmui::SearchContentView"):
                c = self.root.GroupControl(searchDepth=30, ClassName=cls)
                if c.Exists(0.2):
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
                    auto.SendKeys("{Esc}", waitTime=0.2)
            except Exception:
                pass
            time.sleep(0.45)
            if not self._panel_present():
                return

    def _dismiss_popover(self) -> None:
        """确保搜索浮层是干净的。

        **搜索框已经可用时不要按 Esc** —— Esc 会把搜索框收起来，
        导致后面 `_ensure_search_box()` 拿不到控件、直接判定失败
        （实测就是这样：开局搜索框可用，一轮 open_chat 后变不可用）。
        """
        if self._search_box() is not None:
            return
        self._escape_panels(2)
        if self._search_box() is None:
            # 可能停在通讯录/朋友圈等页面，切回「微信」标签页
            try:
                tab = self.root.ButtonControl(searchDepth=30, Name="微信")
                if tab.Exists(0.4):
                    with self._lock():
                        self._reassert_foreground()
                        tab.Click()
                    time.sleep(1.0)
            except Exception:
                pass
        return

    # -- 打开会话 ----------------------------------------------------------
    def _search_row_split(self, lst):
        """把搜索结果分成「聊天行」与「是否存在网络搜索入口」。

        返回 (list[(name, control)], 是否有网络入口)。
        """
        chats, has_network = [], False
        try:
            items = lst.GetChildren()
        except Exception:
            return chats, has_network
        for it in items:
            try:
                nm = (it.Name or "").strip()
            except Exception:
                continue
            if not nm:
                continue
            if any(h in nm for h in self.NETWORK_ROW_HINTS):
                has_network = True
                continue
            # 会话行会带换行分段（名称\n时间/预览），取首行做名称比较
            chats.append((nm.split("\n")[0].strip(), it))
        return chats, has_network

    def _already_in_chat(self, kw: str, display: Optional[str],
                         username: Optional[str] = None) -> bool:
        """当前是否已经就在目标会话里。

        为什么要单独判：**对「已经是当前会话」的列表项再点一次，微信不会
        切回去**（实测点完校验反而失败）。连续给同一个群发多条时就会踩到，
        所以先认一下，已经在就直接算打开成功。
        若提供了 username 且上次打开的是另一个 username，绝不误判为已在目标会话
        （防止两个重名联系人互相串台）。
        """
        uname = (username or "").strip()
        last_u = getattr(self, "_last_opened_username", None)
        if uname and last_u and last_u != uname:
            return False
        cur = self.current_chat_name()
        if not cur:
            return False
        names = [n for n in (display, kw) if n]
        cn = normalize_name(cur)
        for n in names:
            if n in cur or cur in n:
                return True
            nn = normalize_name(n)
            if nn and cn and (nn == cn or (len(nn) >= 4 and (nn in cn or cn in nn))):
                return True
        return False

    def open_chat(self, target: str, display: Optional[str] = None,
                  username: Optional[str] = None,
                  timeout: float = 12.0) -> Tuple[bool, str]:
        """打开会话。返回 ``(ok, error_reason)``，不抛出未处理异常。

        **只用显示名搜索，绝不用 wxid**：微信搜索框不认 wxid，
        输入 wxid 只会命中「搜索网络结果」，点进去就是搜一搜面板
        （公众号文章列表），而不是会话 —— 这正是实际踩到的 bug。

        也不再用「回车进入」作为兜底：在搜索框里按回车同样会触发网络搜索。
        """
        try:
            kw = (display or target or "").strip()
            kw_clean = _ZERO_WIDTH_RE.sub("", kw).strip()
            if not kw_clean:
                self.last_open_error = "目标为空，无法打开会话"
                return False, self.last_open_error

            # 只有 wxid / 群 id / openim id、没有显示名时，无法在会话列表里按名字找
            if kw_clean.endswith(("@chatroom", "@openim")) or kw_clean.startswith(("wxid_", "gh_")):
                self.last_open_error = "只给了 id（%s），没有可用显示名" % kw_clean
                return False, self.last_open_error

            # 控件树可能在上一次操作后消失了（微信会重建渲染子窗口），先自愈（重试退避在锁外）
            if not getattr(self, "_skip_ensure_alive", False):
                self.ensure_alive()

            if self.cancelled():
                self.last_open_error = "已取消"
                return False, self.last_open_error

            uname = (username or "").strip() or None

            # 锁纪律：子调用各自管理自己的短临界区（_click_session_item 的
            # SetFocus/SendKeys/Click、_scroll_session_list 的翻页），
            # 外层不再整段持锁 —— 整段持锁会把翻页+校验的几秒 sleep 全部
            # 串行到第二个微信实例上。_verify_chat / _already_in_chat 是
            # 只读轮询（Name/GetChildren），监控器不对其判违规。
            ensure_window_visible(self.hwnd, lock=self._lock(), fast_if_visible=True)

            # 已经就在这个会话里就别再点了（再点反而切不过去，见 _already_in_chat）
            if self._already_in_chat(kw, display, username=uname):
                if uname:
                    self._last_opened_username = uname
                self.last_open_error = None
                return True, ""

            # 清掉可能遮挡会话列表的搜索浮层（没有浮层时不会按 Esc）
            self._escape_panels(2)

            # 1) 会话列表里直接命中（唯一可靠路径，见下方说明）
            clicked = self._click_session_item(kw, username=uname)
            if clicked:
                if self._verify_chat(kw, display, timeout):
                    self._last_opened_username = uname
                    self.last_open_error = None
                    return True, ""
                self._last_opened_username = None
                self.last_open_error = "点中了「%s」，但会话没有切换过去" % kw
                return False, self.last_open_error

            # 2) 不再走搜索浮层。
            #    微信 4.2.0.11 实测：点搜索结果行打开的是「搜一搜 / 视频号」面板
            #    （一屏公众号文章），不是会话切换；Invoke、选中、回车同样
            #    都切不过去。硬点只会把界面搞乱、还留下一个无关面板。
            #    所以打开会话**只走会话列表** —— 它包含全部会话（按最近排序），
            #    配合 PageDown 翻页足以覆盖目标。
            self.last_open_error = getattr(self, "last_session_error", None) or (
                "会话列表里没找到「%s」。请先在微信里手动打开一次该群，"
                "或把它置顶，让它出现在列表靠前的位置。" % kw)
            return False, self.last_open_error
        except Exception as exc:
            self.last_open_error = str(exc) or "打开会话异常"
            return False, self.last_open_error

    def _pick_best_row(self, chats, display: str, key: str):
        """从搜索结果里挑出与目标最匹配的一行；不确定时返回 None。

        **宁可失败也不点错** —— 点错群的代价是把消息发到别人的群里。
        所以：归一化后完全相同 → 直接选；否则取相似度最高且明显领先的一行；
        若有两行分数接近（典型的「一堆相似群名」），放弃。
        """
        dn = normalize_name(display)
        scored = []
        for nm, it in chats:
            rn = normalize_name(nm)
            if not rn:
                continue
            if dn and rn == dn:
                score = 1.0
            elif dn and (dn in rn or rn in dn):
                score = 0.92
            else:
                score = difflib.SequenceMatcher(None, dn or key, rn).ratio()
            scored.append((score, nm, it))

        if not scored:
            return None
        scored.sort(key=lambda x: -x[0])
        best = scored[0]
        if best[0] < 0.60:
            return None
        if len(scored) > 1 and (best[0] - scored[1][0]) < 0.06:
            return None
        return best[2]

    @staticmethod
    def _session_snapshot(lst) -> Optional[List[Tuple[str, str]]]:
        """抓取会话列表当前可见子项的 (AutomationId, Name) 快照，用于判断翻页是否生效。"""
        try:
            return [
                (getattr(c, "AutomationId", "") or "", getattr(c, "Name", "") or "")
                for c in (lst.GetChildren() or [])
            ]
        except Exception:
            return None

    def _focus_session_list(self, lst, lock: Any = None, prefer_child: bool = False) -> bool:
        """确保键盘焦点真正落到会话列表上，避免 Home/PageDown 发进聊天输入框。"""
        child = None
        if prefer_child:
            try:
                children = lst.GetChildren() or []
                if children:
                    child = children[-1]
            except Exception:
                child = None
        with _resolve_lock(lock):
            self._reassert_foreground()
            if child is not None and hasattr(child, "SetFocus"):
                try:
                    child.SetFocus()
                    return True
                except Exception:
                    pass
            try:
                lst.SetFocus()
                return True
            except Exception:
                pass
            if not prefer_child:
                try:
                    children = lst.GetChildren() or []
                    if children and hasattr(children[0], "SetFocus"):
                        children[0].SetFocus()
                        return True
                except Exception:
                    pass
        return False

    def _send_key_to_session_list(self, lst, key: str, lock: Any = None,
                                  prefer_child: bool = False,
                                  focus_wait: float = 0.15,
                                  after_wait: float = 0.7) -> bool:
        if not self._focus_session_list(lst, lock=lock, prefer_child=prefer_child):
            return False
        time.sleep(focus_wait)
        with _resolve_lock(lock):
            self._reassert_foreground()
            try:
                auto.SendKeys(key, waitTime=0.1)
            except Exception:
                return False
        time.sleep(after_wait)
        return True

    def _wheel_scroll_session_list(self, lst, lock: Any = None) -> bool:
        """把鼠标移到会话列表中心再滚轮向下翻页，作为 PageDown 失焦时的兜底。"""
        try:
            rect = getattr(lst, "BoundingRectangle", None)
            if rect is None:
                return False
            cx = int((rect.left + rect.right) / 2)
            cy = int((rect.top + rect.bottom) / 2)
            if cx <= 0 or cy <= 0:
                return False
        except Exception:
            return False
        with _resolve_lock(lock):
            self._reassert_foreground()
            try:
                if hasattr(auto, "SetCursorPos"):
                    auto.SetCursorPos(cx, cy)
                if hasattr(auto, "WheelDown"):
                    auto.WheelDown(5, waitTime=0.1)
                    return True
            except Exception:
                return False
        return False

    def _scroll_session_list(self, lst, lock: Any = None) -> bool:
        """把会话列表往下翻一屏（返回是否翻动了）。

        实测（微信 4.2.0.11）：
          * 会话列表**不提供 ScrollPattern**（`GetScrollPattern()` 返回 None）；
          * 滚轮在未把鼠标移到列表上时不可靠；
          * **列表获焦后按 PageDown 可以稳定翻页**，但偶发失焦或渲染慢时单次
            PageDown 可能未翻动，因此这里加入「延迟复查 + 子项聚焦重试 + 定位滚轮兜底」，
            避免单次丢键直接误判为到底而提前结束扫描。
        """
        before = self._session_snapshot(lst)
        if not self._send_key_to_session_list(
            lst, "{PageDown}", lock=lock, prefer_child=False,
            focus_wait=0.2, after_wait=0.7
        ):
            return False
        if before is None:
            return True
        after = self._session_snapshot(lst)
        if after is not None and after != before:
            return True

        # 1) 等一下再查，防止 Qt 虚拟列表渲染略慢于 0.7s
        time.sleep(0.3)
        after = self._session_snapshot(lst)
        if after is not None and after != before:
            return True

        # 2) 用子项 SetFocus 抢回键盘焦点后再按一次 PageDown
        if self._send_key_to_session_list(
            lst, "{PageDown}", lock=lock, prefer_child=True,
            focus_wait=0.15, after_wait=0.7
        ):
            after = self._session_snapshot(lst)
            if after is not None and after != before:
                return True

        # 3) 定位到列表中心后滚轮兜底
        if self._wheel_scroll_session_list(lst, lock=lock):
            time.sleep(0.6)
            after = self._session_snapshot(lst)
            if after is not None and after != before:
                return True

        return False

    @staticmethod
    def _extract_item_names(it) -> List[str]:
        """提取会话列表项的候选显示名（兼容置顶前缀行或名称在子控件中的情况）。"""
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

    @classmethod
    def _match_session_name(cls, it, target: str, want: str) -> bool:
        """按显示名匹配会话项（支持短名称归一化）。"""
        for name in cls._extract_item_names(it):
            if name == target:
                return True
            if want and normalize_name(name) == want:
                return True
        return False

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

    @classmethod
    def _match_session_item(cls, it, target: str, want: str, uname: str) -> bool:
        """判断单个会话列表项是否匹配目标（提供 uname 时严格校验 AutomationId）。"""
        aid = getattr(it, "AutomationId", None) or ""
        if uname:
            return aid == ("session_item_%s" % uname)
        if aid == ("session_item_%s" % target):
            return True
        return cls._match_session_name(it, target, want)

    def _click_item_control(self, it, lock: Any) -> bool:
        """点击命中的会话项（主通道 Click，Invoke 仅作兜底）。"""
        clicked = False
        with lock:
            self._reassert_foreground()
            try:
                it.Click()
                clicked = True
            except Exception:
                try:
                    it.GetInvokePattern().Invoke()
                    clicked = True
                except Exception:
                    clicked = False
        time.sleep(1.2)
        return clicked

    def _click_session_item(self, target: str, max_scroll: int = 1200,
                            username: Optional[str] = None) -> bool:
        """在会话列表里找目标并点开。

        会话列表只渲染可见行（虚拟滚动），目标可能在可见区之外，
        所以必须翻页找。翻页用键盘 PageDown（见 `_scroll_session_list`）。
        max_scroll 对齐 get_sessions(limit=10000)，翻到底会自动停下。
        提供 username 时优先匹配 AutomationId == session_item_<username>，
        避免重名联系人点错会话。
        """
        lst = self._session_list()
        if lst is None and self.root is not None:
            # 可能停在通讯录/收藏等页面，切回「微信」标签页再取一次
            try:
                tab = self.root.ButtonControl(searchDepth=30, Name="微信")
                if tab is not None and tab.Exists(0.4):
                    with self._lock():
                        self._reassert_foreground()
                        tab.Click()
                    time.sleep(0.8)
                    lst = self._session_list()
            except Exception:
                pass
        if lst is None:
            self.last_session_error = "会话列表不可用（控件树可能没实体化）"
            return False
        want = normalize_name(target)
        uname = (username or "").strip()
        scanned = 0
        scrolled = 0
        lock = self._lock()

        def _page_uses_display_aid(items_list, req_uname: str) -> bool:
            """微信 4.2.x 的 AutomationId 往往是 session_item_<显示名> 而非 wxid/@chatroom。
            若当前页已有 >=3 个 session_item_* 且后缀全不是内部 ID，说明本版本用显示名作 aid。
            """
            if not self._is_id_suffix(req_uname):
                return False
            s_aids = []
            for item in (items_list or []):
                a = getattr(item, "AutomationId", None) or ""
                if a.startswith("session_item_"):
                    s_aids.append(a[len("session_item_"):])
            return len(s_aids) >= 3 and not any(self._is_id_suffix(suf) for suf in s_aids)

        # 快路径：若目标已经在当前可见列表项中，直接点开，省去 Home 滚顶等待
        try:
            visible_items = lst.GetChildren() or []
            fast_uname = "" if _page_uses_display_aid(visible_items, uname) else uname
            for it in visible_items:
                try:
                    if self._match_session_item(it, target, want, fast_uname):
                        return self._click_item_control(it, lock)
                except Exception:
                    continue
        except Exception:
            pass

        def _scroll_to_top() -> None:
            # 先把列表回到顶部再往下找。
            # 打开会话会让它跳到列表最前，所以每次查找都必须从头开始，
            # 否则会从上次翻到的位置继续，把靠前的目标漏掉。
            # 若 lst.SetFocus() 未能从输入框抢回焦点，再用子项聚焦兜底发一次 {Home}。
            before_home = self._session_snapshot(lst)
            self._send_key_to_session_list(
                lst, "{Home}", lock=lock, prefer_child=False,
                focus_wait=0.15, after_wait=0.5
            )
            after_home = self._session_snapshot(lst)
            if before_home is not None and after_home == before_home:
                self._send_key_to_session_list(
                    lst, "{Home}", lock=lock, prefer_child=True,
                    focus_wait=0.15, after_wait=0.4
                )

        def _scan_pass(use_uname: str) -> Tuple[bool, int, int, int, int, int, List[str]]:
            p_scanned = 0
            p_scrolled = 0
            p_aid_count = 0
            p_id_aid_count = 0
            p_name_hits = 0
            p_sample_aids: List[str] = []
            _scroll_to_top()
            for _round in range(max_scroll + 1):
                if self.cancelled():
                    self.last_session_error = "已取消"
                    return False, p_scrolled, p_scanned, p_aid_count, p_id_aid_count, p_name_hits, p_sample_aids
                try:
                    items = lst.GetChildren()
                except Exception:
                    self.last_session_error = "读取会话列表失败"
                    return False, p_scrolled, p_scanned, p_aid_count, p_id_aid_count, p_name_hits, p_sample_aids
                p_scanned += len(items)
                page_uname = (
                    "" if (use_uname and p_id_aid_count == 0 and _page_uses_display_aid(items, use_uname))
                    else use_uname
                )
                for it in items:
                    try:
                        aid = getattr(it, "AutomationId", None) or ""
                        if len(p_sample_aids) < 3 and aid:
                            p_sample_aids.append(aid[:40])
                        if aid.startswith("session_item_"):
                            p_aid_count += 1
                            if self._is_id_suffix(aid[len("session_item_"):]):
                                p_id_aid_count += 1
                        if use_uname and self._match_session_name(it, target, want):
                            p_name_hits += 1
                        if self._match_session_item(it, target, want, page_uname):
                            return (
                                self._click_item_control(it, lock),
                                p_scrolled, p_scanned, p_aid_count, p_id_aid_count, p_name_hits, p_sample_aids,
                            )
                    except Exception:
                        continue
                if not self._scroll_session_list(lst, lock=lock):
                    break
                p_scrolled += 1
            return False, p_scrolled, p_scanned, p_aid_count, p_id_aid_count, p_name_hits, p_sample_aids

        ok, scrolled, scanned, aid_count, id_aid_count, name_hits, sample_aids = _scan_pass(uname)
        if ok:
            return True
        if self.cancelled() or self.last_session_error in ("已取消", "读取会话列表失败"):
            return False

        # 若整轮扫描均未出现内部 ID 形态的 session_item_*（包括完全无 aid 或 aid 为显示名），
        # 且显示名曾命中目标，则回退按显示名精确点开，不破坏重名防护。
        if uname and id_aid_count == 0 and name_hits > 0:
            ok2, sc2, sn2, _, _, _, _ = _scan_pass("")
            scrolled += sc2
            scanned += sn2
            if ok2:
                return True
            if self.cancelled() or self.last_session_error in ("已取消", "读取会话列表失败"):
                return False

        wx_ver = detect_wechat_version() or "未知"
        sample_str = ",".join(sample_aids) if sample_aids else "无"
        self.last_session_error = (
            "会话列表翻了 %d 屏、共扫过 %d 项（aid=%d, id_aid=%d, 微信=%s, 样本=%s），没找到「%s」"
            % (scrolled, scanned, aid_count, id_aid_count, wx_ver, sample_str, target))
        return False

    def _verify_chat(self, kw: str, display: Optional[str], timeout: float = 12.0) -> bool:
        """校验当前会话是否为目标（防止重名发错）。

        搜索关键词往往是「去掉符号后的短片段」（例如用「代博会浦飞出海」去找
        群名「【代博会】浦飞出海&会计工厂1️⃣」），所以除了原文比较，
        还要把两边都归一化后再比一次，否则命中了也认不出来。
        """
        names = [n for n in (kw, display) if n]
        norms = [normalize_name(n) for n in names]
        norms = [d for d in norms if d]
        deadline = time.time() + timeout
        while time.time() < deadline:
            cur = self.current_chat_name()
            if cur:
                for n in names:
                    if n in cur or cur in n:
                        return True
                cn = normalize_name(cur)
                if cn:
                    for d in norms:
                        if d == cn:
                            return True
                        # 片段匹配要求至少 4 个字，避免过短关键词误判
                        if len(d) >= 4 and (d in cn or cn in d):
                            return True
            time.sleep(0.4)
        return False

    # -- 发送 --------------------------------------------------------------
    def _send_button(self):
        """定位发送按钮。

        注意：该按钮（mmui::XOutlineButton, Name='发送'）只在输入框有内容时
        才会被渲染出来，因此必须在写入文本之后再查找。
        """
        if self.root is None:
            return None
        iv = self.root.GroupControl(searchDepth=30, ClassName="mmui::ChatInputView")
        if not iv.Exists(0.3):
            return None
        btn = iv.ButtonControl(searchDepth=6, Name="发送")
        if btn.Exists(0.4):
            return btn
        # 退化：按类名找
        btn = iv.ButtonControl(searchDepth=6, ClassName="mmui::XOutlineButton")
        return btn if btn.Exists(0.3) else None

    def send_text(self, text: str) -> bool:
        """写入输入框并触发发送。返回 True 表示已触发（不代表已落库）。

        锁纪律：每个 OS 原子操作（清空/写入/点击/回车）单独进临界区，
        每次进锁先重申前台焦点；操作之间的等待 sleep 一律在锁外。
        """
        lock = self._lock()
        ensure_window_visible(self.hwnd, lock=lock, fast_if_visible=True)
        field = self._input_field()
        if field is None:
            raise RuntimeError("未找到输入框 chat_input_field")
        with lock:
            self._reassert_foreground()
            try:
                field.Click()
            except Exception:
                pass
        time.sleep(0.2)

        # 清空 + 写入（无睡眠间隔，同临界区原子完成，避免并发穿插）
        wrote = False
        with lock:
            self._reassert_foreground()
            try:
                field.GetValuePattern().SetValue("")
            except Exception:
                try:
                    field.SendKeys("{Ctrl}a", waitTime=0.05)
                    field.SendKeys("{Delete}", waitTime=0.05)
                except Exception:
                    pass
            try:
                field.GetValuePattern().SetValue(text)
                wrote = True
            except Exception:
                try:
                    field.SendKeys(text, waitTime=0.02)
                    wrote = True
                except Exception:
                    wrote = False
        if not wrote:
            return False

        # 等待按钮渲染出来（锁外）
        time.sleep(0.6)
        btn = self._send_button()

        # 实测结论：该按钮的 InvokePattern 无效（输入框不会清空），
        # 必须用 Click（控件级点击，仍由 UIA 定位，不依赖屏幕坐标）或回车。
        if btn is not None:
            clicked = False
            with lock:
                self._reassert_foreground()
                try:
                    btn.Click()
                    clicked = True
                except Exception:
                    pass
            if clicked:
                time.sleep(0.5)
                if self.input_is_empty():
                    return True

        # 退化：回车发送
        with lock:
            self._reassert_foreground()
            try:
                field.SetFocus()
                field.SendKeys("{Enter}", waitTime=0.1)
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
        """
        if not username:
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
            vp = f.GetValuePattern()
            # uiautomation 的 ValuePattern 用 Value 属性
            try:
                val = vp.Value
            except Exception:
                val = ""
            return not (val or "").strip()
        except Exception:
            return False

    def verify_in_db(self, username: Optional[str], text: str,
                     timeout: float = 8.0) -> bool:
        """数据库回读校验：确认消息真的落库（绑定实例账号，不持有交互锁）。"""
        if not username:
            return False
        probe = (text or "")[:16]
        if not probe:
            return False
        db = None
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
        ensure_window_visible(self.hwnd, lock=lock, fast_if_visible=True)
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
                field.SetFocus()
                time.sleep(0.15)
                field.SendKeys("{Ctrl}v", waitTime=0.1)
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
            try:
                btn.Click()
                clicked = True
            except Exception:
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
                clear_before: bool = True) -> Dict[str, Any]:
        """打开会话 -> 校验目标 -> 发送（可选先/后发素材）-> 回读校验 -> 截图。

        判定成功的条件：打开成功 + 已触发发送 + (输入框已清空 或 回读命中)
        UI 交互阶段（前台、打开会话、清输入框、剪贴板与发送触发）全程持锁保证原子性；
        触发完成后立即释放交互锁，再执行超时轮询、数据库回读校验与后台截图。
        """
        res: Dict[str, Any] = {"target": display or target, "ok": False}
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

            if shot_path:
                res["shot"] = shot_path if capture_window(self.hwnd, shot_path) else None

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
