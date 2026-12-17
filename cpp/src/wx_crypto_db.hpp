#pragma once

#include "common.hpp"
#include "../third_party/sqlite/sqlite-amalgamation-3470200/sqlite3.h"

#include <bcrypt.h>
#include <tlhelp32.h>
#include <shlobj.h>
#include <algorithm>
#include <array>
#include <cstdint>
#include <cstring>
#include <map>
#include <mutex>
#include <optional>
#include <set>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#pragma comment(lib, "bcrypt.lib")
#pragma comment(lib, "advapi32.lib")
#pragma comment(lib, "shell32.lib")

namespace wcs {

namespace wxdb {

constexpr size_t PAGE_SZ = 4096;
constexpr size_t RESERVE_SZ = 80; // 16B IV + 64B HMAC-SHA512
constexpr uint32_t KDF_ITER = 256000;
constexpr size_t WAL_HDR_SZ = 32;
constexpr size_t WAL_FRAME_HDR_SZ = 24;
constexpr size_t WAL_FRAME_SZ = WAL_FRAME_HDR_SZ + PAGE_SZ;

// Weixin.dll 4.2.1.11 master key offsets & pattern
constexpr uintptr_t CFG_PTR_BACK = 0x138;
constexpr uintptr_t CFG_OFFSET = 0x68;
constexpr uintptr_t CFG_DWORD_OFF = 0x40;
constexpr uintptr_t CFG_WXID_OFF = 0x48;
constexpr uintptr_t CFG_CIPHER_OFF = 0x2B8;

inline uint32_t read_le32(const uint8_t* p) {
    return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) | (uint32_t(p[3]) << 24);
}
inline uint64_t read_le64(const uint8_t* p) {
    return uint64_t(read_le32(p)) | (uint64_t(read_le32(p + 4)) << 32);
}
inline uint32_t read_be32(const uint8_t* p) {
    return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | uint32_t(p[3]);
}

inline std::vector<uint8_t> hex_to_bytes(const std::string& hex) {
    std::vector<uint8_t> out;
    if (hex.size() % 2 != 0) return out;
    out.reserve(hex.size() / 2);
    for (size_t i = 0; i < hex.size(); i += 2) {
        auto nibble = [](char c) -> int {
            if (c >= '0' && c <= '9') return c - '0';
            if (c >= 'a' && c <= 'f') return c - 'a' + 10;
            if (c >= 'A' && c <= 'F') return c - 'A' + 10;
            return -1;
        };
        int h = nibble(hex[i]), l = nibble(hex[i + 1]);
        if (h < 0 || l < 0) return {};
        out.push_back(static_cast<uint8_t>((h << 4) | l));
    }
    return out;
}

inline std::string bytes_to_hex(const uint8_t* data, size_t len) {
    static const char* kHex = "0123456789abcdef";
    std::string s;
    s.reserve(len * 2);
    for (size_t i = 0; i < len; ++i) {
        s.push_back(kHex[(data[i] >> 4) & 0xF]);
        s.push_back(kHex[data[i] & 0xF]);
    }
    return s;
}

struct CngHandles {
    BCRYPT_ALG_HANDLE hSha512Hmac = nullptr;
    BCRYPT_ALG_HANDLE hAesCbc = nullptr;

