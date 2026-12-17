#include "common.hpp"
#include "http_server.hpp"
#include "../third_party/webview2/build/native/include/WebView2.h"

#include <dwmapi.h>
#include <gdiplus.h>
#include <objbase.h>
#include <shellapi.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <wrl.h>
#include <atomic>
#include <cstdio>
#include <map>
#include <string>
#include <vector>

#pragma comment(lib, "user32.lib")
#pragma comment(lib, "gdi32.lib")
#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "shell32.lib")
#pragma comment(lib, "advapi32.lib")
#pragma comment(lib, "dwmapi.lib")

#ifndef DWMWA_USE_IMMERSIVE_DARK_MODE
#define DWMWA_USE_IMMERSIVE_DARK_MODE 20
#endif
#ifndef DWMWA_WINDOW_CORNER_PREFERENCE
#define DWMWA_WINDOW_CORNER_PREFERENCE 33
#endif
#ifndef DWMWA_SYSTEMBACKDROP_TYPE
#define DWMWA_SYSTEMBACKDROP_TYPE 38
#endif

constexpr UINT WM_TRAYICON = WM_APP + 101;
constexpr UINT ID_TRAY_SHOW = 2001;
constexpr UINT ID_TRAY_SETTINGS = 2002;
constexpr UINT ID_TRAY_MANUAL = 2003;
constexpr UINT ID_TRAY_EXIT = 2004;

using namespace Microsoft::WRL;

namespace {

struct WebPane {
    HWND hwnd = nullptr;
    ICoreWebView2Controller* ctrl = nullptr;
    ICoreWebView2* webview = nullptr;
};

WebPane g_main;
WebPane g_settings;
WebPane g_manual;

ICoreWebView2Environment* g_env = nullptr;
HINSTANCE g_hInst = nullptr;
std::string g_base_url;
std::string g_init_script;
std::string g_data_dir;

HICON g_app_icon = nullptr;
NOTIFYICONDATAW g_nid{};
bool g_force_exit = false;

void apply_dwm_effects(HWND hwnd) {
    BOOL dark = TRUE;
    DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, &dark, sizeof(dark));
    int corner = 2; // DWMWCP_ROUND
    DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, &corner, sizeof(corner));
    int backdrop = 2; // DWMSBT_MAINWINDOW (Mica)
    DwmSetWindowAttribute(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, &backdrop, sizeof(backdrop));
}

void init_tray_icon(HWND hwnd) {
    g_nid.cbSize = sizeof(g_nid);
    g_nid.hWnd = hwnd;
    g_nid.uID = 101;
    g_nid.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
    g_nid.uCallbackMessage = WM_TRAYICON;
    g_nid.hIcon = g_app_icon;
    wcscpy_s(g_nid.szTip, L"微信群发助手 3.0.0-beta");
    Shell_NotifyIconW(NIM_ADD, &g_nid);
}

void remove_tray_icon() {
    if (g_nid.hWnd) {
        Shell_NotifyIconW(NIM_DELETE, &g_nid);
        g_nid.hWnd = nullptr;
    }
}

void show_main_window() {
    if (!g_main.hwnd) return;
    ShowWindow(g_main.hwnd, SW_SHOW);
    if (IsIconic(g_main.hwnd)) ShowWindow(g_main.hwnd, SW_RESTORE);
    SetForegroundWindow(g_main.hwnd);
}

WebPane* pane_for_hwnd(HWND hwnd) {
    if (hwnd == g_main.hwnd) return &g_main;
    if (hwnd == g_settings.hwnd) return &g_settings;
    if (hwnd == g_manual.hwnd) return &g_manual;
    return nullptr;
}

std::string pick_directory_dialog(HWND owner) {
    std::string result;
    IFileOpenDialog* pfd = nullptr;
    if (SUCCEEDED(CoCreateInstance(CLSID_FileOpenDialog, nullptr, CLSCTX_INPROC_SERVER,
                                   IID_PPV_ARGS(&pfd))) && pfd) {
        DWORD opts = 0;
        pfd->GetOptions(&opts);
        pfd->SetOptions(opts | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST);
        pfd->SetTitle(L"选择微信文件目录");
        if (SUCCEEDED(pfd->Show(owner))) {
            IShellItem* psi = nullptr;
            if (SUCCEEDED(pfd->GetResult(&psi)) && psi) {
                PWSTR path = nullptr;
                if (SUCCEEDED(psi->GetDisplayName(SIGDN_FILESYSPATH, &path)) && path) {
                    result = wcs::wide_to_utf8(path);
                    CoTaskMemFree(path);
                }
                psi->Release();
            }
        }
        pfd->Release();
    }
    return result;
}

