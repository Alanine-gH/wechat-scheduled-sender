// Lightweight Win32 DWM-Cloak, IAT Focus-Spoof & In-Process Input Helper DLL for WeChat 4.x
// - Zero STL, zero CRT heap bloat, zero background threads (<120KB DLL)
// - No protocol/packet hooks, no Weixin.dll version-dependent byte offsets
// - Supports Route 2A (DWMWA_CLOAK + IAT focus/ctrl spoof + PostMessage/SendMessage)
//   and Route 2B/1B (WS_EX_LAYERED alpha=1)

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <dwmapi.h>

#ifndef DWMWA_CLOAK
#define DWMWA_CLOAK 13
#endif

#define WCS_ACK_MAGIC ((ULONG_PTR)0x5743534B) // "WCSK"
#define WCS_PROP_ACK  L"WCS_CLOAK_ACK"

enum WcsCmd {
    CMD_CLOAK_OFF     = 0,
    CMD_CLOAK_ON      = 1,
    CMD_PING          = 2,
    CMD_FOCUS_SPOOF   = 3,
    CMD_IAT_INSTALL   = 4,
    CMD_IAT_REMOVE    = 5,
    CMD_CLOAK_DWM_ON  = 10,
    CMD_CLOAK_DWM_OFF = 11,
    CMD_CLICK_AT      = 12,
    CMD_SEND_KEY      = 13,
    CMD_SEND_UNICHAR  = 14,
};

static UINT      g_ctl_msg     = 0;
static HWND      g_layered_hwnd = NULL;
static HWND      g_dwm_hwnd     = NULL;
static LONG_PTR  g_orig_ex      = 0;
static BOOL      g_has_orig_ex  = FALSE;
static HWND      g_spoof_hwnd   = NULL;
static BOOL      g_spoof_ctrl   = FALSE;
static DWORD     g_ui_tid       = 0;
static BOOL      g_iat_active   = FALSE;

typedef HWND  (WINAPI *PFN_GetWnd)(void);
typedef SHORT (WINAPI *PFN_GetKey)(int);

static PFN_GetWnd g_orig_GetForegroundWindow = NULL;
static PFN_GetWnd g_orig_GetActiveWindow     = NULL;
static PFN_GetWnd g_orig_GetFocus            = NULL;
static PFN_GetKey g_orig_GetKeyState         = NULL;
static PFN_GetKey g_orig_GetAsyncKeyState    = NULL;

struct IatSlot {
    void** slot;
    void*  orig;
};
static IatSlot g_slots[32];
static int     g_slot_count = 0;

static HWND WINAPI Hook_GetForegroundWindow(void) {
    if (g_spoof_hwnd && GetCurrentThreadId() == g_ui_tid && IsWindow(g_spoof_hwnd)) {
        return g_spoof_hwnd;
    }
    return g_orig_GetForegroundWindow ? g_orig_GetForegroundWindow() : NULL;
}

static HWND WINAPI Hook_GetActiveWindow(void) {
    if (g_spoof_hwnd && GetCurrentThreadId() == g_ui_tid && IsWindow(g_spoof_hwnd)) {
        return g_spoof_hwnd;
    }
    return g_orig_GetActiveWindow ? g_orig_GetActiveWindow() : NULL;
}

static HWND WINAPI Hook_GetFocus(void) {
    if (g_spoof_hwnd && GetCurrentThreadId() == g_ui_tid && IsWindow(g_spoof_hwnd)) {
        return g_spoof_hwnd;
    }
    return g_orig_GetFocus ? g_orig_GetFocus() : NULL;
}

static SHORT WINAPI Hook_GetKeyState(int nVirtKey) {
    if (g_spoof_ctrl && GetCurrentThreadId() == g_ui_tid &&
        (nVirtKey == VK_CONTROL || nVirtKey == VK_LCONTROL)) {
        return (SHORT)0x8000;
    }
    return g_orig_GetKeyState ? g_orig_GetKeyState(nVirtKey) : 0;
}

static SHORT WINAPI Hook_GetAsyncKeyState(int vKey) {
    if (g_spoof_ctrl && GetCurrentThreadId() == g_ui_tid &&
        (vKey == VK_CONTROL || vKey == VK_LCONTROL)) {
        return (SHORT)0x8000;
    }
    return g_orig_GetAsyncKeyState ? g_orig_GetAsyncKeyState(vKey) : 0;
}

