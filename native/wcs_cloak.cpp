// Lightweight Win32 DWM-Cloak & Focus-Spoof Helper DLL for WeChat 4.x
// - Zero STL, zero CRT heap bloat, zero background threads (<100KB RAM)
// - No protocol/packet hooks, no Weixin.dll version-dependent byte offsets
// - Strictly scoped to DWMWA_CLOAK + optional Win32 IAT focus spoofing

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
    CMD_CLOAK_OFF   = 0,
    CMD_CLOAK_ON    = 1,
    CMD_PING        = 2,
    CMD_FOCUS_SPOOF = 3,
    CMD_IAT_INSTALL = 4,
    CMD_IAT_REMOVE  = 5,
};

static UINT      g_ctl_msg    = 0;
static HWND      g_cloak_hwnd = NULL;
static LONG_PTR  g_orig_ex    = 0;
static BOOL      g_has_orig_ex = FALSE;
static HWND      g_spoof_hwnd = NULL;
static DWORD     g_ui_tid     = 0;
static BOOL      g_iat_active = FALSE;

typedef HWND (WINAPI *PFN_GetWnd)(void);
static PFN_GetWnd g_orig_GetForegroundWindow = NULL;
static PFN_GetWnd g_orig_GetActiveWindow     = NULL;
static PFN_GetWnd g_orig_GetFocus            = NULL;

// Track patched IAT slots so we can cleanly restore them on detach/remove
struct IatSlot {
    void** slot;
    void*  orig;
};
static IatSlot g_slots[16];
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

static void EnsureMsgRegistered(void) {
    if (!g_ctl_msg) {
        g_ctl_msg = RegisterWindowMessageW(L"WCS_CLOAK_CTL");
    }
}

static void ApplyInProcessInvisible(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    if (!g_has_orig_ex) {
        g_orig_ex = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        g_has_orig_ex = TRUE;
    }
    SetWindowLongPtrW(hwnd, GWL_EXSTYLE, g_orig_ex | WS_EX_LAYERED);
    SetLayeredWindowAttributes(hwnd, 0, 1, LWA_ALPHA);
    g_cloak_hwnd = hwnd;
}

static void RestoreInProcessVisible(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    if (g_has_orig_ex) {
        if (!(g_orig_ex & WS_EX_LAYERED)) {
            SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA);
        }
        SetWindowLongPtrW(hwnd, GWL_EXSTYLE, g_orig_ex);
        g_has_orig_ex = FALSE;
    }
    if (g_cloak_hwnd == hwnd) g_cloak_hwnd = NULL;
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
                    ApplyInProcessInvisible(cwp->hwnd);
                    LONG_PTR cur = GetWindowLongPtrW(cwp->hwnd, GWL_EXSTYLE);
                    if (cur & WS_EX_LAYERED) {
                        if (cwp->lParam) {
                            InstallIatHooks();
                            g_spoof_hwnd = cwp->hwnd;
                        }
                        SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)WCS_ACK_MAGIC);
                    } else {
                        SetPropW(cwp->hwnd, WCS_PROP_ACK, (HANDLE)(ULONG_PTR)0);
                    }
                    break;
                }
                case CMD_CLOAK_OFF: {
                    RestoreInProcessVisible(cwp->hwnd);
                    g_spoof_hwnd = NULL;
                    RemovePropW(cwp->hwnd, WCS_PROP_ACK);
                    break;
                }
                case CMD_FOCUS_SPOOF: {
                    if (cwp->lParam) {
                        InstallIatHooks();
                        g_spoof_hwnd = cwp->hwnd;
                    } else {
                        g_spoof_hwnd = NULL;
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
        if (g_cloak_hwnd && IsWindow(g_cloak_hwnd)) {
            RestoreInProcessVisible(g_cloak_hwnd);
            RemovePropW(g_cloak_hwnd, WCS_PROP_ACK);
        }
        RemoveIatHooks();
    }
    return TRUE;
}