std::vector<std::string> pick_files_dialog(HWND owner) {
    std::vector<std::string> out;
    IFileOpenDialog* pfd = nullptr;
    if (SUCCEEDED(CoCreateInstance(CLSID_FileOpenDialog, nullptr, CLSCTX_INPROC_SERVER,
                                   IID_PPV_ARGS(&pfd))) && pfd) {
        DWORD opts = 0;
        pfd->GetOptions(&opts);
        pfd->SetOptions(opts | FOS_ALLOWMULTISELECT | FOS_FORCEFILESYSTEM | FOS_FILEMUSTEXIST);
        pfd->SetTitle(L"选择要发送的图片或文件");
        if (SUCCEEDED(pfd->Show(owner))) {
            IShellItemArray* psia = nullptr;
            if (SUCCEEDED(pfd->GetResults(&psia)) && psia) {
                DWORD count = 0;
                psia->GetCount(&count);
                for (DWORD i = 0; i < count; ++i) {
                    IShellItem* psi = nullptr;
                    if (SUCCEEDED(psia->GetItemAt(i, &psi)) && psi) {
                        PWSTR path = nullptr;
                        if (SUCCEEDED(psi->GetDisplayName(SIGDN_FILESYSPATH, &path)) && path) {
                            out.push_back(wcs::wide_to_utf8(path));
                            CoTaskMemFree(path);
                        }
                        psi->Release();
                    }
                }
                psia->Release();
            }
        }
        pfd->Release();
    }
    return out;
}

std::string get_exe_path_utf8() {
    wchar_t buf[MAX_PATH]{};
    GetModuleFileNameW(nullptr, buf, MAX_PATH);
    return wcs::wide_to_utf8(buf);
}

bool get_autostart_enabled() {
    HKEY hk = nullptr;
    if (RegOpenKeyExW(HKEY_CURRENT_USER, L"Software\\Microsoft\\Windows\\CurrentVersion\\Run", 0, KEY_READ, &hk) != ERROR_SUCCESS)
        return false;
    wchar_t buf[1024]{};
    DWORD sz = sizeof(buf);
    DWORD type = 0;
    bool on = (RegQueryValueExW(hk, L"WeChatSender", nullptr, &type, reinterpret_cast<LPBYTE>(buf), &sz) == ERROR_SUCCESS);
    RegCloseKey(hk);
    return on;
}

bool set_autostart_enabled(bool on) {
    HKEY hk = nullptr;
    if (RegOpenKeyExW(HKEY_CURRENT_USER, L"Software\\Microsoft\\Windows\\CurrentVersion\\Run", 0, KEY_SET_VALUE, &hk) != ERROR_SUCCESS)
        return false;
    LSTATUS st = ERROR_SUCCESS;
    if (on) {
        std::wstring cmd = L"\"" + wcs::utf8_to_wide(get_exe_path_utf8()) + L"\"";
        st = RegSetValueExW(hk, L"WeChatSender", 0, REG_SZ,
                            reinterpret_cast<const BYTE*>(cmd.c_str()),
                            static_cast<DWORD>((cmd.size() + 1) * sizeof(wchar_t)));
    } else {
        st = RegDeleteValueW(hk, L"WeChatSender");
        if (st == ERROR_FILE_NOT_FOUND) st = ERROR_SUCCESS;
    }
    RegCloseKey(hk);
    return st == ERROR_SUCCESS;
}

void attach_webview_to_pane(WebPane* pane, const std::string& url);

void open_child_pane(WebPane* pane, const wchar_t* title, int w, int h, const std::string& url_path) {
    if (pane->hwnd && IsWindow(pane->hwnd)) {
        if (IsIconic(pane->hwnd)) ShowWindow(pane->hwnd, SW_RESTORE);
        SetForegroundWindow(pane->hwnd);
        return;
    }
    pane->hwnd = CreateWindowExW(
        0, L"WeChatSenderWebView2Wnd", title,
        WS_OVERLAPPEDWINDOW, CW_USEDEFAULT, CW_USEDEFAULT, w, h,
        g_main.hwnd, nullptr, g_hInst, nullptr);
    apply_dwm_effects(pane->hwnd);
    ShowWindow(pane->hwnd, SW_SHOW);
    UpdateWindow(pane->hwnd);
    if (g_env) {
        attach_webview_to_pane(pane, g_base_url + url_path);
    }
}