static int ASCII_CaseInsensitiveEq(const char* a, const char* b) {
    if (!a || !b) return 0;
    while (*a && *b) {
        char ca = (*a >= 'A' && *a <= 'Z') ? (*a + 32) : *a;
        char cb = (*b >= 'A' && *b <= 'Z') ? (*b + 32) : *b;
        if (ca != cb) return 0;
        ++a;
        ++b;
    }
    return *a == 0 && *b == 0;
}

static int ASCII_StrEq(const char* a, const char* b) {
    if (!a || !b) return 0;
    while (*a && *b && *a == *b) { ++a; ++b; }
    return *a == 0 && *b == 0;
}

static void PatchModuleIat(HMODULE mod) {
    if (!mod) return;
    BYTE* base = (BYTE*)mod;
    IMAGE_DOS_HEADER* dos = (IMAGE_DOS_HEADER*)base;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    IMAGE_NT_HEADERS* nt = (IMAGE_NT_HEADERS*)(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;
    IMAGE_DATA_DIRECTORY dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!dir.VirtualAddress || !dir.Size) return;

    IMAGE_IMPORT_DESCRIPTOR* imp = (IMAGE_IMPORT_DESCRIPTOR*)(base + dir.VirtualAddress);
    for (; imp->Name; ++imp) {
        const char* dll = (const char*)(base + imp->Name);
        if (!ASCII_CaseInsensitiveEq(dll, "user32.dll")) continue;

        IMAGE_THUNK_DATA* origThunk = (IMAGE_THUNK_DATA*)(base + (imp->OriginalFirstThunk ? imp->OriginalFirstThunk : imp->FirstThunk));
        IMAGE_THUNK_DATA* iatThunk  = (IMAGE_THUNK_DATA*)(base + imp->FirstThunk);
        for (; origThunk->u1.AddressOfData; ++origThunk, ++iatThunk) {
            if (IMAGE_SNAP_BY_ORDINAL(origThunk->u1.Ordinal)) continue;
            IMAGE_IMPORT_BY_NAME* ibn = (IMAGE_IMPORT_BY_NAME*)(base + origThunk->u1.AddressOfData);
            const char* fn = (const char*)ibn->Name;
            void* hookFn = NULL;
            if (ASCII_StrEq(fn, "GetForegroundWindow"))      hookFn = (void*)Hook_GetForegroundWindow;
            else if (ASCII_StrEq(fn, "GetActiveWindow"))     hookFn = (void*)Hook_GetActiveWindow;
            else if (ASCII_StrEq(fn, "GetFocus"))            hookFn = (void*)Hook_GetFocus;
            else if (ASCII_StrEq(fn, "GetKeyState"))         hookFn = (void*)Hook_GetKeyState;
            else if (ASCII_StrEq(fn, "GetAsyncKeyState"))    hookFn = (void*)Hook_GetAsyncKeyState;
            if (!hookFn) continue;

            void** slot = (void**)&iatThunk->u1.Function;
            if (*slot == hookFn) continue;
            if (g_slot_count >= (int)(sizeof(g_slots) / sizeof(g_slots[0]))) return;

            DWORD oldProt = 0;
            if (VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &oldProt)) {
                g_slots[g_slot_count].slot = slot;
                g_slots[g_slot_count].orig = *slot;
                ++g_slot_count;
                *slot = hookFn;
                VirtualProtect(slot, sizeof(void*), oldProt, &oldProt);
            }
        }
    }
}

static void InstallIatHooks(void) {
    if (g_iat_active) return;
    HMODULE u32 = GetModuleHandleW(L"user32.dll");
    if (u32) {
        g_orig_GetForegroundWindow = (PFN_GetWnd)GetProcAddress(u32, "GetForegroundWindow");
        g_orig_GetActiveWindow     = (PFN_GetWnd)GetProcAddress(u32, "GetActiveWindow");
        g_orig_GetFocus            = (PFN_GetWnd)GetProcAddress(u32, "GetFocus");
        g_orig_GetKeyState         = (PFN_GetKey)GetProcAddress(u32, "GetKeyState");
        g_orig_GetAsyncKeyState    = (PFN_GetKey)GetProcAddress(u32, "GetAsyncKeyState");
    }
    PatchModuleIat(GetModuleHandleW(NULL));
    HMODULE wxDll = GetModuleHandleW(L"Weixin.dll");
    if (wxDll) PatchModuleIat(wxDll);
    HMODULE wxWin = GetModuleHandleW(L"WeChatWin.dll");
    if (wxWin) PatchModuleIat(wxWin);
    g_iat_active = (g_slot_count > 0);
}

