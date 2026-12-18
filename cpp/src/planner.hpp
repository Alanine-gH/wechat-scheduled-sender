#pragma once

#include "common.hpp"
#include "settings.hpp"

#include <bcrypt.h>
#include <algorithm>
#include <cstdint>
#include <ctime>
#include <map>
#include <mutex>
#include <random>
#include <set>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

namespace wcs {

struct ParsedMessages {
    std::string text;
    std::vector<std::string> messages;
    int count = 0;
    std::string mode = "line";
};

inline std::vector<std::string> split_lines_normalized(const std::string& text) {
    std::vector<std::string> lines;
    std::string cur;
    cur.reserve(256);
    for (size_t i = 0; i < text.size(); ++i) {
        char c = text[i];
        if (c == '\r') {
            if (i + 1 < text.size() && text[i + 1] == '\n') ++i;
            lines.push_back(std::move(cur));
            cur.clear();
        } else if (c == '\n') {
            lines.push_back(std::move(cur));
            cur.clear();
        } else {
            cur.push_back(c);
        }
    }
    lines.push_back(std::move(cur));
    return lines;
}

inline ParsedMessages parse_messages(const std::string& text, const std::string& mode_in = "") {
    ParsedMessages res;
    res.text = text;
    auto lines = split_lines_normalized(text);
    std::string mode = mode_in;
    if (mode != "line" && mode != "separator") {
        bool has_sep = false;
        for (const auto& ln : lines) {
            if (trim(ln) == "---") {
                has_sep = true;
                break;
            }
        }
        mode = has_sep ? "separator" : "line";
    }
    res.mode = mode;

    if (mode == "line") {
        for (const auto& ln : lines) {
            std::string t = trim(ln);
            if (t.empty() || t[0] == '#') continue;
            res.messages.push_back(ln);
        }
    } else {
        std::vector<std::string> buf;
        auto flush_buf = [&]() {
            if (buf.empty()) return;
            std::string joined;
            for (size_t i = 0; i < buf.size(); ++i) {
                if (i > 0) joined.push_back('\n');
                joined += buf[i];
            }
            // strip leading/trailing newlines
            while (!joined.empty() && joined.front() == '\n') joined.erase(joined.begin());
            while (!joined.empty() && joined.back() == '\n') joined.pop_back();
            if (!trim(joined).empty()) {
                res.messages.push_back(std::move(joined));
            }
            buf.clear();
        };
        for (const auto& ln : lines) {
            if (trim(ln) == "---") {
                flush_buf();
            } else {
                buf.push_back(ln);
            }
        }
        flush_buf();
    }
    res.count = static_cast<int>(res.messages.size());
    return res;
}

struct TargetEntry {
    std::string name;
    std::string username;
    std::string kind;
};

inline std::vector<TargetEntry> normalize_targets(const json& arr) {
    std::vector<TargetEntry> out;
    if (!arr.is_array()) return out;
    for (const auto& t : arr) {
        TargetEntry e;
        if (t.is_object()) {
            e.name = trim(t.value("name", t.value("target", "")));
            e.username = trim(t.value("username", ""));
            e.kind = trim(t.value("kind", ""));
        } else if (t.is_string()) {
            e.name = trim(t.get<std::string>());
        }
        if (!e.name.empty()) out.push_back(std::move(e));
    }
    return out;
}

inline uint64_t seed_from_string(const std::string& s) {
    uint64_t h = 14695981039346656037ULL;
    for (unsigned char c : s) {
        h ^= c;
        h *= 1099511628211ULL;
    }
    return h;
}

inline json build_plan(
    const std::vector<std::string>& messages,
    const std::vector<TargetEntry>& entries,
    std::string seed_date = "",
    int rounds = 1,
    int per_round = 0,
    int interval_min = 10,
    int interval_max = 30,
    const json& media_by_target = json::object(),
    bool media_first = true,
    std::string* err = nullptr) {

    if (interval_min < 1 || interval_min > 36000 || interval_max < 1 || interval_max > 36000) {
        if (err) *err = "interval_min and interval_max must be between 1 and 36000 seconds";
        return json();
    }
    if (interval_min > interval_max) {
        if (err) *err = "interval_min cannot be greater than interval_max";
        return json();
    }
    int i_min = interval_min;
    int i_max = interval_max;
    if (seed_date.empty()) seed_date = now_date_ymd();
    rounds = std::max(1, rounds);
    if (per_round <= 0) {
        per_round = std::max(1, static_cast<int>(entries.size()));
    }

    std::mt19937_64 rng(seed_from_string(seed_date));
    std::mt19937_64 delay_rng(seed_from_string(seed_date + "|delay"));
    std::uniform_int_distribution<int> delay_dist(i_min, i_max);

    json plan_rounds = json::array();
    bool first_send = true;
    int total_messages = 0;
    int media_count = 0;
    int64_t total_wait_seconds = 0;
    std::set<std::string> covered_targets;

    for (int r = 1; r <= rounds; ++r) {
        std::vector<std::string> picked;
        if (messages.empty()) {
            if (media_by_target.is_object() && !media_by_target.empty() && per_round > 0) {
                picked.assign(static_cast<size_t>(per_round), "");
            }
        } else if (static_cast<int>(messages.size()) >= per_round) {
            std::vector<size_t> idx(messages.size());
            for (size_t i = 0; i < idx.size(); ++i) idx[i] = i;
            std::shuffle(idx.begin(), idx.end(), rng);
            for (int i = 0; i < per_round; ++i) {
                picked.push_back(messages[idx[i]]);
            }
        } else {
            std::uniform_int_distribution<size_t> mdist(0, messages.size() - 1);
            for (int i = 0; i < per_round; ++i) {
                picked.push_back(messages[mdist(rng)]);
            }
        }

        json pairs = json::array();
        if (!entries.empty()) {
            std::mt19937_64 rng2(seed_from_string(seed_date + "|" + std::to_string(r)));
            std::uniform_int_distribution<size_t> tdist(0, entries.size() - 1);
            size_t start = tdist(rng2);
            for (size_t i = 0; i < picked.size(); ++i) {
                const auto& entry = entries[(start + i) % entries.size()];
                int wait = 0;
                if (first_send) {
                    first_send = false;
                } else {
                    wait = delay_dist(delay_rng);
                }
                total_wait_seconds += wait;

                std::string media_path;
                if (media_by_target.is_object()) {
                    const json* pool = nullptr;
                    if (!entry.username.empty() && media_by_target.contains(entry.username) &&
                        media_by_target[entry.username].is_array() && !media_by_target[entry.username].empty()) {
                        pool = &media_by_target[entry.username];
                    } else if (media_by_target.contains(entry.name) &&
                               media_by_target[entry.name].is_array() && !media_by_target[entry.name].empty()) {
                        pool = &media_by_target[entry.name];
                    }
                    if (pool) {
                        size_t m_idx = static_cast<size_t>(r - 1) % pool->size();
                        if ((*pool)[m_idx].is_string()) {
                            media_path = (*pool)[m_idx].get<std::string>();
                            if (!media_path.empty()) ++media_count;
                        }
                    }
                }

                covered_targets.insert(entry.username.empty() ? entry.name : entry.username);
                ++total_messages;
                pairs.push_back(json{
                    {"target", entry.name},
                    {"username", entry.username},
                    {"kind", entry.kind},
                    {"text", picked[i]},
                    {"media_path", media_path},
                    {"wait_seconds", wait}
                });
            }
        }

        int round_wait = 0;
        std::vector<std::string> round_msgs;
        for (const auto& pr : pairs) {
            round_wait += pr.value("wait_seconds", 0);
            round_msgs.push_back(pr.value("text", ""));
        }
        plan_rounds.push_back(json{
            {"round", r},
            {"index", r},
            {"delay_seconds", round_wait},
            {"count", static_cast<int>(pairs.size())},
            {"messages", std::move(round_msgs)},
            {"pairs", std::move(pairs)}
        });
    }

    return json{
        {"mode", "rounds"},
        {"seed_date", seed_date},
        {"rounds", rounds},
        {"per_round", per_round},
        {"interval_min", i_min},
        {"interval_max", i_max},
        {"total_messages", total_messages},
        {"target_count", static_cast<int>(entries.size())},
        {"estimated_seconds", total_wait_seconds},
        {"media_count", media_count},
        {"media_first", media_first},
        {"target_coverage", static_cast<int>(covered_targets.size())},
        {"total_wait_seconds", total_wait_seconds},
        {"round_plans", plan_rounds},
        {"assignments", plan_rounds},
        {"plan", std::move(plan_rounds)}
    };
}

// ---------------------------------------------------------------------------
// Failure Queue (data/failures.json)
// ---------------------------------------------------------------------------

inline std::string sha1_hex16(const std::string& s) {
    BCRYPT_ALG_HANDLE hAlg = nullptr;
    BCRYPT_HASH_HANDLE hHash = nullptr;
    uint8_t digest[20]{};
    bool ok = false;
    if (BCryptOpenAlgorithmProvider(&hAlg, BCRYPT_SHA1_ALGORITHM, nullptr, 0) == 0) {
        if (BCryptCreateHash(hAlg, &hHash, nullptr, 0, nullptr, 0, 0) == 0) {
            if (BCryptHashData(hHash, reinterpret_cast<PUCHAR>(const_cast<char*>(s.data())),
                               static_cast<ULONG>(s.size()), 0) == 0 &&
                BCryptFinishHash(hHash, digest, sizeof(digest), 0) == 0) {
                ok = true;
            }
            BCryptDestroyHash(hHash);
        }
        BCryptCloseAlgorithmProvider(hAlg, 0);
    }
    if (!ok) {
        uint64_t h = seed_from_string(s);
        char buf[17];
        snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(h));
        return std::string(buf);
    }
    static const char* kHex = "0123456789abcdef";
    std::string out;
    out.reserve(16);
    for (int i = 0; i < 8; ++i) {
        out.push_back(kHex[(digest[i] >> 4) & 0xF]);
        out.push_back(kHex[digest[i] & 0xF]);
    }
    return out;
}

