#pragma once

#include "common.hpp"
#include "silent_hook.hpp"
#include "wx_crypto_db.hpp"

#include <UIAutomation.h>
#include <comdef.h>
#include <gdiplus.h>
#include <objbase.h>
#include <shlobj.h>
#include <tlhelp32.h>
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "oleaut32.lib")
#pragma comment(lib, "gdiplus.lib")
#pragma comment(lib, "user32.lib")
#pragma comment(lib, "gdi32.lib")

namespace wcs {

namespace uia {

struct WeChatWindow {
    HWND hwnd = nullptr;
    DWORD pid = 0;
    std::string class_name;
    std::string title;
    bool visible = false;
    bool minimized = false;
};

inline std::string get_window_class(HWND hwnd) {
    wchar_t buf[256]{};
    int n = GetClassNameW(hwnd, buf, 255);
    return n > 0 ? wide_to_utf8(std::wstring(buf, n)) : "";
}

inline std::string get_window_title(HWND hwnd) {
    wchar_t buf[512]{};
    int n = GetWindowTextW(hwnd, buf, 511);
    return n > 0 ? wide_to_utf8(std::wstring(buf, n)) : "";
}

inline std::vector<WeChatWindow> find_wechat_windows() {
    std::vector<DWORD> pids = wxdb::find_weixin_pids();
    std::vector<WeChatWindow> out;
    if (pids.empty()) return out;

    struct Ctx {
        const std::vector<DWORD>* pids;
        std::vector<WeChatWindow>* out;
    } ctx{&pids, &out};

    EnumWindows([](HWND hwnd, LPARAM lp) -> BOOL {
        auto* c = reinterpret_cast<Ctx*>(lp);
        DWORD pid = 0;
        GetWindowThreadProcessId(hwnd, &pid);
        if (std::find(c->pids->begin(), c->pids->end(), pid) == c->pids->end()) return TRUE;

        std::string cls = get_window_class(hwnd);
        if (cls.find("mmui::MainWindow") != std::string::npos ||
            cls.find("Qt51514QWindowIcon") != std::string::npos ||
            cls.find("WeChatMainWndForPC") != std::string::npos) {
            RECT rc{};
            GetWindowRect(hwnd, &rc);
            int w = rc.right - rc.left;
            int h = rc.bottom - rc.top;
            // Filter out tiny helper/tooltip windows
            if (w >= 300 && h >= 300 || IsIconic(hwnd) || !IsWindowVisible(hwnd)) {
                std::string title = get_window_title(hwnd);
                if (cls.find("mmui::MainWindow") != std::string::npos ||
                    title == "微信" || title == "WeChat" || title == "Weixin" || w >= 500) {
                    WeChatWindow winfo;
                    winfo.hwnd = hwnd;
                    winfo.pid = pid;
                    winfo.class_name = cls;
                    winfo.title = title;
                    winfo.visible = IsWindowVisible(hwnd) != FALSE;
                    winfo.minimized = IsIconic(hwnd) != FALSE;
                    c->out->push_back(std::move(winfo));
                }
            }
        }
        return TRUE;
    }, reinterpret_cast<LPARAM>(&ctx));

    return out;
}

// ---------------------------------------------------------------------------
// COM / IUIAutomation Helpers
// ---------------------------------------------------------------------------

struct ComScope {
    HRESULT hr;
    ComScope() { hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED); }
    ~ComScope() {
        if (SUCCEEDED(hr)) CoUninitialize();
    }
};

template <typename T>
struct ComPtr {
    T* ptr = nullptr;
    ComPtr() = default;
    explicit ComPtr(T* p) : ptr(p) {}
    ~ComPtr() { reset(); }
    ComPtr(const ComPtr&) = delete;
    ComPtr& operator=(const ComPtr&) = delete;
    ComPtr(ComPtr&& o) noexcept : ptr(o.ptr) { o.ptr = nullptr; }
    ComPtr& operator=(ComPtr&& o) noexcept {
        if (this != &o) { reset(); ptr = o.ptr; o.ptr = nullptr; }
        return *this;
    }
    void reset(T* p = nullptr) {
        if (ptr) ptr->Release();
        ptr = p;
    }
    T** put() { reset(); return &ptr; }
    T* operator->() const { return ptr; }
    explicit operator bool() const { return ptr != nullptr; }
};

inline std::string bstr_to_utf8(BSTR b) {
    if (!b) return "";
    return wide_to_utf8(std::wstring(b, SysStringLen(b)));
}

inline std::string elem_name(IUIAutomationElement* el) {
    if (!el) return "";
    BSTR b = nullptr;
    if (SUCCEEDED(el->get_CurrentName(&b)) && b) {
        std::string s = bstr_to_utf8(b);
        SysFreeString(b);
        return s;
    }
    return "";
}

inline std::string elem_aid(IUIAutomationElement* el) {
    if (!el) return "";
    BSTR b = nullptr;
    if (SUCCEEDED(el->get_CurrentAutomationId(&b)) && b) {
        std::string s = bstr_to_utf8(b);
        SysFreeString(b);
        return s;
    }
    return "";
}

inline std::string elem_class(IUIAutomationElement* el) {
    if (!el) return "";
    BSTR b = nullptr;
    if (SUCCEEDED(el->get_CurrentClassName(&b)) && b) {
        std::string s = bstr_to_utf8(b);
        SysFreeString(b);
        return s;
    }
    return "";
}

inline ComPtr<IUIAutomationElement> find_first_by_aid(
    IUIAutomation* uia, IUIAutomationElement* root, const std::string& aid,
    TreeScope scope = TreeScope_Descendants) {
    if (!uia || !root) return {};
    std::wstring waid = utf8_to_wide(aid);
    VARIANT var;
    VariantInit(&var);
    var.vt = VT_BSTR;
    var.bstrVal = SysAllocString(waid.c_str());
    ComPtr<IUIAutomationCondition> cond;
    uia->CreatePropertyCondition(UIA_AutomationIdPropertyId, var, cond.put());
    VariantClear(&var);
    if (!cond) return {};
    ComPtr<IUIAutomationElement> found;
    root->FindFirst(scope, cond.ptr, found.put());
    return found;
}

inline std::vector<ComPtr<IUIAutomationElement>> find_all_children(
    IUIAutomation* uia, IUIAutomationElement* root, TreeScope scope = TreeScope_Children) {
    std::vector<ComPtr<IUIAutomationElement>> out;
    if (!uia || !root) return out;
    ComPtr<IUIAutomationCondition> cond;
    uia->CreateTrueCondition(cond.put());
    if (!cond) return out;
    ComPtr<IUIAutomationElementArray> arr;
    if (FAILED(root->FindAll(scope, cond.ptr, arr.put())) || !arr) return out;
    int len = 0;
    arr->get_Length(&len);
    out.reserve(len);
    for (int i = 0; i < len; ++i) {
        ComPtr<IUIAutomationElement> el;
        if (SUCCEEDED(arr->GetElement(i, el.put())) && el) {
            out.push_back(std::move(el));
        }
    }
    return out;
}

inline bool has_mmui_tree(IUIAutomation* uia, HWND hwnd) {
    ComPtr<IUIAutomationElement> root;
    if (FAILED(uia->ElementFromHandle(hwnd, root.put())) || !root) return false;
    auto children = find_all_children(uia, root.ptr, TreeScope_Descendants);
    for (auto& ch : children) {
        std::string cls = elem_class(ch.ptr);
        std::string aid = elem_aid(ch.ptr);
        if (cls.find("mmui::") != std::string::npos || !aid.empty()) {
            return true;
        }
    }
    return false;
}

// ---------------------------------------------------------------------------
// qt.accessibility.core Gate Activator (Weixin.dll)
// ---------------------------------------------------------------------------

struct PeSec {
    uint32_t rva;
    uint32_t vsize;
    uint32_t raw_size;
    uint32_t raw_ptr;
    uint32_t chars;
};

inline std::vector<PeSec> parse_pe_sections(const uint8_t* data, size_t len) {
    std::vector<PeSec> secs;
    if (len < 0x100) return secs;
    uint32_t pe_off = wxdb::read_le32(data + 0x3C);
    if (pe_off + 24 >= len || std::memcmp(data + pe_off, "PE\0\0", 4) != 0) return secs;
    uint16_t count = static_cast<uint16_t>(data[pe_off + 6] | (data[pe_off + 7] << 8));
    uint16_t opt_sz = static_cast<uint16_t>(data[pe_off + 20] | (data[pe_off + 21] << 8));
    size_t sec_off = pe_off + 24 + opt_sz;
    for (uint16_t i = 0; i < count; ++i) {
        size_t off = sec_off + i * 40;
        if (off + 40 > len) break;
        PeSec s;
        s.vsize = wxdb::read_le32(data + off + 8);
        s.rva = wxdb::read_le32(data + off + 12);
        s.raw_size = wxdb::read_le32(data + off + 16);
        s.raw_ptr = wxdb::read_le32(data + off + 20);
        s.chars = wxdb::read_le32(data + off + 36);
        secs.push_back(s);
    }
    return secs;
}

inline std::vector<uint32_t> scan_gate_candidates(const std::string& dll_path) {
    std::string raw_str = read_file_bytes(dll_path);
    if (raw_str.size() < 4096) return {};
    const auto* data = reinterpret_cast<const uint8_t*>(raw_str.data());
    size_t n = raw_str.size();
    auto secs = parse_pe_sections(data, n);
    if (secs.empty()) return {};

    auto offset_to_rva = [&](size_t off) -> int64_t {
        for (const auto& s : secs) {
            if (off >= s.raw_ptr && off < size_t(s.raw_ptr) + s.raw_size) {
                return static_cast<int64_t>(s.rva + (off - s.raw_ptr));
            }
        }
        return -1;
    };
    auto sec_for_rva = [&](uint32_t rva) -> const PeSec* {
        for (const auto& s : secs) {
            uint32_t sz = std::max(s.vsize, s.raw_size);
            if (rva >= s.rva && rva < s.rva + sz) return &s;
        }
        return nullptr;
    };

    // Find "qt.accessibility.core"
    const char* needle = "qt.accessibility.core";
    const size_t nlen = 21;
    std::vector<uint32_t> core_xrefs;
    const uint8_t* found_str = std::search(data, data + n, needle, needle + nlen);
    if (found_str != data + n) {
        int64_t core_rva = offset_to_rva(static_cast<size_t>(found_str - data));
        if (core_rva >= 0) {
            for (const auto& s : secs) {
                if (!(s.chars & IMAGE_SCN_MEM_EXECUTE)) continue;
                size_t start = s.raw_ptr;
                size_t end = std::min(n, size_t(s.raw_ptr) + s.raw_size);
                for (size_t i = start; i + 8 < end; ++i) {
                    if (data[i] >= 0x40 && data[i] <= 0x4F && data[i + 1] == 0x8D && (data[i + 2] & 0xC7) == 0x05) {
                        int32_t disp = static_cast<int32_t>(wxdb::read_le32(data + i + 3));
                        int64_t insn_rva = static_cast<int64_t>(s.rva) + static_cast<int64_t>(i - start);
                        if (insn_rva + 7 + disp == core_rva) core_xrefs.push_back(static_cast<uint32_t>(insn_rva));
                    }
                    if (data[i] == 0x8D && (data[i + 1] & 0xC7) == 0x05) {
                        int32_t disp = static_cast<int32_t>(wxdb::read_le32(data + i + 2));
                        int64_t insn_rva = static_cast<int64_t>(s.rva) + static_cast<int64_t>(i - start);
                        if (insn_rva + 6 + disp == core_rva) core_xrefs.push_back(static_cast<uint32_t>(insn_rva));
                    }
                }
            }
        }
    }

    // Match 48 85 C9 0F 84 ?? ?? ?? ?? 80 3D <disp32> 00 0F 84
    struct Cand { uint32_t dist; uint32_t rva; };
    std::vector<Cand> cands;
    for (const auto& s : secs) {
        if (!(s.chars & IMAGE_SCN_MEM_EXECUTE)) continue;
        size_t start = s.raw_ptr;
        size_t end = std::min(n, size_t(s.raw_ptr) + s.raw_size);
        for (size_t i = start; i + 17 <= end; ++i) {
            if (data[i] == 0x48 && data[i + 1] == 0x85 && data[i + 2] == 0xC9 &&
                data[i + 3] == 0x0F && data[i + 4] == 0x84 &&
                data[i + 9] == 0x80 && data[i + 10] == 0x3D &&
                data[i + 15] == 0x00 && data[i + 16] == 0x0F && data[i + 17] == 0x84) {
                int64_t match_rva = offset_to_rva(i);
                int64_t cmp_rva = offset_to_rva(i + 9);
                if (match_rva < 0 || cmp_rva < 0) continue;
                int32_t disp = static_cast<int32_t>(wxdb::read_le32(data + i + 11));
                uint32_t target_rva = static_cast<uint32_t>(cmp_rva + 7 + disp);
                const PeSec* tsec = sec_for_rva(target_rva);
                if (!tsec || !(tsec->chars & IMAGE_SCN_MEM_WRITE)) continue;
                uint32_t dist = 0x7FFFFFFFu;
                for (uint32_t xr : core_xrefs) {
                    uint32_t d = (xr > match_rva) ? (xr - static_cast<uint32_t>(match_rva)) : (static_cast<uint32_t>(match_rva) - xr);
                    if (d < dist) dist = d;
                }
                cands.push_back({dist, target_rva});
            }
        }
    }
    std::sort(cands.begin(), cands.end(), [](const Cand& a, const Cand& b) { return a.dist < b.dist; });
    std::vector<uint32_t> out;
    for (const auto& c : cands) {
        if (std::find(out.begin(), out.end(), c.rva) == out.end()) out.push_back(c.rva);
    }
    return out;
}

inline bool ensure_accessibility_gate(IUIAutomation* uia, DWORD pid, HWND hwnd,
                                      const std::string& data_dir, std::string* note = nullptr) {
    if (has_mmui_tree(uia, hwnd)) {
        if (note) *note = "mmui tree already active";
        return true;
    }

    uintptr_t base = 0;
    DWORD mod_size = 0;
    std::string dll_path;
    if (!wxdb::find_weixin_module(pid, base, mod_size, dll_path)) {
        if (note) *note = "Weixin.dll not found";
        return false;
    }

    std::string cache_path = wide_to_utf8(fs::path(utf8_to_wide(data_dir)) / L"gate_cache.json");
    std::vector<uint32_t> rvas;
    std::error_code ec;
    auto fsize = fs::file_size(utf8_to_wide(dll_path), ec);
    std::string id = dll_path + "|" + std::to_string(fsize);

    json cache = json::object();
    std::string raw_cache = read_file_bytes(cache_path);
    if (!raw_cache.empty()) {
        try { cache = json::parse(raw_cache); } catch (...) {}
    }
    if (cache.contains(id) && cache[id].is_array()) {
        for (const auto& v : cache[id]) {
            if (v.is_number_unsigned()) rvas.push_back(v.get<uint32_t>());
        }
    }
    if (rvas.empty()) {
        rvas = scan_gate_candidates(dll_path);
        cache[id] = rvas;
        write_file_atomic(cache_path, cache.dump());
    }

    HANDLE hProc = OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, FALSE, pid);
    if (!hProc) {
        if (note) *note = "OpenProcess(VM_WRITE) failed";
        return false;
    }