static void RemoveIatHooks(void) {
    g_spoof_hwnd = NULL;
    g_spoof_ctrl = FALSE;
    for (int i = 0; i < g_slot_count; ++i) {
        void** slot = g_slots[i].slot;
        void*  orig = g_slots[i].orig;
        if (!slot || !orig) continue;
        DWORD oldProt = 0;
        if (VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &oldProt)) {
            *slot = orig;
            VirtualProtect(slot, sizeof(void*), oldProt, &oldProt);
        }
    }
    g_slot_count = 0;
    g_iat_active = FALSE;
}

static void ApplyInProcessLayered(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    if (!g_has_orig_ex) {
        g_orig_ex = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        g_has_orig_ex = TRUE;
    }
    SetWindowLongPtrW(hwnd, GWL_EXSTYLE, g_orig_ex | WS_EX_LAYERED);
    SetLayeredWindowAttributes(hwnd, 0, 1, LWA_ALPHA);
    g_layered_hwnd = hwnd;
}

static void RestoreInProcessLayered(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    if (g_has_orig_ex) {
        if (!(g_orig_ex & WS_EX_LAYERED)) {
            SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA);
        }
        SetWindowLongPtrW(hwnd, GWL_EXSTYLE, g_orig_ex);
        g_has_orig_ex = FALSE;
    }
    if (g_layered_hwnd == hwnd) g_layered_hwnd = NULL;
}

