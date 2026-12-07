# -*- coding: utf-8 -*-
"""多级降级静默窗口控制器（Tier 1 轻量 DWM 隐身 Hook -> Tier 2 无 Hook 透明沉底 -> Tier 3 快闪归位 -> Tier 4 前台可见）。

设计原则：
1. 低内存占用：无常驻后台线程、无轮询定时器、DLL 仅 ~100KB 且按需懒加载；
   每次发送后可轻量回收生成代 COM/UIA 临时引用。
2. 多级自动降级：任意层级被系统策略/UIPI/安全软件拦截或不可用时，立即无感
   降级到下一层级，绝不因隐身失败阻断正常发送。
3. 线程与锁纪律：所有跨进程窗口状态切换都在调用方传入的交互锁内原子执行，
   绝不在锁内睡眠。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import gc
import os
import sys
import threading
from typing import Any, Dict, Optional

try:
    import win32con
    import win32gui
except Exception:
    win32con = None
    win32gui = None

WH_CALLWNDPROC = 4
SMTO_ABORTIFHUNG = 0x0002
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002

WCS_ACK_MAGIC = 0x5743534B
WCS_PROP_ACK = "WCS_CLOAK_ACK"

CMD_CLOAK_OFF = 0
CMD_CLOAK_ON = 1
CMD_PING = 2
CMD_FOCUS_SPOOF = 3
CMD_IAT_INSTALL = 4
CMD_IAT_REMOVE = 5
CMD_CLOAK_DWM_ON = 10
CMD_CLOAK_DWM_OFF = 11
CMD_CLICK_AT = 12
CMD_SEND_KEY = 13
CMD_SEND_UNICHAR = 14

TIER_1A_DWM = "tier1a_dwm_inproc"
TIER_1_CLOAK = "tier1_cloak"
TIER_2_LAYERED = "tier2_layered"
TIER_3_RESTORE = "tier3_restore"
TIER_4_VISIBLE = "tier4_visible"

_CTL_MSG_ID: Optional[int] = None
_DLL_LOCK = threading.Lock()
_HOOK_HANDLE: Optional[int] = None
_DLL_HMOD: Optional[int] = None
_DLL_FAILED = False


def _default_dll_path() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "wcs_cloak_x64.dll")


def _ctl_msg() -> int:
    global _CTL_MSG_ID
    if _CTL_MSG_ID is None:
        try:
            _CTL_MSG_ID = int(ctypes.windll.user32.RegisterWindowMessageW("WCS_CLOAK_CTL") or 0)
        except Exception:
            _CTL_MSG_ID = 0
    return _CTL_MSG_ID


def _is_win64() -> bool:
    return sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8


def _is_real_win32gui() -> bool:
    """E2E SimOS 会替换 win32gui 为内存桩对象；真机 Win32 才走系统级 Hook/Layered。"""
    if win32gui is None:
        return False
    return hasattr(win32gui, "__file__") or type(win32gui).__name__ == "module"


def _send_ctl(hwnd: int, cmd: int, lparam: int = 0, timeout_ms: int = 1200) -> bool:
    msg = _ctl_msg()
    if not msg or not hwnd:
        return False
    try:
        u32 = ctypes.windll.user32
        u32.RemovePropW(wintypes.HWND(hwnd), WCS_PROP_ACK)
        res = ctypes.c_size_t(0)
        ok = u32.SendMessageTimeoutW(
            wintypes.HWND(hwnd),
            wintypes.UINT(msg),
            wintypes.WPARAM(cmd),
            wintypes.LPARAM(lparam),
            wintypes.UINT(SMTO_ABORTIFHUNG),
            wintypes.UINT(timeout_ms),
            ctypes.byref(res),
        )
        if not ok:
            return False
        ack = u32.GetPropW(wintypes.HWND(hwnd), WCS_PROP_ACK)
        return int(ack or 0) == WCS_ACK_MAGIC
    except Exception:
        return False


def _attach_cloak_hook(hwnd: int, dll_path: Optional[str] = None) -> bool:
    """按需懒加载 wcs_cloak_x64.dll 并挂接到目标微信 UI 线程。"""
    global _HOOK_HANDLE, _DLL_HMOD, _DLL_FAILED
    if not _is_win64() or not _is_real_win32gui():
        return False
    path = dll_path or _default_dll_path()
    if not os.path.isfile(path):
        return False
    with _DLL_LOCK:
        if _DLL_FAILED:
            return False
        try:
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            tid = int(u32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None) or 0)
            if not tid:
                return False
            if _DLL_HMOD is None:
                k32.LoadLibraryW.restype = wintypes.HMODULE
                hmod = k32.LoadLibraryW(path)
                if not hmod:
                    _DLL_FAILED = True
                    return False
                _DLL_HMOD = int(hmod)
            if _HOOK_HANDLE is None:
                k32.GetProcAddress.restype = ctypes.c_void_p
                k32.GetProcAddress.argtypes = [wintypes.HMODULE, ctypes.c_char_p]
                proc = k32.GetProcAddress(wintypes.HMODULE(_DLL_HMOD), b"WcsCallWndProc")
                if not proc:
                    _DLL_FAILED = True
                    return False
                u32.SetWindowsHookExW.restype = wintypes.HHOOK
                u32.SetWindowsHookExW.argtypes = [
                    ctypes.c_int, ctypes.c_void_p, wintypes.HINSTANCE, wintypes.DWORD
                ]
                hhk = u32.SetWindowsHookExW(
                    WH_CALLWNDPROC, ctypes.c_void_p(proc), wintypes.HMODULE(_DLL_HMOD), tid
                )
                if not hhk:
                    return False
                _HOOK_HANDLE = int(hhk)
            return _send_ctl(hwnd, CMD_PING)
        except Exception:
            return False


def release_hook() -> None:
    """卸载全局 WH_CALLWNDPROC 钩子，释放微信进程内 DLL 映射。"""
    global _HOOK_HANDLE
    with _DLL_LOCK:
        if _HOOK_HANDLE is not None:
            try:
                ctypes.windll.user32.UnhookWindowsHookEx(wintypes.HHOOK(_HOOK_HANDLE))
            except Exception:
                pass
            _HOOK_HANDLE = None


def _try_enable_tier1a_dwm(hwnd: int, dll_path: Optional[str] = None) -> bool:
    if not _attach_cloak_hook(hwnd, dll_path=dll_path):
        return False
    return _send_ctl(hwnd, CMD_CLOAK_DWM_ON, 1)


def _disable_tier1a_dwm(hwnd: int) -> None:
    if _HOOK_HANDLE is not None and hwnd:
        _send_ctl(hwnd, CMD_CLOAK_DWM_OFF, 0)


def _try_enable_tier1(hwnd: int, focus_spoof: bool = False, dll_path: Optional[str] = None) -> bool:
    if not _attach_cloak_hook(hwnd, dll_path=dll_path):
        return False
    return _send_ctl(hwnd, CMD_CLOAK_ON, 1 if focus_spoof else 0)


def _disable_tier1(hwnd: int) -> None:
    if _HOOK_HANDLE is not None and hwnd:
        _send_ctl(hwnd, CMD_CLOAK_OFF, 0)


def inproc_click_control(hwnd: int, ctrl: Any) -> bool:
    """Route 2A：通过进程内 PostMessage/SendMessage 点击控件（不抢全局前台、不移动鼠标）。"""
    if not hwnd or ctrl is None or not _is_real_win32gui():
        return False
    try:
        rect = getattr(ctrl, "BoundingRectangle", None)
        if rect is None:
            return False
        sx = int((rect.left + rect.right) / 2)
        sy = int((rect.top + rect.bottom) / 2)
        if (rect.right - rect.left) <= 0 or (rect.bottom - rect.top) <= 0:
            return False
        pt = wintypes.POINT(sx, sy)
        if not ctypes.windll.user32.ScreenToClient(wintypes.HWND(hwnd), ctypes.byref(pt)):
            return False
        lp = (int(pt.x) & 0xFFFF) | ((int(pt.y) & 0xFFFF) << 16)
        return _send_ctl(hwnd, CMD_CLICK_AT, lp)
    except Exception:
        return False


def inproc_send_key(hwnd: int, vk: int, ctrl: bool = False) -> bool:
    """Route 2A：进程内伪造激活/Ctrl状态并投递按键（不抢全局前台）。"""
    if not hwnd or not _is_real_win32gui():
        return False
    lp = (int(vk) & 0xFFFF) | (0x10000 if ctrl else 0)
    return _send_ctl(hwnd, CMD_SEND_KEY, lp)


def inproc_send_text(hwnd: int, text: str) -> bool:
    """Route 2A：进程内逐字符投递 WM_CHAR（不碰剪贴板、不抢全局前台）。"""
    if not hwnd or not text or not _is_real_win32gui():
        return False
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            if not inproc_send_key(hwnd, 0x0D, ctrl=False):
                return False
            continue
        code = ord(ch)
        if code > 0xFFFF:
            # surrogate pair
            b = ch.encode("utf-16-le")
            for i in range(0, len(b), 2):
                u16 = int.from_bytes(b[i:i + 2], "little")
                if not _send_ctl(hwnd, CMD_SEND_UNICHAR, u16):
                    return False
        else:
            if not _send_ctl(hwnd, CMD_SEND_UNICHAR, code):
                return False
    return True


def _try_enable_tier2_layered(hwnd: int) -> Optional[int]:
    """尝试跨进程给窗口加 WS_EX_LAYERED(alpha=1) + WS_EX_TOOLWINDOW 并沉底。

    成功返回原始 ex_style，失败返回 None（自动降级到 Tier 3）。
    """
    if not _is_real_win32gui() or not hwnd:
        return None
    try:
        u32 = ctypes.windll.user32
        orig_ex = int(u32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE))
        new_ex = orig_ex | WS_EX_LAYERED
        u32.SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, ctypes.c_ssize_t(new_ex))
        cur_ex = int(u32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE))
        if not (cur_ex & WS_EX_LAYERED):
            return None
        if not u32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, 1, LWA_ALPHA):
            u32.SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, ctypes.c_ssize_t(orig_ex))
            return None
        return orig_ex
    except Exception:
        return None


def _disable_tier2_layered(hwnd: int, orig_ex: Optional[int]) -> None:
    if orig_ex is None or not _is_real_win32gui() or not hwnd:
        return
    try:
        u32 = ctypes.windll.user32
        if not (orig_ex & WS_EX_LAYERED):
            u32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, 255, LWA_ALPHA)
        u32.SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, ctypes.c_ssize_t(orig_ex))
    except Exception:
        pass


def enter_silent_session(
    hwnd: int,
    silent_send: bool = True,
    use_hook: bool = True,
    focus_spoof: bool = False,
    lock: Any = None,
    dll_path: Optional[str] = None,
) -> Dict[str, Any]:
    """按降级链进入静默发送会话，返回上下文 dict 供 exit_silent_session 恢复。

    降级顺序：
      - silent_send=False -> tier4_visible（前台正常显示）
      - Tier 1 (use_hook=True) -> DWMWA_CLOAK 进程内隐身
      - Tier 2 -> 跨进程 WS_EX_LAYERED(alpha=1) 透明沉底
      - Tier 3 -> 基础状态捕获与发完立即归位
    """
    import sender as _sender_mod

    if not silent_send or not hwnd:
        return {"tier": TIER_4_VISIBLE, "win_state": None, "orig_ex": None, "hwnd": hwnd}

    win_state = _sender_mod.capture_window_state(hwnd)
    tier = TIER_3_RESTORE
    orig_ex: Optional[int] = None

    with _sender_mod._resolve_lock(lock):
        if use_hook and _try_enable_tier1a_dwm(hwnd, dll_path=dll_path):
            tier = TIER_1A_DWM
        elif use_hook and _try_enable_tier1(hwnd, focus_spoof=focus_spoof, dll_path=dll_path):
            tier = TIER_1_CLOAK
        else:
            orig_ex = _try_enable_tier2_layered(hwnd)
            if orig_ex is not None:
                tier = TIER_2_LAYERED

    return {
        "tier": tier,
        "win_state": win_state,
        "orig_ex": orig_ex,
        "hwnd": hwnd,
    }


def degrade_to_tier1b(ctx: Optional[Dict[str, Any]], lock: Any = None) -> bool:
    """从 Tier 1A (DWMWA_CLOAK 零抢焦点) 降级到 Tier 1B (WS_EX_LAYERED 透明可见)。"""
    if not ctx or ctx.get("tier") != TIER_1A_DWM:
        return False
    hwnd = int(ctx.get("hwnd") or 0)
    import sender as _sender_mod

    with _sender_mod._resolve_lock(lock):
        _disable_tier1a_dwm(hwnd)
        if _try_enable_tier1(hwnd, focus_spoof=False):
            ctx["tier"] = TIER_1_CLOAK
            return True
        orig_ex = _try_enable_tier2_layered(hwnd)
        if orig_ex is not None:
            ctx["tier"] = TIER_2_LAYERED
            ctx["orig_ex"] = orig_ex
            return True
    ctx["tier"] = TIER_3_RESTORE
    return False


def degrade_to_tier3(ctx: Optional[Dict[str, Any]], lock: Any = None) -> None:
    """运行期从 Tier 1A/1B/2 自动降级到 Tier 3（保持当前窗口醒着，仅解除隐身/透明）。"""
    if not ctx:
        return
    tier = ctx.get("tier")
    if tier not in (TIER_1A_DWM, TIER_1_CLOAK, TIER_2_LAYERED):
        return
    hwnd = int(ctx.get("hwnd") or 0)
    import sender as _sender_mod

    with _sender_mod._resolve_lock(lock):
        if tier == TIER_1A_DWM:
            _disable_tier1a_dwm(hwnd)
        elif tier == TIER_1_CLOAK:
            _disable_tier1(hwnd)
        elif tier == TIER_2_LAYERED:
            _disable_tier2_layered(hwnd, ctx.get("orig_ex"))
    ctx["tier"] = TIER_3_RESTORE
    ctx["orig_ex"] = None


def exit_silent_session(ctx: Optional[Dict[str, Any]], lock: Any = None) -> None:
    """退出静默发送会话：按进入时的层级反向清理并把微信与用户窗口恢复原位。"""
    if not ctx:
        return
    tier = ctx.get("tier")
    if tier == TIER_4_VISIBLE:
        return
    hwnd = int(ctx.get("hwnd") or 0)
    import sender as _sender_mod

    with _sender_mod._resolve_lock(lock):
        if tier == TIER_1A_DWM:
            _disable_tier1a_dwm(hwnd)
        elif tier == TIER_1_CLOAK:
            _disable_tier1(hwnd)
        elif tier == TIER_2_LAYERED:
            _disable_tier2_layered(hwnd, ctx.get("orig_ex"))

    win_state = ctx.get("win_state")
    if win_state is not None:
        _sender_mod.restore_window_state(hwnd, win_state, lock=lock)


def trim_memory(deep: bool = False) -> None:
    """轻量回收临时 COM/UIA 包装对象，避免长驻运行时内存缓慢上涨。"""
    try:
        gc.collect(2 if deep else 0)
    except Exception:
        pass