void handle_web_message(WebPane* pane, const std::wstring& msg_w) {
    std::string raw = wcs::wide_to_utf8(msg_w);
    wcs::json req;
    try {
        req = wcs::json::parse(raw);
    } catch (...) {
        return;
    }
    int64_t id = req.value("id", int64_t(0));
    std::string action = req.value("action", "");
    wcs::json args = req.value("args", wcs::json::object());
    wcs::json resp{{"id", id}, {"ok", true}};

    if (action == "openSettings") {
        open_child_pane(&g_settings, L"高级设置与自动化 — 微信群发助手", 1040, 780, "/settings.html");
    } else if (action == "closeSettings") {
        if (g_settings.hwnd && IsWindow(g_settings.hwnd)) {
            DestroyWindow(g_settings.hwnd);
        }
    } else if (action == "openManual") {
        open_child_pane(&g_manual, L"使用手册与故障排查 — 微信群发助手", 1080, 820, "/help.html");
    } else if (action == "pickDirectory") {
        std::string p = pick_directory_dialog(pane->hwnd);
        resp["canceled"] = p.empty();
        resp["path"] = p;
    } else if (action == "pickFiles") {
        auto files = pick_files_dialog(pane->hwnd);
        resp["canceled"] = files.empty();
        resp["paths"] = files;
    } else if (action == "getAutostart") {
        resp["on"] = get_autostart_enabled();
        resp["packaged"] = true;
    } else if (action == "setAutostart") {
        bool on = args.value("on", false);
        bool ok = set_autostart_enabled(on);
        resp["ok"] = ok;
        resp["on"] = get_autostart_enabled();
        if (!ok) resp["error"] = "写入注册表失败";
    } else if (action == "getDataRoot") {
        resp["path"] = g_data_dir;
    } else if (action == "openDataRoot") {
        ShellExecuteW(pane->hwnd, L"open", wcs::utf8_to_wide(g_data_dir).c_str(), nullptr, nullptr, SW_SHOW);
    } else {
        resp["ok"] = false;
        resp["error"] = "unknown action";
    }

    if (pane->webview && id > 0) {
        std::wstring wresp = wcs::utf8_to_wide(resp.dump());
        pane->webview->PostWebMessageAsJson(wresp.c_str());
    }
}

void attach_webview_to_pane(WebPane* pane, const std::string& url) {
    if (!g_env || !pane || !pane->hwnd) return;
    g_env->CreateCoreWebView2Controller(
        pane->hwnd,
        Callback<ICoreWebView2CreateCoreWebView2ControllerCompletedHandler>(
            [pane, url](HRESULT res2, ICoreWebView2Controller* ctrl) -> HRESULT {
                if (FAILED(res2) || !ctrl) return res2;
                pane->ctrl = ctrl;
                pane->ctrl->AddRef();
                pane->ctrl->get_CoreWebView2(&pane->webview);

                RECT rc{};
                GetClientRect(pane->hwnd, &rc);
                pane->ctrl->put_Bounds(rc);

                if (pane->webview) {
                    std::wstring wscript = wcs::utf8_to_wide(g_init_script);
                    pane->webview->AddScriptToExecuteOnDocumentCreated(wscript.c_str(), nullptr);

                    EventRegistrationToken tok{};
                    pane->webview->add_WebMessageReceived(
                        Callback<ICoreWebView2WebMessageReceivedEventHandler>(
                            [pane](ICoreWebView2*, ICoreWebView2WebMessageReceivedEventArgs* args) -> HRESULT {
                                LPWSTR msg = nullptr;
                                if (SUCCEEDED(args->get_WebMessageAsJson(&msg)) && msg) {
                                    handle_web_message(pane, msg);
                                    CoTaskMemFree(msg);
                                }
                                return S_OK;
                            }).Get(),
                        &tok);

                    std::wstring wurl = wcs::utf8_to_wide(url);
                    pane->webview->Navigate(wurl.c_str());
                }
                return S_OK;
            }).Get());
}

