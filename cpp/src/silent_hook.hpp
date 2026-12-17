#pragma once

#include "common.hpp"
#include <atomic>
#include <chrono>
#include <mutex>
#include <string>
#include <thread>

namespace wcs {

namespace silent {

constexpr DWORD WCS_ACK_MAGIC = 0x5743534Bu;
constexpr const wchar_t* WCS_PROP_ACK = L"WCS_CLOAK_ACK";

constexpr WPARAM CMD_CLOAK_OFF = 0;
constexpr WPARAM CMD_CLOAK_ON = 1;
constexpr WPARAM CMD_PING = 2;
constexpr WPARAM CMD_FOCUS_SPOOF = 3;
constexpr WPARAM CMD_IAT_INSTALL = 4;
constexpr WPARAM CMD_IAT_REMOVE = 5;
constexpr WPARAM CMD_CLOAK_DWM_ON = 10;
constexpr WPARAM CMD_CLOAK_DWM_OFF = 11;
constexpr WPARAM CMD_CLICK_AT = 12;
constexpr WPARAM CMD_SEND_KEY = 13;
constexpr WPARAM CMD_SEND_UNICHAR = 14;

class CloakController {
public:
    static CloakController& instance() {
        static CloakController inst;
        return inst;
    }

    bool send_ctl(HWND hwnd, WPARAM cmd, LPARAM lparam = 0, UINT timeout_ms = 1200) {
        UINT msg = ctl_msg();
        if (!msg || !hwnd || !IsWindow(hwnd)) return false;
        RemovePropW(hwnd, WCS_PROP_ACK);
        DWORD_PTR res = 0;
        LRESULT ok = SendMessageTimeoutW(
            hwnd, msg, cmd, lparam, SMTO_ABORTIFHUNG, timeout_ms, &res);
        if (!ok) return false;
        HANDLE ack = GetPropW(hwnd, WCS_PROP_ACK);
        return reinterpret_cast<uintptr_t>(ack) == WCS_ACK_MAGIC;
    }

    bool attach(HWND hwnd, const std::string& dll_path_hint = "") {
        if (!hwnd || !IsWindow(hwnd)) return false;
        std::lock_guard<std::mutex> lk(mu_);
        if (dll_failed_) return false;

        std::string path = dll_path_hint;
        if (path.empty()) {
            fs::path p1 = fs::path(utf8_to_wide(exe_dir())) / L"wcs_cloak_x64.dll";
            fs::path p2 = fs::path(utf8_to_wide(exe_dir())) / L".." / L"bin" / L"wcs_cloak_x64.dll";
            if (fs::is_regular_file(p1)) path = wide_to_utf8(p1.wstring());
            else if (fs::is_regular_file(p2)) path = wide_to_utf8(p2.wstring());
        }
        if (path.empty() || !fs::is_regular_file(utf8_to_wide(path))) {
            return false;
        }

        DWORD tid = GetWindowThreadProcessId(hwnd, nullptr);
        if (!tid) return false;

        if (!hmod_) {
            hmod_ = LoadLibraryW(utf8_to_wide(path).c_str());
            if (!hmod_) {
                dll_failed_ = true;
                return false;
            }
        }
        if (!hhk_) {
            auto proc = reinterpret_cast<HOOKPROC>(GetProcAddress(hmod_, "WcsCallWndProc"));
            if (!proc) {
                dll_failed_ = true;
                return false;
            }
            hhk_ = SetWindowsHookExW(WH_CALLWNDPROC, proc, hmod_, tid);
            if (!hhk_) return false;
        }
        return send_ctl(hwnd, CMD_PING);
    }

    void release() {
        std::lock_guard<std::mutex> lk(mu_);
        if (hhk_) {
            UnhookWindowsHookEx(hhk_);
            hhk_ = nullptr;
        }
    }

private:
    CloakController() = default;
    ~CloakController() { release(); }

    UINT ctl_msg() {
        if (ctl_msg_ == 0) {
            ctl_msg_ = RegisterWindowMessageW(L"WCS_CLOAK_CTL");
        }
        return ctl_msg_;
    }