class FailureQueue {
public:
    explicit FailureQueue(std::string data_dir)
        : path_(wide_to_utf8(fs::path(utf8_to_wide(data_dir)) / L"failures.json")) {}

    static std::string key_of(const std::string& target, const std::string& kind,
                              const std::string& text, const std::string& media_path = "",
                              const std::string& account = "") {
        std::string acc = trim(account);
        std::string raw;
        if (!acc.empty()) raw += acc + "|";
        raw += target + "|" + kind + "|" + media_path + "|" + trim(text);
        return sha1_hex16(raw);
    }

    json load() {
        std::lock_guard<std::mutex> lk(mu_);
        return load_locked();
    }

    void add(const std::string& target, const std::string& kind, const std::string& text,
             const std::string& media_path = "", const std::string& username = "",
             const std::string& error = "", const std::string& account = "") {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_locked();
        json& items = d["items"];
        std::string k = key_of(target, kind, text, media_path, account);
        int64_t now = static_cast<int64_t>(std::time(nullptr));
        if (items.contains(k) && items[k].is_object()) {
            json& rec = items[k];
            rec["attempts"] = rec.value("attempts", 1) + 1;
            rec["last_error"] = error;
            rec["updated_at"] = now;
            rec["resolved"] = false;
        } else {
            items[k] = json{
                {"key", k},
                {"account", trim(account)},
                {"target", target},
                {"username", username},
                {"kind", kind},
                {"text", text},
                {"media_path", media_path},
                {"attempts", 1},
                {"last_error", error},
                {"created_at", now},
                {"updated_at", now},
                {"resolved", false}
            };
        }
        // Trim if > 500 entries
        if (items.size() > 500) {
            std::vector<std::pair<int64_t, std::string>> order;
            for (auto it = items.begin(); it != items.end(); ++it) {
                order.emplace_back(it.value().value("updated_at", int64_t(0)), it.key());
            }
            std::sort(order.begin(), order.end());
            size_t to_del = items.size() - 500;
            for (size_t i = 0; i < to_del; ++i) {
                items.erase(order[i].second);
            }
        }
        save_locked(d);
    }