    bool ok = false;
    for (uint32_t rva : rvas) {
        uintptr_t addr = base + rva;
        uint8_t orig = 0;
        SIZE_T rw = 0;
        if (!ReadProcessMemory(hProc, reinterpret_cast<LPCVOID>(addr), &orig, 1, &rw) || rw != 1) continue;
        uint8_t one = 1;
        if (!WriteProcessMemory(hProc, reinterpret_cast<LPVOID>(addr), &one, 1, &rw) || rw != 1) continue;
        std::this_thread::sleep_for(std::chrono::milliseconds(150));
        if (has_mmui_tree(uia, hwnd)) {
            ok = true;
            if (note) *note = "Gate activated at RVA 0x" + wxdb::bytes_to_hex(reinterpret_cast<uint8_t*>(&rva), 4);
            break;
        }
        WriteProcessMemory(hProc, reinterpret_cast<LPVOID>(addr), &orig, 1, &rw);
    }
    CloseHandle(hProc);
    if (!ok && note) *note = "Failed to materialize mmui tree";
    return ok;
}

// ---------------------------------------------------------------------------
// Clipboard & Input Helpers
// ---------------------------------------------------------------------------

inline bool set_clipboard_text(const std::string& utf8) {
    std::wstring w = utf8_to_wide(utf8);
    if (!OpenClipboard(nullptr)) {
        std::this_thread::sleep_for(std::chrono::milliseconds(30));
        if (!OpenClipboard(nullptr)) return false;
    }
    EmptyClipboard();
    size_t bytes = (w.size() + 1) * sizeof(wchar_t);
    HGLOBAL hMem = GlobalAlloc(GMEM_MOVEABLE, bytes);
    if (!hMem) { CloseClipboard(); return false; }
    void* p = GlobalLock(hMem);
    std::memcpy(p, w.c_str(), bytes);
    GlobalUnlock(hMem);
    SetClipboardData(CF_UNICODETEXT, hMem);
    CloseClipboard();
    return true;
}