LRESULT CALLBACK WndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    WebPane* pane = pane_for_hwnd(hwnd);
    switch (msg) {
        case WM_SIZE:
            if (pane && pane->ctrl) {
                RECT rc{};
                GetClientRect(hwnd, &rc);
                pane->ctrl->put_Bounds(rc);
            }
            return 0;
        case WM_TRAYICON:
            if (lp == WM_LBUTTONDBLCLK || lp == WM_LBUTTONUP) {
                show_main_window();
            } else if (lp == WM_RBUTTONUP) {
                POINT pt{};
                GetCursorPos(&pt);
                HMENU hMenu = CreatePopupMenu();
                AppendMenuW(hMenu, MF_STRING, ID_TRAY_SHOW, L"显示主界面");
                AppendMenuW(hMenu, MF_STRING, ID_TRAY_SETTINGS, L"高级设置");
                AppendMenuW(hMenu, MF_STRING, ID_TRAY_MANUAL, L"使用手册");
                AppendMenuW(hMenu, MF_SEPARATOR, 0, nullptr);
                AppendMenuW(hMenu, MF_STRING, ID_TRAY_EXIT, L"彻底退出");
                SetForegroundWindow(hwnd);
                TrackPopupMenu(hMenu, TPM_BOTTOMALIGN | TPM_LEFTALIGN, pt.x, pt.y, 0, hwnd, nullptr);
                DestroyMenu(hMenu);
            }
            return 0;
        case WM_COMMAND:
            switch (LOWORD(wp)) {
                case ID_TRAY_SHOW: show_main_window(); break;
                case ID_TRAY_SETTINGS: open_child_pane(&g_settings, L"高级设置与自动化 — 微信群发助手", 1040, 780, "/settings.html"); break;
                case ID_TRAY_MANUAL: open_child_pane(&g_manual, L"使用手册与故障排查 — 微信群发助手", 1080, 820, "/help.html"); break;
                case ID_TRAY_EXIT:
                    g_force_exit = true;
                    DestroyWindow(g_main.hwnd);
                    break;
            }
            return 0;
        case WM_CLOSE:
            if (hwnd == g_main.hwnd && !g_force_exit) {
                ShowWindow(hwnd, SW_HIDE);
                return 0;
            }
            return DefWindowProcW(hwnd, msg, wp, lp);
        case WM_DESTROY:
            if (pane) {
                if (pane->webview) { pane->webview->Release(); pane->webview = nullptr; }
                if (pane->ctrl) { pane->ctrl->Close(); pane->ctrl->Release(); pane->ctrl = nullptr; }
                pane->hwnd = nullptr;
            }
            if (hwnd == g_main.hwnd || pane == &g_main) {
                PostQuitMessage(0);
            }
            return 0;
        default:
            return DefWindowProcW(hwnd, msg, wp, lp);
    }
}

