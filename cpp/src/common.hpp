#pragma once
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <shlobj.h>
#include <wincrypt.h>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>
#include <mutex>
#include <chrono>
#include <ctime>
#include <iomanip>
#include <algorithm>
#include "../third_party/json/json.hpp"

#pragma comment(lib, "crypt32.lib")
#pragma comment(lib, "shell32.lib")

namespace wcs {

using json = nlohmann::json;
namespace fs = std::filesystem;

inline std::wstring utf8_to_wide(const std::string& s) {
    if (s.empty()) return {};
    int n = MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), nullptr, 0);
    if (n <= 0) return {};
    std::wstring w(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), w.data(), n);
    return w;
}

inline std::string wide_to_utf8(const std::wstring& w) {
    if (w.empty()) return {};
    int n = WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), nullptr, 0, nullptr, nullptr);
    if (n <= 0) return {};
    std::string s(n, '\0');
    WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), s.data(), n, nullptr, nullptr);
    return s;
}

inline std::string trim(const std::string& s) {
    size_t a = 0, b = s.size();
    while (a < b && (unsigned char)s[a] <= ' ') ++a;
    while (b > a && (unsigned char)s[b - 1] <= ' ') --b;
    return s.substr(a, b - a);
}

inline std::string exe_dir() {
    wchar_t buf[MAX_PATH]{};
    DWORD n = GetModuleFileNameW(nullptr, buf, MAX_PATH);
    if (n == 0) return ".";
    return wide_to_utf8(fs::path(buf).parent_path().wstring());
}

inline bool is_dir_writable(const fs::path& dir) {
    std::error_code ec;
    fs::create_directories(dir, ec);
    fs::path probe = dir / L".wcs_write_test.tmp";
    std::ofstream f(probe, std::ios::binary | std::ios::trunc);
    if (!f.is_open()) return false;
    f << "ok";
    f.close();
    fs::remove(probe, ec);
    return true;
}

inline std::string resolve_data_root() {
    fs::path base(utf8_to_wide(exe_dir()));
    fs::path candidate = base / L"data";
    if (is_dir_writable(candidate)) {
        return wide_to_utf8(base.wstring());
    }
    wchar_t local_app[MAX_PATH]{};
    if (SUCCEEDED(SHGetFolderPathW(nullptr, CSIDL_LOCAL_APPDATA, nullptr, 0, local_app))) {
        fs::path fallback = fs::path(local_app) / L"WeChatSender-Data";
        fs::create_directories(fallback);
        return wide_to_utf8(fallback.wstring());
    }
    return wide_to_utf8(base.wstring());
}

inline std::string read_file_bytes(const fs::path& p) {
    std::ifstream f(p, std::ios::binary);
    if (!f.is_open()) return {};
    std::ostringstream ss;
    ss << f.rdbuf();
    return ss.str();
}

inline bool write_file_atomic(const fs::path& p, const std::string& content) {
    std::error_code ec;
    fs::create_directories(p.parent_path(), ec);
    fs::path tmp = p;
    tmp += L".tmp";
    {
        std::ofstream f(tmp, std::ios::binary | std::ios::trunc);
        if (!f.is_open()) return false;
        f.write(content.data(), (std::streamsize)content.size());
        if (!f.good()) return false;
    }
    fs::rename(tmp, p, ec);
    if (ec) {
        MoveFileExW(tmp.c_str(), p.c_str(), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH);
    }
    return true;
}

inline std::string now_time_hms() {
    auto t = std::time(nullptr);
    std::tm tm{};
    localtime_s(&tm, &t);
    char buf[16]{};
    std::snprintf(buf, sizeof(buf), "%02d:%02d:%02d", tm.tm_hour, tm.tm_min, tm.tm_sec);
    return buf;
}

inline std::string now_date_ymd() {
    auto t = std::time(nullptr);
    std::tm tm{};
    localtime_s(&tm, &t);
    char buf[16]{};
    std::snprintf(buf, sizeof(buf), "%04d-%02d-%02d", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday);
    return buf;
}