    CngHandles() {
        BCryptOpenAlgorithmProvider(&hSha512Hmac, BCRYPT_SHA512_ALGORITHM, nullptr, BCRYPT_ALG_HANDLE_HMAC_FLAG);
        if (BCryptOpenAlgorithmProvider(&hAesCbc, BCRYPT_AES_ALGORITHM, nullptr, 0) == 0 && hAesCbc) {
            BCryptSetProperty(hAesCbc, BCRYPT_CHAINING_MODE,
                              (PUCHAR)BCRYPT_CHAIN_MODE_CBC, sizeof(BCRYPT_CHAIN_MODE_CBC), 0);
        }
    }
    ~CngHandles() {
        if (hSha512Hmac) BCryptCloseAlgorithmProvider(hSha512Hmac, 0);
        if (hAesCbc) BCryptCloseAlgorithmProvider(hAesCbc, 0);
    }
};

inline CngHandles& cng() {
    static CngHandles inst;
    return inst;
}

inline bool pbkdf2_sha512(const uint8_t* pwd, size_t pwd_len,
                          const uint8_t* salt, size_t salt_len,
                          uint32_t iters, uint8_t* out32) {
    auto& c = cng();
    if (!c.hSha512Hmac) return false;
    NTSTATUS st = BCryptDeriveKeyPBKDF2(
        c.hSha512Hmac,
        const_cast<PUCHAR>(pwd), static_cast<ULONG>(pwd_len),
        const_cast<PUCHAR>(salt), static_cast<ULONG>(salt_len),
        static_cast<ULONGLONG>(iters),
        out32, 32, 0);
    return st == 0;
}

inline bool hmac_sha512(const uint8_t* key, size_t key_len,
                        const uint8_t* data1, size_t len1,
                        const uint8_t* data2, size_t len2,
                        uint8_t* out64) {
    auto& c = cng();
    if (!c.hSha512Hmac) return false;
    BCRYPT_HASH_HANDLE hHash = nullptr;
    if (BCryptCreateHash(c.hSha512Hmac, &hHash, nullptr, 0,
                         const_cast<PUCHAR>(key), static_cast<ULONG>(key_len), 0) != 0) {
        return false;
    }
    bool ok = true;
    if (len1 > 0 && BCryptHashData(hHash, const_cast<PUCHAR>(data1), static_cast<ULONG>(len1), 0) != 0)
        ok = false;
    if (ok && len2 > 0 && BCryptHashData(hHash, const_cast<PUCHAR>(data2), static_cast<ULONG>(len2), 0) != 0)
        ok = false;
    if (ok && BCryptFinishHash(hHash, out64, 64, 0) != 0)
        ok = false;
    BCryptDestroyHash(hHash);
    return ok;
}

inline bool verify_enc_key(const std::vector<uint8_t>& enc_key,
                           const uint8_t* page1, size_t page1_len) {
    if (page1_len < PAGE_SZ || (enc_key.size() != 32 && enc_key.size() != 48))
        return false;
    const uint8_t* key_ptr = enc_key.data();
    const uint8_t* salt_ptr = (enc_key.size() == 48) ? (enc_key.data() + 32) : page1;
    uint8_t mac_salt[16];
    for (int i = 0; i < 16; ++i) mac_salt[i] = salt_ptr[i] ^ 0x3A;
    uint8_t mac_key[32];
    if (!pbkdf2_sha512(key_ptr, 32, mac_salt, 16, 2, mac_key)) return false;

    uint8_t pgno_le[4] = {1, 0, 0, 0};
    uint8_t computed[64];
    if (!hmac_sha512(mac_key, 32, page1 + 16, PAGE_SZ - RESERVE_SZ, pgno_le, 4, computed))
        return false;
    return std::memcmp(computed, page1 + PAGE_SZ - 64, 64) == 0;
}

inline bool aes_cbc_decrypt_page(BCRYPT_KEY_HANDLE hKey, const uint8_t* iv16,
                                 const uint8_t* cipher, size_t len, uint8_t* plain) {
    uint8_t iv[16];
    std::memcpy(iv, iv16, 16);
    ULONG out_len = 0;
    NTSTATUS st = BCryptDecrypt(
        hKey, const_cast<PUCHAR>(cipher), static_cast<ULONG>(len),
        nullptr, iv, 16, plain, static_cast<ULONG>(len), &out_len, 0);
    return st == 0 && out_len == len;
}

inline std::vector<uint8_t> decrypt_sqlite_bytes(const std::string& db_path,
                                                 const std::vector<uint8_t>& raw_key,
                                                 std::string* err = nullptr) {
    std::string raw_bytes = read_file_bytes(db_path);
    if (raw_bytes.size() < PAGE_SZ) {
        if (err) *err = "DB file too small or unreadable";
        return {};
    }
    const auto* file_data = reinterpret_cast<const uint8_t*>(raw_bytes.data());
    size_t n_pages = raw_bytes.size() / PAGE_SZ;

    // Derive enc_key (either 32B master -> PBKDF2 256,000, or direct enc_key)
    std::vector<uint8_t> enc_key;
    if (raw_key.size() == 32) {
        std::vector<uint8_t> derived(32);
        if (pbkdf2_sha512(raw_key.data(), 32, file_data, 16, KDF_ITER, derived.data()) &&
            verify_enc_key(derived, file_data, raw_bytes.size())) {
            enc_key = std::move(derived);
        } else if (verify_enc_key(raw_key, file_data, raw_bytes.size())) {
            enc_key = raw_key;
        }
    } else if (raw_key.size() == 48) {
        if (verify_enc_key(raw_key, file_data, raw_bytes.size())) {
            enc_key = raw_key;
        }
    }
    if (enc_key.empty()) {
        if (err) *err = "Key verification failed (HMAC mismatch)";
        return {};
    }

    auto& c = cng();
    BCRYPT_KEY_HANDLE hKey = nullptr;
    if (!c.hAesCbc || BCryptGenerateSymmetricKey(c.hAesCbc, &hKey, nullptr, 0,
                                                  enc_key.data(), 32, 0) != 0) {
        if (err) *err = "BCryptGenerateSymmetricKey failed";
        return {};
    }

    std::vector<uint8_t> out(n_pages * PAGE_SZ, 0);
    auto decrypt_one = [&](uint32_t pgno, const uint8_t* enc_page, uint8_t* dst) {
        const uint8_t* iv = enc_page + PAGE_SZ - RESERVE_SZ;
        if (pgno == 1) {
            std::memcpy(dst, "SQLite format 3\0", 16);
            aes_cbc_decrypt_page(hKey, iv, enc_page + 16, PAGE_SZ - RESERVE_SZ - 16, dst + 16);
            std::memset(dst + PAGE_SZ - RESERVE_SZ, 0, RESERVE_SZ);
        } else {
            aes_cbc_decrypt_page(hKey, iv, enc_page, PAGE_SZ - RESERVE_SZ, dst);
            std::memset(dst + PAGE_SZ - RESERVE_SZ, 0, RESERVE_SZ);
        }
    };

    for (uint32_t pg = 1; pg <= n_pages; ++pg) {
        decrypt_one(pg, file_data + (pg - 1) * PAGE_SZ, out.data() + (pg - 1) * PAGE_SZ);
    }

    // Apply WAL overlay if present
    std::string wal_path = db_path + "-wal";
    std::string wal_bytes = read_file_bytes(wal_path);
    if (wal_bytes.size() >= WAL_HDR_SZ + WAL_FRAME_SZ) {
        const auto* w = reinterpret_cast<const uint8_t*>(wal_bytes.data());
        uint32_t magic = read_be32(w);
        if (magic == 0x377F0682 || magic == 0x377F0683) {
            uint32_t wal_page_sz = read_be32(w + 8);
            if (wal_page_sz == PAGE_SZ) {
                uint32_t salt1 = read_be32(w + 16);
                uint32_t salt2 = read_be32(w + 20);
                size_t total_frames = (wal_bytes.size() - WAL_HDR_SZ) / WAL_FRAME_SZ;
                // Find last committed frame index
                size_t last_commit = 0;
                for (size_t idx = 0; idx < total_frames; ++idx) {
                    const uint8_t* fh = w + WAL_HDR_SZ + idx * WAL_FRAME_SZ;
                    if (read_be32(fh + 8) != salt1 || read_be32(fh + 12) != salt2) break;
                    uint32_t commit_sz = read_be32(fh + 4);
                    if (commit_sz > 0) last_commit = idx + 1;
                }
                for (size_t idx = 0; idx < last_commit; ++idx) {
                    const uint8_t* fh = w + WAL_HDR_SZ + idx * WAL_FRAME_SZ;
                    uint32_t pgno = read_be32(fh);
                    if (pgno == 0 || pgno > 5000000) continue;
                    if (pgno > out.size() / PAGE_SZ) {
                        out.resize(size_t(pgno) * PAGE_SZ, 0);
                    }
                    decrypt_one(pgno, fh + WAL_FRAME_HDR_SZ, out.data() + (pgno - 1) * PAGE_SZ);
                }
            }
        }
    }

    BCryptDestroyKey(hKey);
    // In-memory sqlite3_deserialize does not support WAL journal mode (header[18..19] == 2)
    if (out.size() >= 24) {
        out[18] = 1;
        out[19] = 1;
        if (out[16] != 0x10 || out[17] != 0x00) {
            if (err) *err = "Decrypted page1 header invalid: " + bytes_to_hex(out.data() + 16, 8);
            return {};
        }
    }
    return out;
}

class MemSqliteDb {
public:
    MemSqliteDb() = default;
    ~MemSqliteDb() { close(); }
    MemSqliteDb(const MemSqliteDb&) = delete;
    MemSqliteDb& operator=(const MemSqliteDb&) = delete;
    MemSqliteDb(MemSqliteDb&& other) noexcept : db_(other.db_) { other.db_ = nullptr; }
    MemSqliteDb& operator=(MemSqliteDb&& other) noexcept {
        if (this != &other) {
            close();
            db_ = other.db_;
            other.db_ = nullptr;
        }
        return *this;
    }