    std::mutex mu_;
    UINT ctl_msg_ = 0;
    HMODULE hmod_ = nullptr;
    HHOOK hhk_ = nullptr;
    bool dll_failed_ = false;
};

struct SilentSession {
    HWND hwnd = nullptr;
    HWND prev_fg = nullptr;
    bool silent_mode = true;
    bool was_visible = true;
    bool was_iconic = false;
    bool used_dwm_cloak = false;
    bool used_layered = false;
    LONG_PTR orig_exstyle = 0;
    std::string tier = "tier4_visible";

    SilentSession(HWND h, bool silent, const std::string& dll_hint = "")
        : hwnd(h), silent_mode(silent) {
        if (!hwnd || !IsWindow(hwnd)) return;
        prev_fg = GetForegroundWindow();
        was_visible = IsWindowVisible(hwnd) != FALSE;
        was_iconic = IsIconic(hwnd) != FALSE;

        if (!silent_mode) {
            wake_normal();
            tier = "tier4_visible";
            return;
        }

        auto& ctl = CloakController::instance();
        if (ctl.attach(hwnd, dll_hint)) {
            if (ctl.send_ctl(hwnd, CMD_CLOAK_DWM_ON)) {
                used_dwm_cloak = true;
                ctl.send_ctl(hwnd, CMD_IAT_INSTALL);
                ctl.send_ctl(hwnd, CMD_FOCUS_SPOOF, 1);
                if (was_iconic || !was_visible) {
                    ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                    if (was_iconic) ShowWindow(hwnd, SW_RESTORE);
                }
                tier = "tier1a_dwm_inproc";
                return;
            }
            if (ctl.send_ctl(hwnd, CMD_CLOAK_ON)) {
                used_dwm_cloak = true;
                if (was_iconic || !was_visible) {
                    ShowWindow(hwnd, SW_RESTORE);
                }
                tier = "tier1_cloak";
                return;
            }
        }

        // Tier 2: WS_EX_LAYERED alpha=0 + WS_EX_TOOLWINDOW
        orig_exstyle = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        SetWindowLongPtrW(hwnd, GWL_EXSTYLE, orig_exstyle | WS_EX_LAYERED | WS_EX_TOOLWINDOW);
        if (SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)) {
            used_layered = true;
            wake_normal();
            tier = "tier2_layered";
            return;
        } else {
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, orig_exstyle);
        }

        // Tier 3: quick restore + auto-restore
        wake_normal();
        tier = "tier3_restore";
    }

    ~SilentSession() {
        restore();
    }

    void restore() {
        if (!hwnd || !IsWindow(hwnd)) return;
        auto& ctl = CloakController::instance();
        if (used_dwm_cloak) {
            ctl.send_ctl(hwnd, CMD_FOCUS_SPOOF, 0);
            ctl.send_ctl(hwnd, CMD_IAT_REMOVE);
            ctl.send_ctl(hwnd, CMD_CLOAK_DWM_OFF);
            ctl.send_ctl(hwnd, CMD_CLOAK_OFF);
            used_dwm_cloak = false;
        }
        if (used_layered) {
            SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA);
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, orig_exstyle);
            used_layered = false;
        }
        if (silent_mode) {
            if (!was_visible) {
                ShowWindow(hwnd, SW_HIDE);
            } else if (was_iconic) {
                ShowWindow(hwnd, SW_MINIMIZE);
            }
            if (prev_fg && IsWindow(prev_fg) && prev_fg != hwnd) {
                SetForegroundWindow(prev_fg);
            }
        }
    }

private:
    void wake_normal() {
        if (was_iconic || !was_visible) {
            ShowWindow(hwnd, SW_RESTORE);
            std::this_thread::sleep_for(std::chrono::milliseconds(150));
        }
        DWORD cur_tid = GetCurrentThreadId();
        DWORD fg_tid = prev_fg ? GetWindowThreadProcessId(prev_fg, nullptr) : 0;
        if (fg_tid && fg_tid != cur_tid) AttachThreadInput(cur_tid, fg_tid, TRUE);
        SetForegroundWindow(hwnd);
        BringWindowToTop(hwnd);
        if (fg_tid && fg_tid != cur_tid) AttachThreadInput(cur_tid, fg_tid, FALSE);
        std::this_thread::sleep_for(std::chrono::milliseconds(80));
    }
};

} // namespace silent
} // namespace wcs