inline bool set_clipboard_file(const std::string& file_path) {
    std::wstring w = utf8_to_wide(file_path);
    if (!OpenClipboard(nullptr)) {
        std::this_thread::sleep_for(std::chrono::milliseconds(30));
        if (!OpenClipboard(nullptr)) return false;
    }
    EmptyClipboard();
    size_t bytes = sizeof(DROPFILES) + (w.size() + 2) * sizeof(wchar_t);
    HGLOBAL hMem = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, bytes);
    if (!hMem) { CloseClipboard(); return false; }
    auto* df = static_cast<DROPFILES*>(GlobalLock(hMem));
    df->pFiles = sizeof(DROPFILES);
    df->fWide = TRUE;
    wchar_t* dst = reinterpret_cast<wchar_t*>(reinterpret_cast<uint8_t*>(df) + sizeof(DROPFILES));
    std::memcpy(dst, w.c_str(), (w.size() + 1) * sizeof(wchar_t));
    GlobalUnlock(hMem);
    SetClipboardData(CF_HDROP, hMem);
    CloseClipboard();
    return true;
}

inline void send_key_combo(WORD mod_vk, WORD vk) {
    INPUT inputs[4]{};
    int n = 0;
    if (mod_vk) {
        inputs[n].type = INPUT_KEYBOARD;
        inputs[n].ki.wVk = mod_vk;
        ++n;
    }
    inputs[n].type = INPUT_KEYBOARD;
    inputs[n].ki.wVk = vk;
    ++n;
    inputs[n].type = INPUT_KEYBOARD;
    inputs[n].ki.wVk = vk;
    inputs[n].ki.dwFlags = KEYEVENTF_KEYUP;
    ++n;
    if (mod_vk) {
        inputs[n].type = INPUT_KEYBOARD;
        inputs[n].ki.wVk = mod_vk;
        inputs[n].ki.dwFlags = KEYEVENTF_KEYUP;
        ++n;
    }
    SendInput(n, inputs, sizeof(INPUT));
}