    void resolve(const std::string& target, const std::string& kind, const std::string& text,
                 const std::string& media_path = "", const std::string& account = "") {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_locked();
        json& items = d["items"];
        std::string k = key_of(target, kind, text, media_path, account);
        if (items.contains(k) && items[k].is_object()) {
            items[k]["resolved"] = true;
            items[k]["updated_at"] = static_cast<int64_t>(std::time(nullptr));
            save_locked(d);
        }
    }

    int clear_resolved() {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_locked();
        json& items = d["items"];
        std::vector<std::string> del_keys;
        for (auto it = items.begin(); it != items.end(); ++it) {
            if (it.value().value("resolved", false)) {
                del_keys.push_back(it.key());
            }
        }
        for (const auto& k : del_keys) items.erase(k);
        if (!del_keys.empty()) save_locked(d);
        return static_cast<int>(del_keys.size());
    }

    json summary(const std::string& account = "") {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_locked();
        json items = json::array();
        int pending = 0;
        int resolved = 0;
        std::set<std::string> pending_targets;
        for (auto it = d["items"].begin(); it != d["items"].end(); ++it) {
            const auto& rec = it.value();
            if (!account.empty()) {
                std::string ra = rec.value("account", "");
                if (!ra.empty() && ra != account) continue;
            }
            if (rec.value("resolved", false)) {
                ++resolved;
            } else {
                ++pending;
                pending_targets.insert(rec.value("target", ""));
                items.push_back(rec);
            }
        }
        std::sort(items.begin(), items.end(), [](const json& a, const json& b) {
            return a.value("updated_at", int64_t(0)) > b.value("updated_at", int64_t(0));
        });
        return json{
            {"pending", pending},
            {"resolved", resolved},
            {"target_count", static_cast<int>(pending_targets.size())},
            {"items", std::move(items)}
        };
    }

private:
    json load_locked() {
        std::string raw = read_file_bytes(path_);
        if (!raw.empty()) {
            try {
                json j = json::parse(raw);
                if (j.is_object()) {
                    if (!j.contains("items") || !j["items"].is_object()) {
                        j["items"] = json::object();
                    }
                    return j;
                }
            } catch (...) {}
        }
        return json{{"items", json::object()}};
    }

    void save_locked(const json& d) {
        write_file_atomic(path_, d.dump(2));
    }

    std::mutex mu_;
    std::string path_;
};

} // namespace wcs
