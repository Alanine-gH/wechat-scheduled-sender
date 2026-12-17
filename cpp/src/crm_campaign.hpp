#pragma once

#include "common.hpp"
#include "planner.hpp"
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <ctime>
#include <map>
#include <mutex>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

namespace wcs {

namespace ziputil {

inline uint32_t crc32(const uint8_t* data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int j = 0; j < 8; ++j) {
            crc = (crc >> 1) ^ (0xEDB88320u & (~(crc & 1u) + 1u));
        }
    }
    return ~crc;
}

inline void append_u16(std::string& s, uint16_t v) {
    s.push_back(static_cast<char>(v & 0xFF));
    s.push_back(static_cast<char>((v >> 8) & 0xFF));
}
inline void append_u32(std::string& s, uint32_t v) {
    s.push_back(static_cast<char>(v & 0xFF));
    s.push_back(static_cast<char>((v >> 8) & 0xFF));
    s.push_back(static_cast<char>((v >> 16) & 0xFF));
    s.push_back(static_cast<char>((v >> 24) & 0xFF));
}

inline std::string make_zip(const std::vector<std::pair<std::string, std::string>>& files) {
    std::string out;
    std::string cd;
    uint16_t count = 0;
    for (const auto& [name, content] : files) {
        uint32_t offset = static_cast<uint32_t>(out.size());
        uint32_t crc = crc32(reinterpret_cast<const uint8_t*>(content.data()), content.size());
        uint32_t sz = static_cast<uint32_t>(content.size());
        uint16_t nlen = static_cast<uint16_t>(name.size());

        // Local file header
        append_u32(out, 0x04034B50u);
        append_u16(out, 20);
        append_u16(out, 0x0800); // UTF-8
        append_u16(out, 0);      // STORE
        append_u16(out, 0);
        append_u16(out, 0);
        append_u32(out, crc);
        append_u32(out, sz);
        append_u32(out, sz);
        append_u16(out, nlen);
        append_u16(out, 0);
        out.append(name);
        out.append(content);

        // Central directory header
        append_u32(cd, 0x02014B50u);
        append_u16(cd, 20);
        append_u16(cd, 20);
        append_u16(cd, 0x0800);
        append_u16(cd, 0);
        append_u16(cd, 0);
        append_u16(cd, 0);
        append_u32(cd, crc);
        append_u32(cd, sz);
        append_u32(cd, sz);
        append_u16(cd, nlen);
        append_u16(cd, 0);
        append_u16(cd, 0);
        append_u16(cd, 0);
        append_u16(cd, 0);
        append_u32(cd, 0);
        append_u32(cd, offset);
        cd.append(name);
        ++count;
    }

    uint32_t cd_off = static_cast<uint32_t>(out.size());
    uint32_t cd_sz = static_cast<uint32_t>(cd.size());
    out.append(cd);

    // End of central directory
    append_u32(out, 0x06054B50u);
    append_u16(out, 0);
    append_u16(out, 0);
    append_u16(out, count);
    append_u16(out, count);
    append_u32(out, cd_sz);
    append_u32(out, cd_off);
    append_u16(out, 0);
    return out;
}

} // namespace ziputil

class CrmStore {
public:
    explicit CrmStore(std::string data_dir) : data_dir_(std::move(data_dir)) {}

    json get_campaign() {
        fs::path p = fs::path(utf8_to_wide(data_dir_)) / L"campaign.txt";
        std::string text = read_file_bytes(p);
        auto parsed = parse_messages(text, "separator");
        json events = json::array();
        for (size_t i = 0; i < parsed.messages.size(); ++i) {
            events.push_back(json{
                {"index", i + 1},
                {"text", parsed.messages[i]},
                {"day", static_cast<int>(i)}
            });
        }
        return json{{"ok", true}, {"text", text}, {"events", std::move(events)}};
    }

    json get_leads(const std::string& status_filter = "") {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_json("leads.json", json{{"items", json::array()}});
        json out = json::array();
        json counts = json::object();
        for (const auto& it : d["items"]) {
            std::string st = it.value("status", "new");
            counts[st] = counts.value(st, 0) + 1;
            if (status_filter.empty() || st == status_filter) {
                out.push_back(it);
            }
        }
        return json{{"ok", true}, {"leads", std::move(out)}, {"counts", std::move(counts)}};
    }

    json update_lead(const json& body) {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_json("leads.json", json{{"items", json::array()}});
        std::string id = body.value("id", "");
        std::string st = body.value("status", "");
        for (auto& it : d["items"]) {
            if (it.value("id", "") == id) {
                if (!st.empty()) it["status"] = st;
                if (body.contains("note")) it["note"] = body["note"];
                it["updated_at"] = static_cast<int64_t>(std::time(nullptr));
                save_json("leads.json", d);
                return json{{"ok", true}};
            }
        }
        return json{{"ok", false}, {"error", "lead not found"}};
    }

    json export_leads_csv() {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_json("leads.json", json{{"items", json::array()}});
        fs::path out_path = fs::path(utf8_to_wide(data_dir_)) / L"leads_export.csv";
        std::string csv = "\xEF\xBB\xBF" "id,name,status,note,updated_at\n";
        for (const auto& it : d["items"]) {
            csv += it.value("id", "") + "," + it.value("name", "") + "," +
                   it.value("status", "new") + "," + it.value("note", "") + "," +
                   std::to_string(it.value("updated_at", int64_t(0))) + "\n";
        }
        write_file_atomic(out_path, csv);
        return json{{"ok", true}, {"path", wide_to_utf8(out_path.wstring())}, {"count", d["items"].size()}};
    }

    json get_report() {
        auto ld = get_leads("");
        return json{
            {"ok", true},
            {"summary", ld["counts"]},
            {"total_leads", ld["leads"].size()}
        };
    }

    json get_targets_state() {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_json("targets_state.json", json{{"targets", json::array()}, {"cuts", json::array()}});
        d["ok"] = true;
        return d;
    }

    json save_targets_state(const json& body) {
        std::lock_guard<std::mutex> lk(mu_);
        json d = load_json("targets_state.json", json{{"targets", json::array()}, {"cuts", json::array()}});
        if (body.contains("targets")) d["targets"] = body["targets"];
        if (body.contains("cuts")) d["cuts"] = body["cuts"];
        save_json("targets_state.json", d);
        return json{{"ok", true}};
    }

private:
    json load_json(const std::string& name, const json& def) {
        std::string raw = read_file_bytes(fs::path(utf8_to_wide(data_dir_)) / utf8_to_wide(name));
        if (!raw.empty()) {
            try {
                json j = json::parse(raw);
                if (j.is_object()) return j;
            } catch (...) {}
        }
        return def;
    }

    void save_json(const std::string& name, const json& j) {
        write_file_atomic(fs::path(utf8_to_wide(data_dir_)) / utf8_to_wide(name), j.dump(2));
    }

    std::mutex mu_;
    std::string data_dir_;
};

} // namespace wcs