inline void click_element_center(IUIAutomationElement* el) {
    if (!el) return;
    RECT rc{};
    if (SUCCEEDED(el->get_CurrentBoundingRectangle(&rc)) && rc.right > rc.left && rc.bottom > rc.top) {
        int x = (rc.left + rc.right) / 2;
        int y = (rc.top + rc.bottom) / 2;
        int sx = GetSystemMetrics(SM_CXSCREEN);
        int sy = GetSystemMetrics(SM_CYSCREEN);
        if (sx > 0 && sy > 0) {
            INPUT inp[3]{};
            inp[0].type = INPUT_MOUSE;
            inp[0].mi.dx = (x * 65535) / sx;
            inp[0].mi.dy = (y * 65535) / sy;
            inp[0].mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE;
            inp[1].type = INPUT_MOUSE;
            inp[1].mi.dwFlags = MOUSEEVENTF_LEFTDOWN;
            inp[2].type = INPUT_MOUSE;
            inp[2].mi.dwFlags = MOUSEEVENTF_LEFTUP;
            SendInput(3, inp, sizeof(INPUT));
            return;
        }
    }
    ComPtr<IUIAutomationInvokePattern> inv;
    if (SUCCEEDED(el->GetCurrentPattern(UIA_InvokePatternId, reinterpret_cast<IUnknown**>(inv.put()))) && inv) {
        inv->Invoke();
    }
}

