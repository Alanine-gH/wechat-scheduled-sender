#include "common.hpp"
#include "diag.hpp"
#include "http_server.hpp"
#include "../third_party/webview2/build/native/include/WebView2.h"
#include "../third_party/webview2/build/native/include/WebView2EnvironmentOptions.h"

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
constexpr UINT ID_TRAY_DIAG = 2005;
constexpr UINT ID_TRAY_LOGS = 2006;
constexpr UINT TIMER_UI_WATCHDOG = 1;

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
wcs::AppEngine* g_engine = nullptr;   // 托盘「生成排查日志包」用
bool g_ui_ready = false;               // 前端是否已汇报界面就绪
bool g_compat_prompted = false;         // 白屏自愈提示只弹一次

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
    std::wstring tip = wcs::utf8_to_wide(std::string("微信群发助手 ") + wcs::APP_VERSION);
    wcsncpy_s(g_nid.szTip, 128, tip.c_str(), _TRUNCATE);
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

// ---- WebView2 运行时预检、白屏自愈与诊断入口 --------------------------------

bool query_webview2_version(std::wstring& out) {
    LPWSTR ver = nullptr;
    if (FAILED(GetAvailableCoreWebView2BrowserVersionString(nullptr, &ver)) || !ver) return false;
    out = ver;
    CoTaskMemFree(ver);
    return true;
}

int webview2_major(const std::wstring& v) {
    return _wtoi(v.c_str());   // "118.0.5993.117" → 118
}

void show_runtime_missing_dialog() {
    const wchar_t* msg =
        L"未检测到 Microsoft Edge WebView2 运行时，程序界面无法显示。\n\n"
        L"请先安装（双击即可，约 1~2 分钟）：\n"
        L"https://developer.microsoft.com/microsoft-edge/webview2/\n\n"
        L"也可以安装并打开一次 Microsoft Edge 浏览器，让系统自动补装运行时。\n"
        L"安装完成后重新启动本程序即可。";
    wcs::Diag::log("致命错误：未检测到 WebView2 运行时，程序即将退出");
    MessageBoxW(g_main.hwnd ? g_main.hwnd : nullptr, msg,
                L"缺少 WebView2 运行时", MB_ICONERROR | MB_OK);
}

void show_blank_page_dialog() {
    const wchar_t* msg =
        L"界面没有正常渲染出来（页面脚本没有运行）。\n\n"
        L"常见原因：\n"
        L"1) 本机 WebView2 运行时版本过旧，或显卡加速异常；\n"
        L"2) 系统代理 / 安全软件拦截了本机 127.0.0.1 的页面请求。\n\n"
        L"已自动切换到「兼容模式」（朴素样式）并重新加载。\n"
        L"若仍为空白：请重启程序以启用软件渲染，并用托盘菜单「生成排查日志包」把日志发回。";
    wcs::Diag::log("看门狗：8 秒内未收到前端心跳，判定为白屏，切换兼容模式");
    MessageBoxW(g_main.hwnd ? g_main.hwnd : nullptr, msg,
                L"界面渲染异常", MB_ICONWARNING | MB_OK);
}

