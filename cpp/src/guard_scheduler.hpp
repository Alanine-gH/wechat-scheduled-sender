#pragma once

#include "common.hpp"
#include "settings.hpp"

#include <algorithm>
#include <chrono>
#include <ctime>
#include <fstream>
#include <mutex>
#include <sstream>
#include <string>
#include <vector>

namespace wcs {

namespace guard {

inline std::string sentence_of(const std::string& text, size_t pos) {
    static const char* seps[] = {"。", "！", "？", "!", "?", "；", ";", "\n"};
    size_t start = 0;
    size_t end = text.size();
    for (const char* sp : seps) {
        size_t slen = std::strlen(sp);
        size_t p = text.rfind(sp, pos);
        if (p != std::string::npos && p + slen > start) start = p + slen;
        size_t q = text.find(sp, pos);
        if (q != std::string::npos && q + slen < end) end = q + slen;
    }
    return text.substr(start, end - start);
}

inline bool contains_any(const std::string& hay, const std::vector<const char*>& needles) {
    for (const char* n : needles) {
        if (hay.find(n) != std::string::npos) return true;
    }
    return false;
}

inline json check_compliance(const std::string& text) {
    static const std::vector<const char*> kBlock = {
        "粮贩子也能开", "粮贩也能开", "贩子也能开", "经纪人可以操作",
        "经纪人能开", "给经纪人开", "开给经纪人", "向经纪人开票",
        "粮贩子可开", "谁都能开", "不看自产",
        "票货分离", "无票货", "空开", "只开票不发货", "纯开票", "光开票",
        "虚开", "代开发票", "发票代开", "买卖发票", "买发票", "卖发票",
        "过票", "洗票", "资金回流",
        "包过", "保过", "保证通过", "一定能开", "百分百通过", "稳过",
        "内部关系", "找关系", "走后门", "内部渠道", "有门路",
        "不会被查", "查不到", "规避稽查", "躲过稽查", "不用备案", "无需备案",
        "不用建账", "无需台账", "绕开监管"
    };
    static const std::vector<const char*> kWarn = {
        "一定可以", "一定能开", "一定能办", "绝对可以", "绝对没问题",
        "绝对能办", "百分百", "100%", "保过", "包过", "保证能",
        "内部价", "内部指标", "灵活处理", "变通处理", "特殊渠道",
        "特殊办法", "不查", "没人管", "放心开", "放心办", "稳妥办理",
        "特殊操作"
    };
    static const std::vector<const char*> kMarkers = {
        "违规", "违法", "不合法", "不得", "禁止", "严禁", "不能", "不可",
        "切勿", "不要", "不许", "红线", "即属于", "属于违", "行不通",
        "不可行", "风险极高", "预警", "稽查", "核查", "查处", "处罚",
        "定性", "留存", "留存期", "必须", "应当", "要求"
    };

    std::vector<std::string> block_hits;
    std::vector<std::string> warn_hits;

    for (const char* w : kBlock) {
        size_t pos = text.find(w);
        if (pos != std::string::npos) {
            std::string sent = sentence_of(text, pos);
            if (contains_any(sent, kMarkers)) {
                warn_hits.push_back(w);
            } else {
                block_hits.push_back(w);
            }
        }
    }
    for (const char* w : kWarn) {
        if (text.find(w) != std::string::npos) {
            if (std::find(block_hits.begin(), block_hits.end(), w) == block_hits.end() &&
                std::find(warn_hits.begin(), warn_hits.end(), w) == warn_hits.end()) {
                warn_hits.push_back(w);
            }
        }
    }

    std::string level = !block_hits.empty() ? "block" : (!warn_hits.empty() ? "warn" : "pass");
    return json{
        {"level", level},
        {"block", block_hits},
        {"warn", warn_hits}
    };
}

} // namespace guard

namespace housekeeping {

inline int64_t parse_ymd_epoch(const std::string& ymd) {
    if (ymd.size() != 8) return 0;
    for (char c : ymd) if (c < '0' || c > '9') return 0;
    std::tm tm{};
    tm.tm_year = std::stoi(ymd.substr(0, 4)) - 1900;
    tm.tm_mon = std::stoi(ymd.substr(4, 2)) - 1;
    tm.tm_mday = std::stoi(ymd.substr(6, 2));
    return static_cast<int64_t>(std::mktime(&tm));
}

inline json clean_shots(const std::string& shot_dir, int keep_days) {
    json out{{"removed", json::array()}, {"files", 0}, {"bytes", uint64_t(0)}};
    if (keep_days <= 0 || shot_dir.empty()) return out;
    std::error_code ec;
    fs::path sd(utf8_to_wide(shot_dir));
    if (!fs::is_directory(sd, ec)) return out;

    int64_t cutoff = static_cast<int64_t>(std::time(nullptr)) - int64_t(keep_days) * 86400;
    int total_files = 0;
    uint64_t total_bytes = 0;

    for (const auto& entry : fs::directory_iterator(sd, ec)) {
        if (!entry.is_directory(ec)) continue;
        std::string name = wide_to_utf8(entry.path().filename().wstring());
        int64_t ts = parse_ymd_epoch(name);
        if (ts <= 0 || ts >= cutoff) continue;

        int fcount = 0;
        uint64_t fbytes = 0;
        for (const auto& sub : fs::recursive_directory_iterator(entry.path(), ec)) {
            if (sub.is_regular_file(ec)) {
                ++fcount;
                fbytes += sub.file_size(ec);
            }
        }
        fs::remove_all(entry.path(), ec);
        if (!ec) {
            total_files += fcount;
            total_bytes += fbytes;
            out["removed"].push_back(json{{"dir", name}, {"files", fcount}, {"bytes", fbytes}});
        }
    }
    out["files"] = total_files;
    out["bytes"] = total_bytes;
    return out;
}

inline json clean_logs(const std::string& data_dir, int keep_days) {
    json out{{"kept", 0}, {"dropped", 0}, {"bytes_before", uint64_t(0)}, {"bytes_after", uint64_t(0)}};
    if (keep_days <= 0) return out;
    fs::path lp = fs::path(utf8_to_wide(data_dir)) / L"delivery_log.jsonl";
    std::string raw = read_file_bytes(lp);
    if (raw.empty()) return out;

    out["bytes_before"] = raw.size();
    int64_t cutoff = static_cast<int64_t>(std::time(nullptr)) - int64_t(keep_days) * 86400;
    std::istringstream iss(raw);
    std::string line;
    std::string kept_buf;
    int kept = 0, dropped = 0;

    while (std::getline(iss, line)) {
        std::string t = trim(line);
        if (t.empty()) continue;
        bool keep = true;
        try {
            json j = json::parse(t);
            int64_t ts = j.value("ts", int64_t(0));
            if (ts > 0 && ts < cutoff) keep = false;
        } catch (...) {}
        if (keep) {
            kept_buf += t + "\n";
            ++kept;
        } else {
            ++dropped;
        }
    }
    if (dropped > 0) {
        write_file_atomic(lp, kept_buf);
    }
    out["kept"] = kept;
    out["dropped"] = dropped;
    out["bytes_after"] = kept_buf.size();
    return out;
}

} // namespace housekeeping

namespace scheduler {

inline bool in_send_window(const json& s) {
    if (!s.value("enforce_window", false)) return true;
    auto parse_hhmm = [](const std::string& hhmm, int def_m) -> int {
        auto col = hhmm.find(':');
        if (col == std::string::npos) return def_m;
        try {
            int h = std::stoi(hhmm.substr(0, col));
            int m = std::stoi(hhmm.substr(col + 1));
            return h * 60 + m;
        } catch (...) { return def_m; }
    };
    int start_m = parse_hhmm(s.value("send_window_start", "08:00"), 8 * 60);
    int end_m = parse_hhmm(s.value("send_window_end", "21:30"), 21 * 60 + 30);

    std::time_t t = std::time(nullptr);
    std::tm tm{};
    localtime_s(&tm, &t);
    int cur_m = tm.tm_hour * 60 + tm.tm_min;
    if (start_m <= end_m) return cur_m >= start_m && cur_m <= end_m;
    return cur_m >= start_m || cur_m <= end_m;
}

inline void append_delivery_log(const std::string& data_dir, const std::string& account,
                                const std::string& target, bool ok, const std::string& err = "") {
    fs::path lp = fs::path(utf8_to_wide(data_dir)) / L"delivery_log.jsonl";
    json rec{
        {"ts", static_cast<int64_t>(std::time(nullptr))},
        {"day", now_date_ymd()},
        {"account", account},
        {"target", target},
        {"ok", ok},
        {"error", err}
    };
    std::ofstream ofs(lp, std::ios::binary | std::ios::app);
    if (ofs) {
        std::string ln = rec.dump() + "\n";
        ofs.write(ln.data(), static_cast<std::streamsize>(ln.size()));
    }
}

inline std::pair<int, int> count_recent_deliveries(const std::string& data_dir) {
    fs::path lp = fs::path(utf8_to_wide(data_dir)) / L"delivery_log.jsonl";
    std::string raw = read_file_bytes(lp);
    if (raw.empty()) return {0, 0};
    std::string today = now_date_ymd();
    int64_t week_cutoff = static_cast<int64_t>(std::time(nullptr)) - 7LL * 86400;
    int day_cnt = 0, week_cnt = 0;
    std::istringstream iss(raw);
    std::string line;
    while (std::getline(iss, line)) {
        if (line.empty()) continue;
        try {
            json j = json::parse(line);
            if (!j.value("ok", false)) continue;
            int64_t ts = j.value("ts", int64_t(0));
            if (ts >= week_cutoff) ++week_cnt;
            if (j.value("day", "") == today) ++day_cnt;
        } catch (...) {}
    }
    return {day_cnt, week_cnt};
}

} // namespace scheduler

} // namespace wcs