std::string find_root_dir() {
    std::string exe = wcs::exe_dir();
    wcs::fs::path p(wcs::utf8_to_wide(exe));
    for (int i = 0; i < 4; ++i) {
        if (wcs::fs::is_directory(p / L"frontend")) {
            return wcs::wide_to_utf8(p.wstring());
        }
        if (!p.has_parent_path()) break;
        p = p.parent_path();
    }
    return exe;
}

} // namespace

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR lpCmdLine, int nCmdShow) {
    g_hInst = hInst;
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

    Gdiplus::GdiplusStartupInput gdiInput;
    ULONG_PTR gdiToken = 0;
    Gdiplus::GdiplusStartup(&gdiToken, &gdiInput, nullptr);

    int argc = 0;
    LPWSTR* argv = CommandLineToArgvW(lpCmdLine ? lpCmdLine : L"", &argc);
    bool headless = false;
    uint16_t preferred_port = 0;
    std::string explicit_token;
    for (int i = 0; i < argc; ++i) {
        std::wstring arg = argv[i];
        if (arg == L"--headless-server") headless = true;
        else if (arg == L"--port" && i + 1 < argc) preferred_port = static_cast<uint16_t>(_wtoi(argv[++i]));
        else if (arg == L"--token" && i + 1 < argc) explicit_token = wcs::wide_to_utf8(argv[++i]);
    }
    if (argv) LocalFree(argv);

    std::string root_dir = find_root_dir();
    g_data_dir = wcs::resolve_data_root();
    std::string token = explicit_token.empty() ? wcs::generate_random_hex(16) : explicit_token;

    wcs::AppEngine engine(root_dir, g_data_dir, token);
    wcs::HttpServer server(engine);
    uint16_t port = server.start(preferred_port);
    if (port == 0) {
        MessageBoxW(nullptr, L"Failed to start local HTTP server.", L"WeChatSender", MB_ICONERROR);
        Gdiplus::GdiplusShutdown(gdiToken);
        CoUninitialize();
        return 1;
    }

    if (headless) {
        std::string info = wcs::json({{"port", port}, {"token", token}, {"data_dir", g_data_dir}}).dump() + "\n";
        HANDLE hOut = GetStdHandle(STD_OUTPUT_HANDLE);
        if (hOut && hOut != INVALID_HANDLE_VALUE) {
            DWORD written = 0;
            WriteFile(hOut, info.data(), static_cast<DWORD>(info.size()), &written, nullptr);
        }
        MSG msg{};
        while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        server.stop();
        Gdiplus::GdiplusShutdown(gdiToken);
        CoUninitialize();
        return 0;
    }

    g_app_icon = LoadIconW(hInst, MAKEINTRESOURCEW(101));
    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.style = CS_HREDRAW | CS_VREDRAW;
    wc.lpfnWndProc = WndProc;
    wc.hInstance = hInst;
    wc.hIcon = g_app_icon;
    wc.hIconSm = g_app_icon;
    wc.hCursor = LoadCursor(nullptr, IDC_ARROW);
    wc.hbrBackground = CreateSolidBrush(RGB(11, 19, 34));
    wc.lpszClassName = L"WeChatSenderWebView2Wnd";
    RegisterClassExW(&wc);

    g_main.hwnd = CreateWindowExW(
        0, wc.lpszClassName, L"微信群发助手 3.0.0-beta (C++20 + WebView2)",
        WS_OVERLAPPEDWINDOW, CW_USEDEFAULT, CW_USEDEFAULT, 1280, 840,
        nullptr, nullptr, hInst, nullptr);

    apply_dwm_effects(g_main.hwnd);
    init_tray_icon(g_main.hwnd);
    ShowWindow(g_main.hwnd, nCmdShow);
    UpdateWindow(g_main.hwnd);

    std::wstring user_data_dir = wcs::utf8_to_wide(g_data_dir) + L"\\webview2_cache";
    g_base_url = "http://127.0.0.1:" + std::to_string(port);

    // Inject full desktop bridge so settings.html / index.html / help.html run in native Desktop Mode (never Browser Mode)
    std::string cfg_json = wcs::json({
        {"baseUrl", g_base_url},
        {"token", token},
        {"version", wcs::APP_VERSION},
        {"engine", "cpp-webview2"}
    }).dump();

    g_init_script =
        "(function(){"
        "  const cfg = " + cfg_json + ";"
        "  let nextId = 1;"
        "  const pending = new Map();"
        "  if (window.chrome && window.chrome.webview) {"
        "    window.chrome.webview.addEventListener('message', function(ev) {"
        "      const d = ev.data;"
        "      if (d && d.id && pending.has(d.id)) {"
        "        const fn = pending.get(d.id); pending.delete(d.id); fn(d);"
        "      }"
        "    });"
        "  }"
        "  function rpc(action, args) {"
        "    return new Promise(function(resolve) {"
        "      if (!(window.chrome && window.chrome.webview)) { resolve({ok:false, error:'no webview'}); return; }"
        "      const id = nextId++;"
        "      pending.set(id, resolve);"
        "      window.chrome.webview.postMessage({id: id, action: action, args: args || {}});"
        "    });"
        "  }"
        "  window.__WCS__ = Object.assign(cfg, {"
        "    openSettings: function(){ return rpc('openSettings'); },"
        "    closeSettings: function(){ return rpc('closeSettings'); },"
        "    openManual: function(){ return rpc('openManual'); },"
        "    pickDirectory: function(){ return rpc('pickDirectory'); },"
        "    pickFiles: async function(){ const r = await rpc('pickFiles'); return r.paths || []; },"
        "    getAutostart: function(){ return rpc('getAutostart'); },"
        "    setAutostart: function(on){ return rpc('setAutostart', {on: !!on}); },"
        "    getDataRoot: function(){ return rpc('getDataRoot'); },"
        "    openDataRoot: function(){ return rpc('openDataRoot'); }"
        "  });"
        "})();";

    CreateCoreWebView2EnvironmentWithOptions(
        nullptr, user_data_dir.c_str(), nullptr,
        Callback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler>(
            [](HRESULT res, ICoreWebView2Environment* env) -> HRESULT {
                if (FAILED(res) || !env) {
                    MessageBoxW(g_main.hwnd, L"WebView2 Runtime initialization failed.", L"WeChatSender", MB_ICONERROR);
                    return res;
                }
                g_env = env;
                g_env->AddRef();
                attach_webview_to_pane(&g_main, g_base_url + "/index.html");
                return S_OK;
            }).Get());

    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    remove_tray_icon();
    if (g_env) { g_env->Release(); g_env = nullptr; }
    server.stop();
    Gdiplus::GdiplusShutdown(gdiToken);
    CoUninitialize();
    return 0;
}