// 打开兼容模式：写设置（下次启动启用软件渲染）+ 注入脚本 + 重载当前页
void enable_compat_mode_and_reload(WebPane* pane, const std::string& url) {
    try {
        wcs::SettingsStore store(g_data_dir);
        wcs::json merged;
        std::string err;
        store.save(wcs::json{{"compat_mode", true}}, merged, err);
        wcs::Diag::log("已写入设置 compat_mode=true（下次启动启用软件渲染）" +
                       (err.empty() ? std::string() : ("（" + err + "）")));
    } catch (...) {}
    if (!pane || !pane->webview) return;
    pane->webview->AddScriptToExecuteOnDocumentCreated(
        L"if (window.__WCS__) { window.__WCS__.compat = true; }", nullptr);
    std::wstring wurl = wcs::utf8_to_wide(url);
    pane->webview->Navigate(wurl.c_str());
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

    if (action == "uiReady") {
        // 前端心跳：界面脚本已正常运行，白屏看门狗可以解除
        g_ui_ready = true;
        KillTimer(g_main.hwnd, TIMER_UI_WATCHDOG);
        wcs::Diag::log("前端心跳 uiReady: " + args.dump());
    } else if (action == "openSettings") {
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

                    // 导航结果：失败给中文提示，成功则开「白屏看门狗」
                    EventRegistrationToken navtok{};
                    pane->webview->add_NavigationCompleted(
                        Callback<ICoreWebView2NavigationCompletedEventHandler>(
                            [pane, url](ICoreWebView2*, ICoreWebView2NavigationCompletedEventArgs* args) -> HRESULT {
                                BOOL ok = FALSE;
                                args->get_IsSuccess(&ok);
                                COREWEBVIEW2_WEB_ERROR_STATUS status{};
                                args->get_WebErrorStatus(&status);
                                if (ok) {
                                    wcs::Diag::log("页面加载完成: " + url);
                                    // 心跳可能早于 NavigationCompleted 到达（脚本在加载中就跑了），
                                    // 这里只在「还没收到心跳」时才起看门狗，否则会误判成白屏
                                    if (pane == &g_main && !g_ui_ready) {
                                        SetTimer(g_main.hwnd, TIMER_UI_WATCHDOG, 8000, nullptr);
                                    }
                                } else {
                                    wcs::Diag::log("页面加载失败: " + url +
                                                   " 错误码=" + std::to_string((int)status));
                                    if (pane == &g_main) {
                                        std::wstring msg =
                                            L"界面页面加载失败（错误码 " + std::to_wstring((int)status) +
                                            L"）。\n\n"
                                            L"请检查系统代理 / 安全软件是否拦截了本机 127.0.0.1 的请求；\n"
                                            L"并可用托盘菜单「生成排查日志包」把日志发回。";
                                        MessageBoxW(g_main.hwnd, msg.c_str(),
                                                    L"界面加载失败", MB_ICONERROR | MB_OK);
                                    }
                                }
                                return S_OK;
                            }).Get(),
                        &navtok);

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
                AppendMenuW(hMenu, MF_STRING, ID_TRAY_DIAG, L"生成排查日志包");
                AppendMenuW(hMenu, MF_STRING, ID_TRAY_LOGS, L"打开日志目录");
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
                case ID_TRAY_DIAG: {
                    if (!g_engine) break;
                    try {
                        std::wstring dir =
                            (wcs::fs::path(wcs::utf8_to_wide(g_data_dir)) / L"logs").wstring();
                        wcs::fs::create_directories(dir);
                        std::wstring stamp = wcs::utf8_to_wide(wcs::now_compact_ymd() + "-" + wcs::now_time_hms());
                        for (auto& ch : stamp) if (ch == L':') ch = L'-';
                        std::wstring path = dir + L"\\diagnostics-" + stamp + L".zip";
                        std::string zip = g_engine->build_logs_zip();
                        std::ofstream f(path, std::ios::binary | std::ios::trunc);
                        bool ok = f.is_open();
                        if (ok) {
                            f.write(zip.data(), (std::streamsize)zip.size());
                            ok = f.good();
                            f.close();
                        }
                        MessageBoxW(hwnd,
                            ok ? (L"排查日志包已生成：\n" + path + L"\n\n请把这个文件发给开发者。").c_str()
                               : L"生成排查日志包失败，请把数据目录下的 logs 文件夹发回。",
                            L"排查日志包", ok ? MB_ICONINFORMATION : MB_ICONERROR);
                    } catch (...) {
                        MessageBoxW(hwnd, L"生成排查日志包时发生异常。", L"排查日志包", MB_ICONERROR);
                    }
                    break;
                }
                case ID_TRAY_LOGS: {
                    std::wstring dir =
                        (wcs::fs::path(wcs::utf8_to_wide(g_data_dir)) / L"logs").wstring();
                    wcs::fs::create_directories(dir);
                    ShellExecuteW(hwnd, L"open", dir.c_str(), nullptr, nullptr, SW_SHOW);
                    break;
                }
                case ID_TRAY_EXIT:
                    g_force_exit = true;
                    DestroyWindow(g_main.hwnd);
                    break;
            }
            return 0;
        case WM_TIMER:
            if (wp == TIMER_UI_WATCHDOG) {
                KillTimer(hwnd, TIMER_UI_WATCHDOG);
                if (!g_ui_ready && !g_compat_prompted) {
                    g_compat_prompted = true;
                    show_blank_page_dialog();
                    enable_compat_mode_and_reload(&g_main, g_base_url + "/index.html");
                }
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
    wcs::Diag::init(g_data_dir);
    wcs::Diag::log("启动 " + std::string(wcs::APP_VERSION) + "  根目录=" + root_dir + "  数据目录=" + g_data_dir);
    wcs::Diag::fact("应用版本", wcs::APP_VERSION);
    wcs::Diag::fact("程序目录", root_dir);
    wcs::Diag::fact("数据目录", g_data_dir);

    // WebView2 运行时预检：缺失就直接中文提示并退出，别让用户对着白屏发呆
    std::wstring wv2_version;
    if (!query_webview2_version(wv2_version)) {
        show_runtime_missing_dialog();
        Gdiplus::GdiplusShutdown(gdiToken);
        CoUninitialize();
        return 1;
    }
    wcs::Diag::fact("WebView2 运行时", wcs::wide_to_utf8(wv2_version));
    wcs::Diag::log("WebView2 运行时版本: " + wcs::wide_to_utf8(wv2_version));
    if (webview2_major(wv2_version) < 90) {
        wcs::Diag::log("警告：WebView2 运行时版本偏旧（< 90），界面可能渲染异常，建议开兼容模式");
    }

    // 兼容模式：老显卡 / 旧运行时下改用软件渲染（浏览器参数只能在环境创建时给）
    bool compat_mode = false;
    try {
        wcs::SettingsStore compat_store(g_data_dir);
        compat_mode = compat_store.get("compat_mode", false).get<bool>();
    } catch (...) {}
    wcs::Diag::fact("兼容模式", compat_mode ? "开（软件渲染）" : "关");

    std::string token = explicit_token.empty() ? wcs::generate_random_hex(16) : explicit_token;

    wcs::AppEngine engine(root_dir, g_data_dir, token);
    g_engine = &engine;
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
        0, wc.lpszClassName, L"微信群发助手 3.0.0.001 (C++20 + WebView2)",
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
        {"engine", "cpp-webview2"},
        {"compat", compat_mode}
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

    Microsoft::WRL::ComPtr<CoreWebView2EnvironmentOptions> env_options;
    if (compat_mode) {
        // 关闭 GPU 合成，走软件渲染：老显卡 / 老驱动下界面不再整页空白
        env_options = Microsoft::WRL::Make<CoreWebView2EnvironmentOptions>();
        if (env_options) {
            env_options->put_AdditionalBrowserArguments(L"--disable-gpu --disable-gpu-compositing");
        }
        wcs::Diag::log("兼容模式：已启用软件渲染（--disable-gpu --disable-gpu-compositing）");
    }

    CreateCoreWebView2EnvironmentWithOptions(
        nullptr, user_data_dir.c_str(), env_options.Get(),
        Callback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler>(
            [](HRESULT res, ICoreWebView2Environment* env) -> HRESULT {
                if (FAILED(res) || !env) {
                    wcs::Diag::log("致命错误：WebView2 环境创建失败（" + std::to_string((long)res) + "）");
                    MessageBoxW(g_main.hwnd,
                        L"WebView2 运行环境创建失败。\n\n"
                        L"请安装或更新 Microsoft Edge WebView2 运行时：\n"
                        L"https://developer.microsoft.com/microsoft-edge/webview2/\n\n"
                        L"也可以在「高级设置」里打开兼容模式后重启程序。",
                        L"WebView2 初始化失败", MB_ICONERROR);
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