    void close() {
        if (db_) {
            sqlite3_close(db_);
            db_ = nullptr;
        }
    }

    bool open_decrypted(const std::string& db_path, const std::vector<uint8_t>& raw_key, std::string* err = nullptr) {
        close();
        std::vector<uint8_t> plain = decrypt_sqlite_bytes(db_path, raw_key, err);
        if (plain.empty()) return false;

        if (sqlite3_open(":memory:", &db_) != SQLITE_OK) {
            if (err) *err = db_ ? sqlite3_errmsg(db_) : "sqlite3_open failed";
            close();
            return false;
        }
        void* buf = sqlite3_malloc64(plain.size());
        if (!buf) {
            if (err) *err = "sqlite3_malloc64 OOM";
            close();
            return false;
        }
        last_diag_ = "sz=" + std::to_string(plain.size()) +
                     " h0=" + bytes_to_hex(plain.data(), std::min<size_t>(32, plain.size())) +
                     (plain.size() >= 116 ? (" p1=" + bytes_to_hex(plain.data() + 100, 16)) : "");
        std::memcpy(buf, plain.data(), plain.size());
        int rc = sqlite3_deserialize(
            db_, "main", static_cast<unsigned char*>(buf),
            static_cast<sqlite3_int64>(plain.size()),
            static_cast<sqlite3_int64>(plain.size()),
            SQLITE_DESERIALIZE_FREEONCLOSE | SQLITE_DESERIALIZE_READONLY);
        if (rc != SQLITE_OK) {
            if (err) *err = sqlite3_errmsg(db_);
            close();
            return false;
        }
        return true;
    }

    sqlite3* handle() const { return db_; }
    bool is_open() const { return db_ != nullptr; }
    const std::string& last_diag() const { return last_diag_; }

private:
    sqlite3* db_ = nullptr;
    std::string last_diag_;
};

// ---------------------------------------------------------------------------
// Weixin.exe Master Key Extraction (WeChat 4.2.1.11)
// ---------------------------------------------------------------------------

struct MasterKeyResult {
    bool ok = false;
    std::string master_hex;
    uint32_t cfg_dword = 0;
    std::string wxid;
    std::string error;
};

inline bool find_weixin_module(DWORD pid, uintptr_t& out_base, DWORD& out_size, std::string& out_dll_path) {
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid);
    if (snap == INVALID_HANDLE_VALUE) return false;
    MODULEENTRY32W me{};
    me.dwSize = sizeof(me);
    bool found = false;
    if (Module32FirstW(snap, &me)) {
        do {
            std::string mod = wide_to_utf8(me.szModule);
            std::string lower = mod;
            std::transform(lower.begin(), lower.end(), lower.begin(), ::tolower);
            if (lower == "weixin.dll") {
                out_base = reinterpret_cast<uintptr_t>(me.modBaseAddr);
                out_size = me.modBaseSize;
                out_dll_path = wide_to_utf8(me.szExePath);
                found = true;
                break;
            }
        } while (Module32NextW(snap, &me));
    }
    CloseHandle(snap);
    return found;
}

inline std::vector<uint8_t> extract_movabs_xor_key(const std::string& dll_path) {
    static const std::vector<uint8_t> pattern = hex_to_bytes(
        "83ec404889d64889cb0f57c00f1142100f11024c8bb1c8020000"
        "4883b9d0020000107209488b9bb8020000eb074881c3b8020000"
        "4d85f60f880a0200004983fe10736d4c89761048c746180f0000"
        "000f10030f110648b8");
    static const char* verify_hex[3] = {"488944242048b8", "488944242848b8", "488944243048b8"};

    std::string dll_bytes = read_file_bytes(dll_path);
    if (dll_bytes.size() < pattern.size() + 80) return {};
    const auto* raw = reinterpret_cast<const uint8_t*>(dll_bytes.data());
    auto it = std::search(raw, raw + dll_bytes.size(), pattern.begin(), pattern.end());
    if (it == raw + dll_bytes.size()) return {};

    size_t off = static_cast<size_t>(it - raw) + pattern.size();
    size_t rem = dll_bytes.size() - off;
    std::string hex = bytes_to_hex(raw + off, std::min<size_t>(200, rem));
    std::string key_hex;
    for (int i = 0; i < 3; ++i) {
        if (hex.size() < 30 || hex.substr(16, 14) != verify_hex[i]) return {};
        key_hex += hex.substr(0, 16);
        hex = hex.substr(30);
    }
    if (hex.size() < 16) return {};
    key_hex += hex.substr(0, 16);
    return hex_to_bytes(key_hex);
}

