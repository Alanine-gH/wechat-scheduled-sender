#pragma once

#include "common.hpp"

#include <winhttp.h>
#include <algorithm>
#include <array>
#include <cctype>
#include <ctime>
#include <mutex>
#include <string>

#pragma comment(lib, "winhttp.lib")

namespace wcs {

namespace updater {

constexpr const char* GITHUB_REPO = "Alanine-gH/wechat-scheduled-sender";
constexpr const char* RELEASES_PAGE = "https://github.com/Alanine-gH/wechat-scheduled-sender/releases/latest";

struct SemVer {
    int major = 0;
    int minor = 0;
    int patch = 0;
    int build = 0;  // 第四段构建号：3.0.0.001 → 1（与 3.0.0 区分大小）
    int stable = 0; // 1 = stable, 0 = prerelease

    bool operator>(const SemVer& o) const {
        if (major != o.major) return major > o.major;
        if (minor != o.minor) return minor > o.minor;
        if (patch != o.patch) return patch > o.patch;
        if (build != o.build) return build > o.build;
        return stable > o.stable;
    }
};

inline SemVer parse_version(std::string s) {
    s = trim(s);
    if (!s.empty() && (s[0] == 'v' || s[0] == 'V')) s.erase(s.begin());
    SemVer v;
    size_t i = 0;
    auto read_num = [&]() -> int {
        int val = 0;
        while (i < s.size() && std::isdigit(static_cast<unsigned char>(s[i]))) {
            val = val * 10 + (s[i] - '0');
            ++i;
        }
        return val;
    };
    if (i < s.size() && std::isdigit(static_cast<unsigned char>(s[i]))) v.major = read_num();
    if (i < s.size() && s[i] == '.') { ++i; if (i < s.size() && std::isdigit(static_cast<unsigned char>(s[i]))) v.minor = read_num(); }
    if (i < s.size() && s[i] == '.') { ++i; if (i < s.size() && std::isdigit(static_cast<unsigned char>(s[i]))) v.patch = read_num(); }
    // 第四段（构建号）：3.0.0.001 必须比 3.0.0 新，否则老用户收不到更新提示
    if (i < s.size() && s[i] == '.' && i + 1 < s.size() &&
        std::isdigit(static_cast<unsigned char>(s[i + 1]))) {
        ++i;
        v.build = read_num();
    }
    std::string rest = trim(i < s.size() ? s.substr(i) : "");
    v.stable = rest.empty() ? 1 : 0;
    return v;
}

inline std::string winhttp_get_https(const std::wstring& host, const std::wstring& path,
                                     std::string* err = nullptr) {
    HINTERNET hSession = WinHttpOpen(L"WeChatSender-Updater/3.0",
                                     WINHTTP_ACCESS_TYPE_DEFAULT_PROXY,
                                     WINHTTP_NO_PROXY_NAME,
                                     WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession) {
        if (err) *err = "WinHttpOpen failed";
        return "";
    }
    WinHttpSetTimeouts(hSession, 5000, 5000, 8000, 10000);

    HINTERNET hConnect = WinHttpConnect(hSession, host.c_str(), INTERNET_DEFAULT_HTTPS_PORT, 0);
    if (!hConnect) {
        WinHttpCloseHandle(hSession);
        if (err) *err = "WinHttpConnect failed";
        return "";
    }

    HINTERNET hRequest = WinHttpOpenRequest(hConnect, L"GET", path.c_str(),
                                            nullptr, WINHTTP_NO_REFERER,
                                            WINHTTP_DEFAULT_ACCEPT_TYPES,
                                            WINHTTP_FLAG_SECURE);
    if (!hRequest) {
        WinHttpCloseHandle(hConnect);
        WinHttpCloseHandle(hSession);
        if (err) *err = "WinHttpOpenRequest failed";
        return "";
    }

    WinHttpAddRequestHeaders(hRequest, L"Accept: application/vnd.github+json\r\n", -1L, WINHTTP_ADDREQ_FLAG_ADD);

    std::string body;
    if (WinHttpSendRequest(hRequest, WINHTTP_NO_ADDITIONAL_HEADERS, 0,
                           WINHTTP_NO_REQUEST_DATA, 0, 0, 0) &&
        WinHttpReceiveResponse(hRequest, nullptr)) {
        DWORD status = 0;
        DWORD sz = sizeof(status);
        WinHttpQueryHeaders(hRequest, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                            WINHTTP_HEADER_NAME_BY_INDEX, &status, &sz, WINHTTP_NO_HEADER_INDEX);
        if (status == 200) {
            DWORD avail = 0;
            while (WinHttpQueryDataAvailable(hRequest, &avail) && avail > 0) {
                std::string chunk(avail, '\0');
                DWORD read = 0;
                if (WinHttpReadData(hRequest, chunk.data(), avail, &read) && read > 0) {
                    body.append(chunk.data(), read);
                } else {
                    break;
                }
            }
        } else if (err) {
            *err = "GitHub HTTP " + std::to_string(status);
        }
    } else if (err) {
        *err = "Network request failed";
    }

    WinHttpCloseHandle(hRequest);
    WinHttpCloseHandle(hConnect);
    WinHttpCloseHandle(hSession);
    return body;
}

inline json check_github_update(const std::string& current_version, bool use_cache = true) {
    static std::mutex mu;
    static int64_t cached_at = 0;
    static json cached_resp;

    int64_t now = static_cast<int64_t>(std::time(nullptr));
    if (use_cache) {
        std::lock_guard<std::mutex> lk(mu);
        if (!cached_resp.is_null() && (now - cached_at) < 300) {
            json out = cached_resp;
            out["current"] = current_version;
            out["has_update"] = parse_version(out.value("latest", "")) > parse_version(current_version);
            out["cached"] = true;
            return out;
        }
    }

    std::string err;
    std::string raw = winhttp_get_https(
        L"api.github.com",
        L"/repos/Alanine-gH/wechat-scheduled-sender/releases?per_page=20",
        &err);
    if (raw.empty()) {
        return json{
            {"ok", false},
            {"current", current_version},
            {"error", err.empty() ? "无法连接 GitHub" : err},
            {"url", RELEASES_PAGE}
        };
    }

    json rels;
    try {
        rels = json::parse(raw);
    } catch (...) {
        return json{{"ok", false}, {"current", current_version}, {"error", "GitHub 响应解析失败"}, {"url", RELEASES_PAGE}};
    }
    if (!rels.is_array()) {
        return json{{"ok", false}, {"current", current_version}, {"error", "GitHub 返回格式异常"}, {"url", RELEASES_PAGE}};
    }

    const json* best_rel = nullptr;
    SemVer best_ver;
    for (const auto& r : rels) {
        if (!r.is_object() || r.value("draft", false)) continue;
        std::string tag = r.value("tag_name", r.value("name", ""));
        SemVer sv = parse_version(tag);
        if (!best_rel || sv > best_ver) {
            best_rel = &r;
            best_ver = sv;
        }
    }
    if (!best_rel) {
        return json{{"ok", false}, {"current", current_version}, {"error", "暂无可用发布版本"}, {"url", RELEASES_PAGE}};
    }

    std::string tag = best_rel->value("tag_name", best_rel->value("name", ""));
    std::string latest = tag;
    if (!latest.empty() && (latest[0] == 'v' || latest[0] == 'V')) latest.erase(latest.begin());

    std::string asset_name;
    int64_t asset_size = 0;
    if (best_rel->contains("assets") && (*best_rel)["assets"].is_array()) {
        for (const auto& a : (*best_rel)["assets"]) {
            std::string nm = a.value("name", "");
            std::string low = nm;
            std::transform(low.begin(), low.end(), low.begin(), ::tolower);
            if (low.size() >= 4 && low.substr(low.size() - 4) == ".exe" &&
                low.find("uninstall") == std::string::npos) {
                if (asset_name.empty() || low.find("x64") != std::string::npos) {
                    asset_name = nm;
                    asset_size = a.value("size", int64_t(0));
                }
            }
        }
    }

    json res{
        {"ok", true},
        {"current", current_version},
        {"latest", latest},
        {"tag", tag},
        {"has_update", best_ver > parse_version(current_version)},
        {"name", best_rel->value("name", tag)},
        {"published_at", best_rel->value("published_at", "")},
        {"url", best_rel->value("html_url", std::string(RELEASES_PAGE))},
        {"notes", best_rel->value("body", "")},
        {"asset_name", asset_name},
        {"asset_size", asset_size},
        {"download_url", [&]() -> std::string {
            if (best_rel->contains("assets") && (*best_rel)["assets"].is_array()) {
                for (const auto& a : (*best_rel)["assets"]) {
                    if (a.value("name", "") == asset_name) return a.value("browser_download_url", "");
                }
            }
            return "";
        }()},
        {"has_asset", !asset_name.empty()},
        {"prerelease", best_rel->value("prerelease", false)}
    };

    {
        std::lock_guard<std::mutex> lk(mu);
        cached_at = now;
        cached_resp = res;
    }
    return res;
}

inline bool download_file_https(const std::string& url, const std::string& dest_path,
                                std::atomic<int64_t>& downloaded, std::atomic<int64_t>& total,
                                std::string& err) {
    URL_COMPONENTSW uc{};
    uc.dwStructSize = sizeof(uc);
    wchar_t host[256]{};
    wchar_t path[2048]{};
    uc.lpszHostName = host; uc.dwHostNameLength = 256;
    uc.lpszUrlPath = path; uc.dwUrlPathLength = 2048;
    std::wstring wurl = utf8_to_wide(url);
    if (!WinHttpCrackUrl(wurl.c_str(), 0, 0, &uc)) {
        err = "Invalid download URL";
        return false;
    }

    HINTERNET hSession = WinHttpOpen(L"WeChatSender-Updater/3.0",
                                     WINHTTP_ACCESS_TYPE_DEFAULT_PROXY,
                                     WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession) { err = "WinHttpOpen failed"; return false; }
    WinHttpSetTimeouts(hSession, 8000, 8000, 15000, 30000);

    HINTERNET hConnect = WinHttpConnect(hSession, host, uc.nPort, 0);
    if (!hConnect) { WinHttpCloseHandle(hSession); err = "WinHttpConnect failed"; return false; }

    DWORD flags = (uc.nScheme == INTERNET_SCHEME_HTTPS) ? WINHTTP_FLAG_SECURE : 0;
    HINTERNET hReq = WinHttpOpenRequest(hConnect, L"GET", path, nullptr, WINHTTP_NO_REFERER,
                                        WINHTTP_DEFAULT_ACCEPT_TYPES, flags);
    if (!hReq) { WinHttpCloseHandle(hConnect); WinHttpCloseHandle(hSession); err = "OpenRequest failed"; return false; }

    DWORD redir = WINHTTP_OPTION_REDIRECT_POLICY_ALWAYS;
    WinHttpSetOption(hReq, WINHTTP_OPTION_REDIRECT_POLICY, &redir, sizeof(redir));

    bool ok = false;
    if (WinHttpSendRequest(hReq, WINHTTP_NO_ADDITIONAL_HEADERS, 0, WINHTTP_NO_REQUEST_DATA, 0, 0, 0) &&
        WinHttpReceiveResponse(hReq, nullptr)) {
        DWORD status = 0, sz = sizeof(status);
        WinHttpQueryHeaders(hReq, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                            WINHTTP_HEADER_NAME_BY_INDEX, &status, &sz, WINHTTP_NO_HEADER_INDEX);
        if (status == 200) {
            DWORD cl = 0, cl_sz = sizeof(cl);
            if (WinHttpQueryHeaders(hReq, WINHTTP_QUERY_CONTENT_LENGTH | WINHTTP_QUERY_FLAG_NUMBER,
                                    WINHTTP_HEADER_NAME_BY_INDEX, &cl, &cl_sz, WINHTTP_NO_HEADER_INDEX)) {
                total = static_cast<int64_t>(cl);
            }
            fs::path dp(utf8_to_wide(dest_path));
            std::error_code ec;
            fs::create_directories(dp.parent_path(), ec);
            HANDLE hf = CreateFileW(dp.wstring().c_str(), GENERIC_WRITE, 0, nullptr,
                                    CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
            if (hf != INVALID_HANDLE_VALUE) {
                DWORD avail = 0;
                ok = true;
                while (WinHttpQueryDataAvailable(hReq, &avail) && avail > 0) {
                    std::vector<char> buf(avail);
                    DWORD rd = 0;
                    if (WinHttpReadData(hReq, buf.data(), avail, &rd) && rd > 0) {
                        DWORD wr = 0;
                        WriteFile(hf, buf.data(), rd, &wr, nullptr);
                        downloaded += rd;
                    } else break;
                }
                CloseHandle(hf);
            } else {
                err = "Cannot open output file";
            }
        } else {
            err = "HTTP " + std::to_string(status);
        }
    } else {
        err = "Download request failed";
    }

    WinHttpCloseHandle(hReq);
    WinHttpCloseHandle(hConnect);
    WinHttpCloseHandle(hSession);
    return ok;
}

} // namespace updater
} // namespace wcs