// ---------------------------------------------------------------------------
// GDI+ Window Capture (PrintWindow -> PNG)
// ---------------------------------------------------------------------------

inline int get_png_encoder_clsid(CLSID* pClsid) {
    UINT num = 0, size = 0;
    Gdiplus::GetImageEncodersSize(&num, &size);
    if (size == 0) return -1;
    std::vector<uint8_t> buf(size);
    auto* pInfo = reinterpret_cast<Gdiplus::ImageCodecInfo*>(buf.data());
    Gdiplus::GetImageEncoders(num, size, pInfo);
    for (UINT j = 0; j < num; ++j) {
        if (wcscmp(pInfo[j].MimeType, L"image/png") == 0) {
            *pClsid = pInfo[j].Clsid;
            return static_cast<int>(j);
        }
    }
    return -1;
}

inline bool capture_window_png(HWND hwnd, const std::string& out_path) {
    if (!hwnd || !IsWindow(hwnd)) return false;
    RECT rc{};
    if (!GetWindowRect(hwnd, &rc)) return false;
    int w = rc.right - rc.left;
    int h = rc.bottom - rc.top;
    if (w <= 0 || h <= 0) return false;

    std::error_code ec;
    fs::create_directories(fs::path(utf8_to_wide(out_path)).parent_path(), ec);

    HDC hdcScreen = GetDC(nullptr);
    HDC hdcMem = CreateCompatibleDC(hdcScreen);
    HBITMAP hBmp = CreateCompatibleBitmap(hdcScreen, w, h);
    HGDIOBJ hOld = SelectObject(hdcMem, hBmp);
    PrintWindow(hwnd, hdcMem, 2 /* PW_RENDERFULLCONTENT */);

    Gdiplus::Bitmap bmp(hBmp, nullptr);
    CLSID pngClsid{};
    bool saved = false;
    if (get_png_encoder_clsid(&pngClsid) >= 0) {
        saved = (bmp.Save(utf8_to_wide(out_path).c_str(), &pngClsid, nullptr) == Gdiplus::Ok);
    }

    SelectObject(hdcMem, hOld);
    DeleteObject(hBmp);
    DeleteDC(hdcMem);
    ReleaseDC(nullptr, hdcScreen);
    return saved;
}