inline MasterKeyResult extract_master_key_from_pid(DWORD pid) {
    MasterKeyResult res;
    uintptr_t base = 0;
    DWORD mod_size = 0;
    std::string dll_path;
    if (!find_weixin_module(pid, base, mod_size, dll_path) || !base || mod_size == 0 || mod_size >= 0x40000000) {
        res.error = "Weixin.dll module not found in process";
        return res;
    }
    HANDLE hProc = OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, FALSE, pid);
    if (!hProc) {
        res.error = "OpenProcess failed (code " + std::to_string(GetLastError()) + ")";
        return res;
    }

    auto read_mem = [&](uintptr_t addr, size_t n, std::vector<uint8_t>& out) -> bool {
        out.resize(n);
        SIZE_T br = 0;
        if (!ReadProcessMemory(hProc, reinterpret_cast<LPCVOID>(addr), out.data(), n, &br) || br != n) {
            out.clear();
            return false;
        }
        return true;
    };

    std::vector<uint8_t> image;
    if (!read_mem(base, mod_size, image)) {
        CloseHandle(hProc);
        res.error = "ReadProcessMemory(Weixin.dll) failed";
        return res;
    }

    const char* landmark = "global_config";
    constexpr size_t lm_len = 13;
    int64_t pos = -1;
    for (int64_t i = static_cast<int64_t>(image.size()) - 16; i >= 16; i -= 8) {
        if (read_le32(image.data() + i) == lm_len) {
            uint32_t cap = read_le32(image.data() + i + 8);
            if (cap && (cap | 0xFu) == 0xFu) {
                if (std::memcmp(image.data() + i - 16, landmark, lm_len) == 0) {
                    pos = i;
                    break;
                }
            }
        }
    }
    if (pos < 0) {
        CloseHandle(hProc);
        res.error = "global_config landmark not found";
        return res;
    }

    std::vector<uint8_t> buf;
    if (!read_mem(base + static_cast<uintptr_t>(pos) - CFG_PTR_BACK, 8, buf)) {
        CloseHandle(hProc);
        res.error = "Failed reading v18 ptr";
        return res;
    }
    uint64_t v18 = read_le64(buf.data());
    if (!read_mem(static_cast<uintptr_t>(v18) + CFG_OFFSET, 8, buf)) {
        CloseHandle(hProc);
        res.error = "Failed reading cfg ptr";
        return res;
    }
    uint64_t cfg = read_le64(buf.data());
    if (cfg < 0x10000 || cfg >= 0x800000000000ULL) {
        CloseHandle(hProc);
        res.error = "Invalid cfg pointer";
        return res;
    }

    if (read_mem(static_cast<uintptr_t>(cfg) + CFG_DWORD_OFF, 4, buf)) {
        res.cfg_dword = read_le32(buf.data());
    }

    auto read_remote_sso = [&](uintptr_t addr, bool as_str, std::vector<uint8_t>& out) -> bool {
        std::vector<uint8_t> sz_buf;
        if (!read_mem(addr + 16, 8, sz_buf)) return false;
        uint64_t sz = read_le64(sz_buf.data());
        if (sz == 0 || sz > 0x400) return false;
        std::vector<uint8_t> cap_buf;
        uint32_t cap = 0;
        if (read_mem(addr + 24, 4, cap_buf)) cap = read_le32(cap_buf.data());
        bool inline_sso = as_str ? (sz <= 15) : ((cap | 0xFu) == 0xFu);
        if (inline_sso) {
            return read_mem(addr, static_cast<size_t>(sz), out);
        }
        std::vector<uint8_t> ptr_buf;
        if (!read_mem(addr, 8, ptr_buf)) return false;
        uint64_t ptr = read_le64(ptr_buf.data());
        return read_mem(static_cast<uintptr_t>(ptr), static_cast<size_t>(sz), out);
    };

    std::vector<uint8_t> wxid_bytes;
    if (read_remote_sso(static_cast<uintptr_t>(cfg) + CFG_WXID_OFF, true, wxid_bytes)) {
        res.wxid.assign(reinterpret_cast<const char*>(wxid_bytes.data()), wxid_bytes.size());
    }

    std::vector<uint8_t> cipher;
    if (!read_remote_sso(static_cast<uintptr_t>(cfg) + CFG_CIPHER_OFF, false, cipher)) {
        CloseHandle(hProc);
        res.error = "Failed reading dbKey cipher";
        return res;
    }
    CloseHandle(hProc);

    std::vector<uint8_t> material = extract_movabs_xor_key(dll_path);
    if (material.empty() || material.size() != cipher.size()) {
        res.error = "Failed extracting movabs XOR material from Weixin.dll";
        return res;
    }
    std::vector<uint8_t> master(cipher.size());
    for (size_t i = 0; i < cipher.size(); ++i) {
        master[i] = cipher[i] ^ material[i];
    }
    res.master_hex = bytes_to_hex(master.data(), master.size());
    res.ok = true;
    return res;
}

// ---------------------------------------------------------------------------
// WCDB Config.Cipher Memory Scanner (WeChat 4.x Fallback) & Active Lock Check
// ---------------------------------------------------------------------------