static void ApplyDwmCloakOn(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    BOOL cloak = TRUE;
    HRESULT hr = DwmSetWindowAttribute(hwnd, DWMWA_CLOAK, &cloak, sizeof(cloak));
    if (SUCCEEDED(hr)) {
        g_dwm_hwnd = hwnd;
        if (!IsWindowVisible(hwnd) || IsIconic(hwnd)) {
            ShowWindow(hwnd, SW_SHOWNOACTIVATE);
        }
        InstallIatHooks();
        g_spoof_hwnd = hwnd;
        SendMessageW(hwnd, WM_ACTIVATE, WA_ACTIVE, 0);
        SendMessageW(hwnd, WM_SETFOCUS, 0, 0);
        SetPropW(hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
    } else {
        SetPropW(hwnd, WCS_PROP_ACK, (HANDLE)0);
    }
}

static void RestoreDwmCloakOff(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    g_spoof_hwnd = NULL;
    g_spoof_ctrl = FALSE;
    BOOL cloak = FALSE;
    DwmSetWindowAttribute(hwnd, DWMWA_CLOAK, &cloak, sizeof(cloak));
    if (g_dwm_hwnd == hwnd) g_dwm_hwnd = NULL;
}

static LPARAM MakeKeyLParam(UINT vk, BOOL isUp) {
    UINT scan = MapVirtualKeyW(vk, MAPVK_VK_TO_VSC);
    LPARAM lp = 1 | ((LPARAM)(scan & 0xFF) << 16);
    if (isUp) lp |= (LPARAM)0xC0000000;
    return lp;
}

static void EnsureMsgRegistered(void) {
    if (!g_ctl_msg) {
        g_ctl_msg = RegisterWindowMessageW(L"WCS_CLOAK_CTL");
    }
}

extern "C" __declspec(dllexport) LRESULT CALLBACK WcsCallWndProc(int nCode, WPARAM wParam, LPARAM lParam) {
    EnsureMsgRegistered();
    if (nCode >= 0 && lParam && g_ctl_msg) {
        const CWPSTRUCT* cwp = (const CWPSTRUCT*)lParam;
        if (cwp->message == g_ctl_msg && cwp->hwnd) {
            g_ui_tid = GetCurrentThreadId();
            switch ((int)cwp->wParam) {
                case CMD_PING: {
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    break;
                }
                case CMD_CLOAK_ON: {
                    ApplyInProcessLayered(cwp->hwnd);
                    LONG_PTR cur = GetWindowLongPtrW(cwp->hwnd, GWL_EXSTYLE);
                    if (cur & WS_EX_LAYERED) {
                        if (cwp->lParam) {
                            InstallIatHooks();
                            g_spoof_hwnd = cwp->hwnd;
                        }
                        SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    } else {
                        SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)0);
                    }
                    break;
                }
                case CMD_CLOAK_OFF: {
                    RestoreInProcessLayered(cwp->hwnd);
                    g_spoof_hwnd = NULL;
                    g_spoof_ctrl = FALSE;
                    RemovePropW(cwp->hwnd, WCS_PROP_ACK);
                    break;
                }
                case CMD_CLOAK_DWM_ON: {
                    ApplyDwmCloakOn(cwp->hwnd);
                    break;
                }
                case CMD_CLOAK_DWM_OFF: {
                    RestoreDwmCloakOff(cwp->hwnd);
                    RemovePropW(cwp->hwnd, WCS_PROP_ACK);
                    break;
                }
                case CMD_CLICK_AT: {
                    InstallIatHooks();
                    g_spoof_hwnd = cwp->hwnd;
                    SendMessageW(cwp->hwnd, WM_ACTIVATE, WA_ACTIVE, 0);
                    SendMessageW(cwp->hwnd, WM_MOUSEMOVE, 0, cwp->lParam);
                    SendMessageW(cwp->hwnd, WM_LBUTTONDOWN, MK_LBUTTON, cwp->lParam);
                    SendMessageW(cwp->hwnd, WM_LBUTTONUP, 0, cwp->lParam);
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    break;
                }
                case CMD_SEND_KEY: {
                    UINT vk = (UINT)(cwp->lParam & 0xFFFF);
                    BOOL useCtrl = ((cwp->lParam & 0x10000) != 0);
                    InstallIatHooks();
                    g_spoof_hwnd = cwp->hwnd;
                    SendMessageW(cwp->hwnd, WM_ACTIVATE, WA_ACTIVE, 0);
                    if (useCtrl) {
                        g_spoof_ctrl = TRUE;
                        PostMessageW(cwp->hwnd, WM_KEYDOWN, VK_CONTROL, MakeKeyLParam(VK_CONTROL, FALSE));
                    }
                    PostMessageW(cwp->hwnd, WM_KEYDOWN, vk, MakeKeyLParam(vk, FALSE));
                    PostMessageW(cwp->hwnd, WM_KEYUP,   vk, MakeKeyLParam(vk, TRUE));
                    if (useCtrl) {
                        PostMessageW(cwp->hwnd, WM_KEYUP, VK_CONTROL, MakeKeyLParam(VK_CONTROL, TRUE));
                        g_spoof_ctrl = FALSE;
                    }
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    break;
                }
                case CMD_SEND_UNICHAR: {
                    WCHAR ch = (WCHAR)(cwp->lParam & 0xFFFF);
                    InstallIatHooks();
                    g_spoof_hwnd = cwp->hwnd;
                    SendMessageW(cwp->hwnd, WM_ACTIVATE, WA_ACTIVE, 0);
                    PostMessageW(cwp->hwnd, WM_CHAR, (WPARAM)ch, 1);
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    break;
                }
                case CMD_FOCUS_SPOOF: {
                    if (cwp->lParam) {
                        InstallIatHooks();
                        g_spoof_hwnd = cwp->hwnd;
                    } else {
                        g_spoof_hwnd = NULL;
                        g_spoof_ctrl = FALSE;
                    }
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)(ULONG_PTR)(g_iat_active ? WCS_ACK_MAGIC : 0));
                    break;
                }
                case CMD_IAT_INSTALL: {
                    InstallIatHooks();
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)(ULONG_PTR)(g_iat_active ? WCS_ACK_MAGIC : 0));
                    break;
                }
                case CMD_IAT_REMOVE: {
                    RemoveIatHooks();
                    SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    break;
                }
                default:
                    break;
            }
        }
    }
    return CallNextHookEx(NULL, nCode, wParam, lParam);
}

BOOL APIENTRY DllMain(HMODULE hModule, DWORD reason, LPVOID lpReserved) {
    (void)lpReserved;
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(hModule);
        EnsureMsgRegistered();
    } else if (reason == DLL_PROCESS_DETACH) {
        if (g_dwm_hwnd && IsWindow(g_dwm_hwnd)) {
            RestoreDwmCloakOff(g_dwm_hwnd);
        }
        if (g_layered_hwnd && IsWindow(g_layered_hwnd)) {
            RestoreInProcessLayered(g_layered_hwnd);
            RemovePropW(g_layered_hwnd, WCS_PROP_ACK);
        }
        RemoveIatHooks();
    }
    return TRUE;
}