// ---------------------------------------------------------------------------
// High-level Sender Engine
// ---------------------------------------------------------------------------

struct SendResult {
    bool ok = false;
    std::string error;
    std::string detail;
};

class WeChatSender {
public:
    explicit WeChatSender(std::string data_dir) : data_dir_(std::move(data_dir)) {}

    SendResult send_one(HWND hwnd, DWORD pid, const std::string& target,
                        const std::string& kind, const std::string& text,
                        const std::string& media_path, bool media_first,
                        bool silent_mode, const std::string& shot_path = "") {
        SendResult res;
        if (!hwnd || !IsWindow(hwnd)) {
            res.error = "WeChat window handle invalid";
            return res;
        }

        ComScope com;
        ComPtr<IUIAutomation> uia;
        if (FAILED(CoCreateInstance(CLSID_CUIAutomation, nullptr, CLSCTX_INPROC_SERVER,
                                    IID_IUIAutomation, reinterpret_cast<void**>(uia.put()))) || !uia) {
            res.error = "CoCreateInstance(IUIAutomation) failed";
            return res;
        }

        // Multi-tier silent window controller (Tier 1a DWM Cloak Hook -> Tier 2 Layered -> Tier 3 Restore)
        silent::SilentSession silent_sess(hwnd, silent_mode);

        std::string gate_note;
        if (!ensure_accessibility_gate(uia.ptr, pid, hwnd, data_dir_, &gate_note)) {
            res.error = "Accessibility tree unavailable: " + gate_note;
            return res;
        }

        ComPtr<IUIAutomationElement> root;
        if (FAILED(uia->ElementFromHandle(hwnd, root.put())) || !root) {
            res.error = "ElementFromHandle failed";
            return res;
        }

        // 1. Open target chat (fast-path #session_list, then Ctrl+F native search)
        std::string open_err;
        if (!open_chat(uia.ptr, root.ptr, target, kind, &open_err)) {
            if (!shot_path.empty()) capture_window_png(hwnd, shot_path);
            res.error = "打开会话失败: " + open_err;
            return res;
        }

        // 2. Focus chat input & send media / text
        auto focus_input = [&]() -> ComPtr<IUIAutomationElement> {
            auto inp = find_first_by_aid(uia.ptr, root.ptr, "chat_input_field");
            if (inp) {
                inp->SetFocus();
                click_element_center(inp.ptr);
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
            return inp;
        };

        auto get_elem_value = [](IUIAutomationElement* el) -> std::string {
            if (!el) return "";
            ComPtr<IUIAutomationValuePattern> vp;
            if (SUCCEEDED(el->GetCurrentPattern(UIA_ValuePatternId, reinterpret_cast<IUnknown**>(vp.put()))) && vp) {
                BSTR b = nullptr;
                if (SUCCEEDED(vp->get_CurrentValue(&b)) && b) {
                    std::string s = bstr_to_utf8(b);
                    SysFreeString(b);
                    return s;
                }
            }
            return "";
        };

        auto do_media = [&]() -> bool {
            if (media_path.empty()) return true;
            if (!fs::exists(utf8_to_wide(media_path))) {
                res.error = "Media file not found: " + media_path;
                return false;
            }
            if (!focus_input()) {
                res.error = "未找到聊天输入框 (chat_input_field)";
                return false;
            }
            if (!set_clipboard_file(media_path)) {
                res.error = "Failed setting clipboard file";
                return false;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(60));
            send_key_combo(VK_CONTROL, 'V');
            std::this_thread::sleep_for(std::chrono::milliseconds(400));
            send_key_combo(0, VK_RETURN);
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
            return true;
        };

        auto do_text = [&]() -> bool {
            if (trim(text).empty()) return true;
            auto inp = focus_input();
            if (!inp) {
                res.error = "未找到聊天输入框 (chat_input_field)";
                return false;
            }
            if (!set_clipboard_text(text)) {
                res.error = "Failed setting clipboard text";
                return false;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(60));
            send_key_combo(VK_CONTROL, 'V');
            std::this_thread::sleep_for(std::chrono::milliseconds(180));

            // Retry once if ValuePattern shows empty
            if (trim(get_elem_value(inp.ptr)).empty()) {
                inp->SetFocus();
                click_element_center(inp.ptr);
                std::this_thread::sleep_for(std::chrono::milliseconds(80));
                set_clipboard_text(text);
                send_key_combo(VK_CONTROL, 'V');
                std::this_thread::sleep_for(std::chrono::milliseconds(180));
            }

            send_key_combo(0, VK_RETURN);
            std::this_thread::sleep_for(std::chrono::milliseconds(200));

            // If still not cleared, try clicking send button
            if (!trim(get_elem_value(inp.ptr)).empty()) {
                auto sbtn = find_first_by_aid(uia.ptr, root.ptr, "send_btn");
                if (sbtn) {
                    click_element_center(sbtn.ptr);
                    std::this_thread::sleep_for(std::chrono::milliseconds(200));
                }
            }
            return true;
        };

        bool send_ok = true;
        if (media_first) {
            send_ok = do_media() && do_text();
        } else {
            send_ok = do_text() && do_media();
        }

        if (!shot_path.empty()) capture_window_png(hwnd, shot_path);

        res.ok = send_ok;
        res.detail = gate_note + " | " + silent_sess.tier;
        return res;
    }

private:
    bool open_chat(IUIAutomation* uia, IUIAutomationElement* root,
                   const std::string& target, const std::string& kind,
                   std::string* err) {
        // Fast-path: check visible #session_list
        auto slist = find_first_by_aid(uia, root, "session_list");
        if (slist) {
            auto items = find_all_children(uia, slist.ptr, TreeScope_Children);
            for (auto& it : items) {
                std::string nm = trim(elem_name(it.ptr));
                if (nm == target || (!nm.empty() && nm.find(target) == 0 && nm.size() <= target.size() + 6)) {
                    click_element_center(it.ptr);
                    std::this_thread::sleep_for(std::chrono::milliseconds(150));
                    return true;
                }
            }
        }

        // Native Search: Ctrl+F -> Ctrl+V -> pick best result
        auto search_box = find_first_by_aid(uia, root, "search_input");
        if (search_box) {
            click_element_center(search_box.ptr);
        } else {
            send_key_combo(VK_CONTROL, 'F');
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(150));
        send_key_combo(VK_CONTROL, 'A');
        std::this_thread::sleep_for(std::chrono::milliseconds(40));
        if (!set_clipboard_text(target)) {
            if (err) *err = "clipboard_failed";
            return false;
        }
        send_key_combo(VK_CONTROL, 'V');

        // Poll up to 2.5s for #search_list
        for (int attempt = 0; attempt < 25; ++attempt) {
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
            auto sr = find_first_by_aid(uia, root, "search_list");
            if (!sr) continue;
            auto items = find_all_children(uia, sr.ptr, TreeScope_Children);
            IUIAutomationElement* best = nullptr;
            int best_score = -1;
            for (auto& it : items) {
                std::string nm = trim(elem_name(it.ptr));
                std::string aid = elem_aid(it.ptr);
                if (nm.empty() || aid.find("header") != std::string::npos) continue;
                int score = 0;
                if (nm == target) score = 100;
                else if (nm.find(target) == 0) score = 70;
                else if (nm.find(target) != std::string::npos) score = 40;
                if (score > 0 && !kind.empty()) {
                    if (kind == "group" && aid.find("chatroom") != std::string::npos) score += 15;
                }
                if (score > best_score) {
                    best_score = score;
                    best = it.ptr;
                }
            }
            if (best) {
                click_element_center(best);
                std::this_thread::sleep_for(std::chrono::milliseconds(200));
                return true;
            }
        }

        // Fallback: press Escape so search box doesn't stay stuck
        send_key_combo(0, VK_ESCAPE);
        if (err) *err = "search_timeout";
        return false;
    }

    std::string data_dir_;
};

} // namespace uia
} // namespace wcs