inline std::vector<uintptr_t> scan_process_bytes(HANDLE hProc, const uint8_t* needle, size_t needle_len, size_t max_hits = 64) {
    std::vector<uintptr_t> hits;
    if (!hProc || needle_len == 0) return hits;
    MEMORY_BASIC_INFORMATION mbi{};
    uintptr_t addr = 0;
    const uintptr_t max_addr = 0x7FFFFFFFFFFFULL;
    while (addr < max_addr && hits.size() < max_hits) {
        if (VirtualQueryEx(hProc, reinterpret_cast<LPCVOID>(addr), &mbi, sizeof(mbi)) == 0) break;
        uintptr_t next_addr = reinterpret_cast<uintptr_t>(mbi.BaseAddress) + mbi.RegionSize;
        if (next_addr <= addr) break;
        addr = next_addr;

        if (mbi.State != MEM_COMMIT || mbi.RegionSize == 0 || mbi.RegionSize > 64 * 1024 * 1024) continue;
        DWORD prot = mbi.Protect & 0xFF;
        if (prot != PAGE_READWRITE && prot != PAGE_READONLY && prot != PAGE_WRITECOPY &&
            prot != PAGE_EXECUTE_READ && prot != PAGE_EXECUTE_READWRITE) {
            continue;
        }
        std::vector<uint8_t> buf(mbi.RegionSize);
        SIZE_T br = 0;
        if (!ReadProcessMemory(hProc, mbi.BaseAddress, buf.data(), mbi.RegionSize, &br) || br < needle_len) continue;

        const uint8_t* p = buf.data();
        const uint8_t* end = p + br;
        while (p < end && hits.size() < max_hits) {
            const uint8_t* f = std::search(p, end, needle, needle + needle_len);
            if (f == end) break;
            hits.push_back(reinterpret_cast<uintptr_t>(mbi.BaseAddress) + static_cast<size_t>(f - buf.data()));
            p = f + 1;
        }
    }
    return hits;
}

inline std::vector<std::vector<uint8_t>> collect_wcdb_key_candidates(DWORD pid) {
    static const char* kCipherName = "com.Tencent.WCDB.Config.Cipher";
    static const size_t kCipherNameLen = 30;
    static const std::vector<uint8_t> kXorMask = hex_to_bytes(
        "d2c7442458020000004889442450488b"
        "450048844c2448488944254048584c24");

    std::vector<std::vector<uint8_t>> out;
    HANDLE hProc = OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, FALSE, pid);
    if (!hProc) return out;

    auto read_exact = [&](uintptr_t addr, size_t n, std::vector<uint8_t>& buf) -> bool {
        buf.resize(n);
        SIZE_T br = 0;
        return ReadProcessMemory(hProc, reinterpret_cast<LPCVOID>(addr), buf.data(), n, &br) && br == n;
    };

    auto needles = scan_process_bytes(hProc, reinterpret_cast<const uint8_t*>(kCipherName), kCipherNameLen, 16);
    std::set<std::string> seen_hex;

    for (uintptr_t naddr : needles) {
        uint8_t pair[16];
        for (int i = 0; i < 8; ++i) pair[i] = static_cast<uint8_t>((naddr >> (i * 8)) & 0xFF);
        uint64_t nlen = kCipherNameLen;
        for (int i = 0; i < 8; ++i) pair[8 + i] = static_cast<uint8_t>((nlen >> (i * 8)) & 0xFF);

        auto qaddrs = scan_process_bytes(hProc, pair, 16, 64);
        for (uintptr_t qa : qaddrs) {
            std::vector<uint8_t> node;
            if (qa < 0x10 || !read_exact(qa - 0x10, 0x50, node)) continue;
            uint64_t ptr_in_node = read_le64(node.data() + 0x10);
            uint64_t len_in_node = read_le64(node.data() + 0x18);
            if (ptr_in_node != naddr || len_in_node != kCipherNameLen) continue;
            uint64_t config_ptr = read_le64(node.data() + 0x28);
            if (config_ptr < 0x10000 || config_ptr >= 0x800000000000ULL) continue;

            std::vector<uint8_t> obj;
            if (!read_exact(static_cast<uintptr_t>(config_ptr) + 0x88, 0x28, obj)) continue;
            uint64_t data_ptr = read_le64(obj.data() + 0x8);
            uint64_t data_len = read_le64(obj.data() + 0x10);
            if (data_len == 0 || data_len > 1024 || data_ptr < 0x10000 || data_ptr >= 0x800000000000ULL) continue;

            std::vector<uint8_t> blob;
            if (!read_exact(static_cast<uintptr_t>(data_ptr), static_cast<size_t>(data_len), blob)) continue;

            std::string decoded(blob.size(), '\0');
            for (size_t i = 0; i < blob.size(); ++i) {
                decoded[i] = static_cast<char>(blob[i] ^ kXorMask[i % kXorMask.size()]);
            }

            // Find x'<64..192 hex>' or X'<64..192 hex>'
            for (size_t i = 0; i + 67 <= decoded.size(); ++i) {
                if ((decoded[i] == 'x' || decoded[i] == 'X') && decoded[i + 1] == '\'') {
                    size_t j = i + 2;
                    while (j < decoded.size() && std::isxdigit(static_cast<unsigned char>(decoded[j]))) ++j;
                    if (j < decoded.size() && decoded[j] == '\'' && (j - (i + 2)) >= 64) {
                        std::string hex = decoded.substr(i + 2, j - (i + 2));
                        if (hex.size() >= 96) {
                            std::string k48 = hex.substr(0, 96);
                            if (seen_hex.insert(k48).second) {
                                auto b48 = hex_to_bytes(k48);
                                if (b48.size() == 48) out.push_back(std::move(b48));
                            }
                        }
                        std::string k32 = hex.substr(0, 64);
                        if (seen_hex.insert(k32).second) {
                            auto b32 = hex_to_bytes(k32);
                            if (b32.size() == 32) out.push_back(std::move(b32));
                        }
                    }
                }
            }
        }
    }

    CloseHandle(hProc);
    return out;
}