inline std::string now_compact_ymd() {
    auto t = std::time(nullptr);
    std::tm tm{};
    localtime_s(&tm, &t);
    char buf[16]{};
    std::snprintf(buf, sizeof(buf), "%04d%02d%02d", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday);
    return buf;
}

inline std::string dpapi_protect_b64(const std::string& plain) {
    if (plain.empty()) return {};
    DATA_BLOB in_blob{(DWORD)plain.size(), (BYTE*)plain.data()};
    DATA_BLOB out_blob{};
    if (!CryptProtectData(&in_blob, L"WCS", nullptr, nullptr, nullptr, CRYPTPROTECT_UI_FORBIDDEN, &out_blob)) {
        return {};
    }
    static const char* B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((out_blob.cbData + 2) / 3) * 4);
    for (DWORD i = 0; i < out_blob.cbData; i += 3) {
        uint32_t v = ((uint32_t)out_blob.pbData[i]) << 16;
        if (i + 1 < out_blob.cbData) v |= ((uint32_t)out_blob.pbData[i + 1]) << 8;
        if (i + 2 < out_blob.cbData) v |= (uint32_t)out_blob.pbData[i + 2];
        out.push_back(B64[(v >> 18) & 0x3F]);
        out.push_back(B64[(v >> 12) & 0x3F]);
        out.push_back((i + 1 < out_blob.cbData) ? B64[(v >> 6) & 0x3F] : '=');
        out.push_back((i + 2 < out_blob.cbData) ? B64[v & 0x3F] : '=');
    }
    LocalFree(out_blob.pbData);
    return out;
}

inline std::string dpapi_unprotect_b64(const std::string& b64) {
    if (b64.empty()) return {};
    auto dec = [](unsigned char c) -> int {
        if (c >= 'A' && c <= 'Z') return c - 'A';
        if (c >= 'a' && c <= 'z') return c - 'a' + 26;
        if (c >= '0' && c <= '9') return c - '0' + 52;
        if (c == '+') return 62;
        if (c == '/') return 63;
        return -1;
    };
    std::vector<BYTE> raw;
    uint32_t val = 0;
    int valb = -8;
    for (unsigned char c : b64) {
        if (c == '=') break;
        int d = dec(c);
        if (d < 0) continue;
        val = (val << 6) + d;
        valb += 6;
        if (valb >= 0) {
            raw.push_back((BYTE)((val >> valb) & 0xFF));
            valb -= 8;
        }
    }
    if (raw.empty()) return {};
    DATA_BLOB in_blob{(DWORD)raw.size(), raw.data()};
    DATA_BLOB out_blob{};
    if (!CryptUnprotectData(&in_blob, nullptr, nullptr, nullptr, nullptr, CRYPTPROTECT_UI_FORBIDDEN, &out_blob)) {
        return {};
    }
    std::string out((const char*)out_blob.pbData, out_blob.cbData);
    LocalFree(out_blob.pbData);
    return out;
}

inline std::string generate_random_hex(size_t bytes = 24) {
    HCRYPTPROV prov = 0;
    std::vector<BYTE> buf(bytes, 0);
    if (CryptAcquireContextW(&prov, nullptr, nullptr, PROV_RSA_FULL, CRYPT_VERIFYCONTEXT)) {
        CryptGenRandom(prov, (DWORD)bytes, buf.data());
        CryptReleaseContext(prov, 0);
    } else {
        auto seed = (uint64_t)GetTickCount64() ^ (uint64_t)GetCurrentProcessId();
        for (size_t i = 0; i < bytes; ++i) {
            seed = seed * 6364136223846793005ULL + 1442695040888963407ULL;
            buf[i] = (BYTE)(seed >> 56);
        }
    }
    static const char* HEX = "0123456789abcdef";
    std::string out;
    out.reserve(bytes * 2);
    for (BYTE b : buf) {
        out.push_back(HEX[(b >> 4) & 0xF]);
        out.push_back(HEX[b & 0xF]);
    }
    return out;
}

} // namespace wcs