inline bool verify_key_for_db(const std::string& db_path, const std::vector<uint8_t>& raw_key) {
    HANDLE hf = CreateFileW(utf8_to_wide(db_path).c_str(), GENERIC_READ,
                            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                            nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (hf == INVALID_HANDLE_VALUE) return false;
    uint8_t page1[PAGE_SZ]{};
    DWORD br = 0;
    BOOL ok = ReadFile(hf, page1, PAGE_SZ, &br, nullptr);
    CloseHandle(hf);
    if (!ok || br < PAGE_SZ) return false;
    return verify_enc_key(raw_key, page1, PAGE_SZ);
}

inline bool is_account_dir_active(const std::string& account_dir) {
    static const wchar_t* locks[] = {
        L"db_storage\\message\\message_resource.db-wal",
        L"db_storage\\message\\media_1.db",
        L"db_storage\\message\\message_0.db",
        L"db_storage\\message\\message_0.db-shm",
        L"db_storage\\contact\\contact.db",
        L"db_storage\\contact\\contact.db-shm",
        L"db_storage\\session\\session.db-shm"
    };
    fs::path base(utf8_to_wide(account_dir));
    for (const wchar_t* rel : locks) {
        fs::path p = base / rel;
        std::error_code ec;
        if (!fs::exists(p, ec)) continue;
        HANDLE hf = CreateFileW(p.wstring().c_str(), GENERIC_READ, 0 /* exclusive */,
                                nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
        if (hf == INVALID_HANDLE_VALUE) {
            if (GetLastError() == ERROR_SHARING_VIOLATION) return true;
        } else {
            CloseHandle(hf);
        }
    }
    return false;
}

// ---------------------------------------------------------------------------
// WeChat Directory & Account Discovery
// ---------------------------------------------------------------------------

inline bool has_account_dirs(const std::string& dir) {
    if (dir.empty()) return false;
    std::error_code ec;
    fs::path p(utf8_to_wide(dir));
    if (!fs::is_directory(p, ec)) return false;
    for (const auto& entry : fs::directory_iterator(p, ec)) {
        if (!entry.is_directory(ec)) continue;
        std::string name = wide_to_utf8(entry.path().filename().wstring());
        if (!name.empty() && name[0] == '.') continue;
        if (fs::is_directory(entry.path() / L"db_storage", ec)) return true;
    }
    return false;
}

inline std::vector<std::string> list_account_dirs(const std::string& dir) {
    std::vector<std::string> out;
    if (dir.empty()) return out;
    std::error_code ec;
    fs::path p(utf8_to_wide(dir));
    if (!fs::is_directory(p, ec)) return out;
    for (const auto& entry : fs::directory_iterator(p, ec)) {
        if (!entry.is_directory(ec)) continue;
        if (fs::is_directory(entry.path() / L"db_storage", ec)) {
            out.push_back(wide_to_utf8(entry.path().wstring()));
        }
    }
    std::sort(out.begin(), out.end());
    return out;
}

inline std::string reg_read_string(HKEY root, const wchar_t* subkey, const wchar_t* value) {
    HKEY hk = nullptr;
    if (RegOpenKeyExW(root, subkey, 0, KEY_READ, &hk) != ERROR_SUCCESS) return "";
    wchar_t buf[1024]{};
    DWORD sz = sizeof(buf);
    DWORD type = 0;
    std::string res;
    if (RegQueryValueExW(hk, value, nullptr, &type, reinterpret_cast<LPBYTE>(buf), &sz) == ERROR_SUCCESS &&
        (type == REG_SZ || type == REG_EXPAND_SZ)) {
        res = wide_to_utf8(buf);
    }
    RegCloseKey(hk);
    return res;
}

struct WeChatDirInfo {
    std::string dir;
    std::string source; // "manual", "registry", "scan", "none"
    std::vector<std::string> tried;
};

inline WeChatDirInfo detect_wechat_dir(const std::string& manual_dir = "") {
    WeChatDirInfo info;
    auto try_candidate = [&](const std::string& path, const std::string& src) -> bool {
        if (path.empty()) return false;
        std::string norm = trim(path);
        if (std::find(info.tried.begin(), info.tried.end(), norm) == info.tried.end()) {
            info.tried.push_back(norm);
        }
        if (has_account_dirs(norm)) {
            info.dir = norm;
            info.source = src;
            return true;
        }
        return false;
    };

    if (!manual_dir.empty()) {
        if (try_candidate(manual_dir, "manual")) return info;
        // Also check common subdirs under manual_dir
        static const char* subs[] = {"xwechat_files", "WeChat Files"};
        for (const char* s : subs) {
            std::string sub = wide_to_utf8(fs::path(utf8_to_wide(manual_dir)) / utf8_to_wide(s));
            if (try_candidate(sub, "manual")) return info;
        }
    }

    // Registry checks (WeChat 3.x / 4.x)
    std::string reg1 = reg_read_string(HKEY_CURRENT_USER, L"Software\\Tencent\\WeChat", L"FileSavePath");
    if (!reg1.empty() && reg1 != "MyDocument:") {
        if (try_candidate(reg1, "registry")) return info;
        if (try_candidate(wide_to_utf8(fs::path(utf8_to_wide(reg1)) / L"WeChat Files"), "registry")) return info;
        if (try_candidate(wide_to_utf8(fs::path(utf8_to_wide(reg1)) / L"xwechat_files"), "registry")) return info;
    }

    // Documents / UserProfile / AppData
    wchar_t appdata[MAX_PATH]{};
    if (SHGetFolderPathW(nullptr, CSIDL_APPDATA, nullptr, 0, appdata) == S_OK) {
        fs::path ap(appdata);
        // WeChat 4.x stores custom FileSavePath in %APPDATA%\Tencent\xwechat\config\*.ini
        fs::path cfg_dir = ap / L"Tencent" / L"xwechat" / L"config";
        std::error_code ec;
        if (fs::is_directory(cfg_dir, ec)) {
            for (const auto& entry : fs::directory_iterator(cfg_dir, ec)) {
                if (entry.path().extension() == L".ini") {
                    std::string ini_val = trim(read_file_bytes(wide_to_utf8(entry.path().wstring())));
                    if (!ini_val.empty()) {
                        if (try_candidate(ini_val, "xwechat_ini")) return info;
                        for (const char* sub : {"xwechat_files", "WeChat Files", "微信文件"}) {
                            std::string cand = wide_to_utf8((fs::path(utf8_to_wide(ini_val)) / utf8_to_wide(sub)).wstring());
                            if (try_candidate(cand, "xwechat_ini")) return info;
                        }
                    }
                }
            }
        }
        for (const wchar_t* name : {L"Tencent\\xwechat\\xwechat_files", L"Tencent\\WeChat\\WeChat Files"}) {
            if (try_candidate(wide_to_utf8((ap / name).wstring()), "scan")) return info;
        }
    }

    wchar_t docs[MAX_PATH]{};
    if (SHGetFolderPathW(nullptr, CSIDL_PERSONAL, nullptr, 0, docs) == S_OK) {
        fs::path dp(docs);
        for (const wchar_t* name : {L"xwechat_files", L"WeChat Files", L"微信文件"}) {
            if (try_candidate(wide_to_utf8((dp / name).wstring()), "scan")) return info;
        }
    }

    // Scan drive roots C..Z
    DWORD mask = GetLogicalDrives();
    for (int d = 0; d < 26; ++d) {
        if (!(mask & (1u << d))) continue;
        std::wstring root(1, static_cast<wchar_t>(L'A' + d));
        root += L":\\";
        fs::path rp(root);
        for (const wchar_t* name : {L"xwechat_files", L"WeChat Files", L"微信文件", L"wechat_files",
                                    L"Tencent\\xwechat_files", L"Tencent\\WeChat Files"}) {
            if (try_candidate(wide_to_utf8((rp / name).wstring()), "scan")) return info;
        }
    }

    info.source = "none";
    return info;
}

// ---------------------------------------------------------------------------
// Live Process Enumeration & Account State
// ---------------------------------------------------------------------------

struct LiveWeixinProc {
    DWORD pid = 0;
    std::string wxid;
    std::string master_hex;
};

inline std::vector<DWORD> find_weixin_pids() {
    std::vector<DWORD> pids;
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return pids;
    PROCESSENTRY32W pe{};
    pe.dwSize = sizeof(pe);
    if (Process32FirstW(snap, &pe)) {
        do {
            std::string exe = wide_to_utf8(pe.szExeFile);
            std::transform(exe.begin(), exe.end(), exe.begin(), ::tolower);
            if (exe == "weixin.exe" || exe == "wechat.exe") {
                pids.push_back(pe.th32ProcessID);
            }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
    return pids;
}

class KeyCache {
public:
    explicit KeyCache(std::string data_dir) : path_(wide_to_utf8(fs::path(utf8_to_wide(data_dir)) / L"keys.json")) {
        load();
    }

    std::string get_key(const std::string& wxid) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = keys_.find(wxid);
        return it == keys_.end() ? "" : it->second;
    }

    void set_key(const std::string& wxid, const std::string& master_hex) {
        if (wxid.empty() || master_hex.empty()) return;
        std::lock_guard<std::mutex> lk(mu_);
        if (keys_[wxid] == master_hex) return;
        keys_[wxid] = master_hex;
        save_locked();
    }

private:
    void load() {
        std::string raw = read_file_bytes(path_);
        if (raw.empty()) return;
        if (raw.rfind("dpapi1:", 0) == 0) {
            raw = dpapi_unprotect_b64(raw.substr(7));
        }
        if (raw.empty()) return;
        try {
            json j = json::parse(raw);
            if (j.is_object()) {
                for (auto it = j.begin(); it != j.end(); ++it) {
                    if (it.value().is_string()) {
                        keys_[it.key()] = it.value().get<std::string>();
                    }
                }
            }
        } catch (...) {}
    }

    void save_locked() {
        json j = json::object();
        for (const auto& [k, v] : keys_) j[k] = v;
        std::string payload = j.dump(2);
        std::string enc = dpapi_protect_b64(payload);
        std::string out = enc.empty() ? payload : ("dpapi1:" + enc);
        write_file_atomic(path_, out);
    }

    std::mutex mu_;
    std::string path_;
    std::map<std::string, std::string> keys_;
};

// ---------------------------------------------------------------------------
// Contacts & Groups Enumeration + Validation
// ---------------------------------------------------------------------------

struct ContactItem {
    std::string kind; // "group" or "friend"
    std::string username;
    std::string name;
    std::string nick_name;
    std::string remark;
    std::string alias;
    int member_count = 0;
    bool locatable = true;
    std::string locatable_reason;
};

inline bool is_system_account(const std::string& u) {
    static const std::unordered_set<std::string> kSys = {
        "fmessage", "medianote", "notifymessage", "qqmail", "qqsafe",
        "floatbottle", "newsapp", "masssend", "voipnotify", "voipinvitemsg",
        "lockmicromsg", "brandsessionholder", "brandservicesessionholder",
        "opencustomerservicemsg", "tmessage", "qmessage", "weapp", "xwechat", "weclaw"
    };
    return kSys.count(u) > 0;
}

inline std::string col_text(sqlite3_stmt* st, int col) {
    const unsigned char* txt = sqlite3_column_text(st, col);
    return txt ? reinterpret_cast<const char*>(txt) : "";
}

inline bool load_contacts_from_db(const std::string& account_dir,
                                  const std::string& wxid,
                                  const std::string& master_hex,
                                  std::vector<ContactItem>& out_groups,
                                  std::vector<ContactItem>& out_friends,
                                  std::string* err = nullptr) {
    out_groups.clear();
    out_friends.clear();
    std::vector<uint8_t> key = hex_to_bytes(master_hex);
    if (key.empty()) {
        if (err) *err = "Missing master key for " + wxid;
        return false;
    }

    std::string contact_db_path = wide_to_utf8(
        fs::path(utf8_to_wide(account_dir)) / L"db_storage" / L"contact" / L"contact.db");
    MemSqliteDb db;
    if (!db.open_decrypted(contact_db_path, key, err)) {
        return false;
    }

    // 1. Enumerate groups
    struct RoomRow {
        int64_t id;
        std::string username;
        std::string owner;
    };
    std::vector<RoomRow> rooms;
    {
        sqlite3_stmt* st = nullptr;
        int rc = sqlite3_prepare_v2(db.handle(), "SELECT id, username, owner FROM chat_room", -1, &st, nullptr);
        if (rc != SQLITE_OK) {
            if (err) {
                *err = std::string("SQLite prepare chat_room failed: ") + sqlite3_errmsg(db.handle()) + " [" + db.last_diag() + "]";
            }
            return false;
        }
        while (sqlite3_step(st) == SQLITE_ROW) {
            rooms.push_back({sqlite3_column_int64(st, 0), col_text(st, 1), col_text(st, 2)});
        }
        sqlite3_finalize(st);
    }

    std::unordered_map<std::string, std::pair<std::string, std::string>> room_meta;
    {
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db.handle(),
                               "SELECT username, nick_name, remark FROM contact WHERE username LIKE '%@chatroom'",
                               -1, &st, nullptr) == SQLITE_OK) {
            while (sqlite3_step(st) == SQLITE_ROW) {
                room_meta[col_text(st, 0)] = {col_text(st, 1), col_text(st, 2)};
            }
            sqlite3_finalize(st);
        }
    }

    std::unordered_map<int64_t, int> room_counts;
    {
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db.handle(),
                               "SELECT room_id, COUNT(*) AS n FROM chatroom_member GROUP BY room_id",
                               -1, &st, nullptr) == SQLITE_OK) {
            while (sqlite3_step(st) == SQLITE_ROW) {
                room_counts[sqlite3_column_int64(st, 0)] = sqlite3_column_int(st, 1);
            }
            sqlite3_finalize(st);
        }
    }

    for (const auto& rm : rooms) {
        if (rm.username.empty()) continue;
        auto it = room_meta.find(rm.username);
        std::string nick = (it != room_meta.end()) ? it->second.first : "";
        std::string remark = (it != room_meta.end()) ? it->second.second : "";
        std::string disp = !trim(remark).empty() ? trim(remark) : (!trim(nick).empty() ? trim(nick) : rm.username);

        ContactItem item;
        item.kind = "group";
        item.username = rm.username;
        item.name = disp;
        item.nick_name = nick;
        item.remark = remark;
        item.member_count = room_counts.count(rm.id) ? room_counts[rm.id] : 0;
        if (trim(remark).empty() && trim(nick).empty()) {
            item.locatable = false;
            item.locatable_reason = "缺少可用显示名（仅原始ID或为空）";
        }
        out_groups.push_back(std::move(item));
    }

    // 2. Enumerate friends (local_type = 1)
    {
        const char* friend_sql =
            "SELECT username, nick_name, remark, alias FROM contact "
            "WHERE local_type = 1 "
            "AND username IS NOT NULL AND username != '' "
            "AND username NOT LIKE '%@chatroom' "
            "AND username NOT LIKE '%@openim' "
            "AND username NOT LIKE 'gh_%' "
            "AND delete_flag = 0";
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db.handle(), friend_sql, -1, &st, nullptr) == SQLITE_OK) {
            while (sqlite3_step(st) == SQLITE_ROW) {
                std::string uname = col_text(st, 0);
                if (uname == wxid || is_system_account(uname)) continue;
                std::string nick = col_text(st, 1);
                std::string remark = col_text(st, 2);
                std::string alias = col_text(st, 3);
                std::string disp = !trim(remark).empty() ? trim(remark)
                                  : (!trim(nick).empty() ? trim(nick) : uname);
                ContactItem item;
                item.kind = "friend";
                item.username = uname;
                item.name = disp;
                item.nick_name = nick;
                item.remark = remark;
                item.alias = alias;
                if (trim(remark).empty() && trim(nick).empty()) {
                    item.locatable = false;
                    item.locatable_reason = "缺少可用显示名（仅原始ID或为空）";
                }
                out_friends.push_back(std::move(item));
            }
            sqlite3_finalize(st);
        }
    }

    auto cmp = [](const ContactItem& a, const ContactItem& b) {
        return a.name < b.name;
    };
    std::sort(out_groups.begin(), out_groups.end(), cmp);
    std::sort(out_friends.begin(), out_friends.end(), cmp);
    return true;
}

inline json contact_to_json(const ContactItem& c) {
    return json{
        {"kind", c.kind},
        {"username", c.username},
        {"name", c.name},
        {"nick_name", c.nick_name},
        {"remark", c.remark},
        {"alias", c.alias},
        {"member_count", c.member_count},
        {"locatable", c.locatable},
        {"locatable_reason", c.locatable_reason}
    };
}

} // namespace wxdb
} // namespace wcs
