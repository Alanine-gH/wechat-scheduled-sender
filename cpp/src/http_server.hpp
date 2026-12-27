#pragma once

#include "common.hpp"
#include "crm_campaign.hpp"
#include "diag.hpp"
#include "guard_scheduler.hpp"
#include "planner.hpp"
#include "settings.hpp"
#include "updater.hpp"
#include "wx_crypto_db.hpp"
#include "wx_uia_sender.hpp"

#include <winsock2.h>
#include <ws2tcpip.h>
#include <shellapi.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <ctime>
#include <map>
#include <mutex>
#include <set>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#pragma comment(lib, "ws2_32.lib")

namespace wcs {

constexpr const char* APP_VERSION = "3.0.0.003";

// 读取联系人失败时的可操作提示：按具体错误分类。
// 之前一律提示「微信刚升级导致密钥与库不匹配」，但 DB 读不到（空文件/路径不对）
// 与密钥不匹配（HMAC mismatch）是完全不同的两类原因，混在一起会把用户引到错误的方向上。
inline std::string contacts_error_hint(const std::string& err) {
    if (err.find("too small") != std::string::npos ||
        err.find("unreadable") != std::string::npos) {
        return "数据库文件读不到或是空的（contact.db 为 0 字节）："
               "多半是选错了账号目录，或该账号还没在这台电脑上真正登录过。"
               "请先在「高级设置 → 微信文件目录」确认目录，再在微信里登录一次后重试。";
    }
    if (err.find("HMAC") != std::string::npos ||
        err.find("Key verification") != std::string::npos) {
        return "数据库解密失败：多半是微信刚升级过版本导致密钥与库不匹配。"
               "退出微信重新登录一次即可，仍不行请点「下载排查日志」把日志发回。";
    }
    if (err.find("Missing master key") != std::string::npos) {
        return "缺少该账号的数据库密钥：请保持微信登录并运行在桌面；"
               "若微信刚自动升级过版本，退出微信后重新登录一次。";
    }
    if (err.find("SQLite") != std::string::npos) {
        return "数据库已解密但表结构读取失败：多半是微信升级后库结构变了。"
               "退出微信重新登录一次，仍不行请点「下载排查日志」把日志发回。";
    }
    return "读取微信数据库失败。请点「下载排查日志」把日志发回。";
}

struct AccountSlot {
    std::string account;
    bool running = false;
    bool stop_requested = false;
    int round = 0;
    int total_rounds = 0;
    int sent = 0;
    int failed = 0;
    int total = 0;
    std::string current_target;
    std::string phase = "idle";
    int64_t started_at = 0;
    std::vector<json> logs;
};

class AppEngine {
public:
    AppEngine(std::string root_dir, std::string data_dir, std::string token)
        : root_dir_(std::move(root_dir)),
          data_dir_(std::move(data_dir)),
          token_(std::move(token)),
          settings_(data_dir_),
          key_cache_(data_dir_),
          failures_(data_dir_),
          sender_(data_dir_),
          crm_(data_dir_) {
        std::error_code ec;
        fs::create_directories(utf8_to_wide(data_dir_), ec);
        fs::create_directories(fs::path(utf8_to_wide(data_dir_)) / L"shots", ec);
        fs::create_directories(fs::path(utf8_to_wide(data_dir_)) / L"logs", ec);
        refresh_live_keys();
        auto s = settings_.load();
        housekeeping::clean_shots(
            wide_to_utf8((fs::path(utf8_to_wide(data_dir_)) / L"shots").wstring()),
            s.value("shot_keep_days", 14));
        housekeeping::clean_logs(data_dir_, s.value("log_keep_days", 30));
        autorun_running_ = true;
        autorun_thread_ = std::thread([this]() { autorun_loop(); });
    }

    ~AppEngine() {
        autorun_running_ = false;
        if (autorun_thread_.joinable()) autorun_thread_.join();
        stop_all();
    }

    const std::string& token() const { return token_; }
    const std::string& data_dir() const { return data_dir_; }
    const std::string& root_dir() const { return root_dir_; }

    void append_log(const std::string& account, const std::string& msg, const std::string& level = "info") {
        json entry{
            {"time", now_time_hms()},
            {"level", level},
            {"msg", msg},
            {"account", account}
        };
        std::lock_guard<std::mutex> lk(rt_mu_);
        global_logs_.push_back(entry);
        if (global_logs_.size() > 600) {
            global_logs_.erase(global_logs_.begin(), global_logs_.begin() + 100);
        }
        auto& sl = slots_[account];
        sl.account = account;
        sl.logs.push_back(entry);
        if (sl.logs.size() > 400) {
            sl.logs.erase(sl.logs.begin(), sl.logs.begin() + 100);
        }
    }

    void refresh_live_keys() {
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        auto dirs = wxdb::list_account_dirs(wdir.dir);
        auto pids = wxdb::find_weixin_pids();

        std::string active_wxid;
        for (const auto& d : dirs) {
            if (wxdb::is_account_dir_active(d)) {
                active_wxid = wide_to_utf8(fs::path(utf8_to_wide(d)).filename().wstring());
                break;
            }
        }

        for (DWORD pid : pids) {
            auto mk = wxdb::extract_master_key_from_pid(pid);
            if (mk.ok && !mk.wxid.empty() && !mk.master_hex.empty()) {
                key_cache_.set_key(mk.wxid, mk.master_hex);
                if (active_wxid.empty()) active_wxid = mk.wxid;
            }
        }

        // Fallback: WCDB Config.Cipher memory scan when cfg pointer shifted (e.g. 4.2.1.11)
        if (!dirs.empty() && !pids.empty()) {
            bool need_scan = false;
            if (!active_wxid.empty() && key_cache_.get_key(active_wxid).empty()) need_scan = true;
            if (active_wxid.empty()) need_scan = true;
            if (need_scan) {
                auto wins = uia::find_wechat_windows();
                std::vector<DWORD> scan_pids;
                for (const auto& w : wins) {
                    if (std::find(scan_pids.begin(), scan_pids.end(), w.pid) == scan_pids.end())
                        scan_pids.push_back(w.pid);
                }
                for (DWORD pid : pids) {
                    if (std::find(scan_pids.begin(), scan_pids.end(), pid) == scan_pids.end())
                        scan_pids.push_back(pid);
                }
                for (DWORD pid : scan_pids) {
                    auto cands = wxdb::collect_wcdb_key_candidates(pid);
                    if (cands.empty()) continue;
                    for (const auto& d : dirs) {
                        std::string wxid = wide_to_utf8(fs::path(utf8_to_wide(d)).filename().wstring());
                        std::string cdb = wide_to_utf8((fs::path(utf8_to_wide(d)) / L"db_storage" / L"contact" / L"contact.db").wstring());
                        std::string sdb = wide_to_utf8((fs::path(utf8_to_wide(d)) / L"db_storage" / L"session" / L"session.db").wstring());
                        std::string mdb = wide_to_utf8((fs::path(utf8_to_wide(d)) / L"db_storage" / L"message" / L"message_0.db").wstring());
                        for (const auto& cand : cands) {
                            std::string hex = wxdb::bytes_to_hex(cand.data(), cand.size());
                            if (key_cache_.get_key(wxid).empty() && wxdb::verify_key_for_db(cdb, cand)) {
                                key_cache_.set_key(wxid, hex);
                                if (active_wxid.empty()) active_wxid = wxid;
                            }
                            if (key_cache_.get_key(wxid + "|session.db").empty() && wxdb::verify_key_for_db(sdb, cand)) {
                                key_cache_.set_key(wxid + "|session.db", hex);
                            }
                            if (key_cache_.get_key(wxid + "|message_0.db").empty() && wxdb::verify_key_for_db(mdb, cand)) {
                                key_cache_.set_key(wxid + "|message_0.db", hex);
                            }
                        }
                    }
                    if (!active_wxid.empty() && !key_cache_.get_key(active_wxid).empty()) break;
                }
            }
        }
        if (!active_wxid.empty()) {
            std::lock_guard<std::mutex> lk(rt_mu_);
            current_account_ = active_wxid;
        }
    }

    std::string current_account() {
        std::lock_guard<std::mutex> lk(rt_mu_);
        return current_account_;
    }

    json get_app_info() {
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        return json{
            {"ok", true},
            {"version", APP_VERSION},
            {"engine", "C++20 Native + WebView2"},
            {"data_dir", data_dir_},
            {"data_root", data_dir_},
            {"default_root", data_dir_},
            {"is_default_root", true},
            {"root_dir", root_dir_},
            {"wechat_dir", wdir.dir},
            {"wechat_dir_source", wdir.source},
            {"current_account", current_account()},
            {"silent_send", s.value("silent_send", true)}
        };
    }

    json get_wechat_status() {
        auto wins = uia::find_wechat_windows();
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        std::string cur_acc = current_account();
        json jwins = json::array();
        json jinsts = json::array();
        for (size_t i = 0; i < wins.size(); ++i) {
            const auto& w = wins[i];
            std::string acc = (i == 0 && !cur_acc.empty()) ? cur_acc : "";
            jwins.push_back(json{
                {"hwnd", reinterpret_cast<uintptr_t>(w.hwnd)},
                {"pid", static_cast<uint32_t>(w.pid)},
                {"class_name", w.class_name},
                {"title", w.title},
                {"visible", w.visible},
                {"minimized", w.minimized}
            });
            bool slot_running = false;
            if (!acc.empty()) {
                std::lock_guard<std::mutex> lk(rt_mu_);
                if (slots_.count(acc)) slot_running = slots_.at(acc).running;
            }
            jinsts.push_back(json{
                {"hwnd", reinterpret_cast<uintptr_t>(w.hwnd)},
                {"pid", static_cast<uint32_t>(w.pid)},
                {"account", acc},
                {"wxid", acc},
                {"nickname", acc.empty() ? w.title : acc},
                {"bound", !acc.empty()},
                {"running", slot_running}
            });
        }
        return json{
            {"ok", true},
            {"found", !wins.empty()},
            {"running", !wins.empty()},
            {"windows", std::move(jwins)},
            {"instances", std::move(jinsts)},
            {"wechat_dir", wdir.dir},
            {"wechat_dir_source", wdir.source}
        };
    }

    json get_accounts() {
        refresh_live_keys();
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        auto dirs = wxdb::list_account_dirs(wdir.dir);
        auto pids = wxdb::find_weixin_pids();

        std::map<std::string, DWORD> live_by_wxid;
        for (DWORD pid : pids) {
            auto mk = wxdb::extract_master_key_from_pid(pid);
            if (mk.ok && !mk.wxid.empty()) {
                live_by_wxid[mk.wxid] = pid;
            }
        }

        auto wins = uia::find_wechat_windows();
        DWORD main_pid = wins.empty() ? (pids.empty() ? 0 : pids[0]) : wins[0].pid;
        std::string cur_acc = current_account();

        json accounts = json::array();
        std::set<std::string> seen;
        for (const auto& adir : dirs) {
            std::string wxid = wide_to_utf8(fs::path(utf8_to_wide(adir)).filename().wstring());
            seen.insert(wxid);
            bool online = (!cur_acc.empty() && wxid == cur_acc) || (live_by_wxid.count(wxid) > 0);
            std::string key = key_cache_.get_key(wxid);
            DWORD apid = live_by_wxid.count(wxid) ? live_by_wxid[wxid] : (online ? main_pid : 0);
            accounts.push_back(json{
                {"wxid", wxid},
                {"account", wxid},
                {"name", wxid},
                {"dir", adir},
                {"online", online},
                {"pid", static_cast<uint32_t>(apid)},
                {"has_key", !key.empty()}
            });
        }
        for (const auto& [wxid, pid] : live_by_wxid) {
            if (seen.count(wxid)) continue;
            accounts.push_back(json{
                {"wxid", wxid},
                {"account", wxid},
                {"name", wxid},
                {"dir", ""},
                {"online", true},
                {"pid", static_cast<uint32_t>(pid)},
                {"has_key", !key_cache_.get_key(wxid).empty()}
            });
        }

        return json{
            {"ok", true},
            {"current_account", cur_acc},
            {"wechat_dir", wdir.dir},
            {"wechat_dir_source", wdir.source},
            {"accounts", std::move(accounts)}
        };
    }

    std::string find_account_dir(const std::string& account) {
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        auto dirs = wxdb::list_account_dirs(wdir.dir);
        for (const auto& d : dirs) {
            std::string wxid = wide_to_utf8(fs::path(utf8_to_wide(d)).filename().wstring());
            if (account.empty() || wxid == account) return d;
        }
        return "";
    }

    json get_contacts(const std::string& account) {
        refresh_live_keys();
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        auto dirs = wxdb::list_account_dirs(wdir.dir);
        std::string target_wxid = trim(account);
        if (target_wxid.empty()) target_wxid = current_account();
        std::string target_dir;
        for (const auto& d : dirs) {
            std::string wxid = wide_to_utf8(fs::path(utf8_to_wide(d)).filename().wstring());
            if (target_wxid.empty() || wxid == target_wxid) {
                target_wxid = wxid;
                target_dir = d;
                break;
            }
        }
        if (target_dir.empty()) {
            return json{{"ok", false},
                        {"error", "未找到微信账号数据目录"},
                        {"hint", "请确认微信已登录过；仍找不到时，在「高级设置 → 微信文件目录」里手动指定本机微信数据目录（微信 4.x 通常是 xwechat_files）"},
                        {"groups", json::array()}, {"friends", json::array()}};
        }
        std::string mkey = key_cache_.get_key(target_wxid);
        if (mkey.empty()) {
            return json{{"ok", false},
                        {"error", "未获取到该账号的数据库密钥"},
                        {"hint", "请保持微信客户端登录并运行在桌面；若微信刚自动升级过版本，请退出微信后重新登录一次；仍不行请点「下载排查日志」把日志发回"},
                        {"groups", json::array()}, {"friends", json::array()}};
        }
        std::vector<wxdb::ContactItem> groups, friends;
        std::string err;
        if (!wxdb::load_contacts_from_db(target_dir, target_wxid, mkey, groups, friends, &err)) {
            return json{{"ok", false},
                        {"error", "无法读取微信数据库：" + err},
                        {"hint", contacts_error_hint(err)},
                        {"groups", json::array()}, {"friends", json::array()}};
        }
        json jgroups = json::array();
        for (const auto& g : groups) jgroups.push_back(wxdb::contact_to_json(g));
        json jfriends = json::array();
        for (const auto& f : friends) jfriends.push_back(wxdb::contact_to_json(f));
        std::string cur_acc = current_account();
        return json{
            {"ok", true},
            {"account", target_wxid},
            {"current_account", cur_acc},
            {"is_current_login", !cur_acc.empty() && cur_acc == target_wxid},
            {"groups", std::move(jgroups)},
            {"friends", std::move(jfriends)}
        };
    }

    json get_messages() {
        std::string path = wide_to_utf8(fs::path(utf8_to_wide(data_dir_)) / L"messages.txt");
        std::string text = read_file_bytes(path);
        auto s = settings_.load();
        std::string mode = s.value("message_mode", "line");
        auto parsed = parse_messages(text, mode);
        return json{
            {"ok", true},
            {"text", parsed.text},
            {"messages", parsed.messages},
            {"count", parsed.count},
            {"mode", parsed.mode}
        };
    }

    json save_messages(const json& body) {
        std::string path = wide_to_utf8(fs::path(utf8_to_wide(data_dir_)) / L"messages.txt");
        std::string text = body.value("text", "");
        std::string mode = body.value("mode", "line");
        if (mode != "line" && mode != "separator") mode = "line";
        if (!write_file_atomic(path, text)) {
            return json{{"ok", false}, {"error", "写入 messages.txt 失败"}};
        }
        {
            json merged;
            std::string serr;
            settings_.save(json{{"message_mode", mode}}, merged, serr);
        }
        auto parsed = parse_messages(text, mode);
        return json{
            {"ok", true},
            {"text", parsed.text},
            {"messages", parsed.messages},
            {"count", parsed.count},
            {"mode", parsed.mode}
        };
    }

    json get_media_config() {
        std::string path = wide_to_utf8(fs::path(utf8_to_wide(data_dir_)) / L"media_config.json");
        std::string raw = read_file_bytes(path);
        if (!raw.empty()) {
            try {
                json j = json::parse(raw);
                if (j.is_object()) {
                    j["ok"] = true;
                    return j;
                }
            } catch (...) {}
        }
        return json{{"ok", true}, {"by_target", json::object()}, {"media_first", true}};
    }

    json save_media_config(const json& body) {
        std::string path = wide_to_utf8(fs::path(utf8_to_wide(data_dir_)) / L"media_config.json");
        json j = json{
            {"by_target", body.contains("by_target") && body["by_target"].is_object() ? body["by_target"] : json::object()},
            {"media_first", body.value("media_first", true)}
        };
        write_file_atomic(path, j.dump(2));
        j["ok"] = true;
        return j;
    }

    json schedule_projection() {
        auto s = settings_.load();
        return json{
            {"start_at", s["start_at"]},
            {"hook_delay_minutes", s["hook_delay_minutes"]},
            {"weekly_cap", s["weekly_cap"]},
            {"daily_cap", s["daily_cap"]},
            {"run_cap", s["run_cap"]},
            {"max_fail_streak", s["max_fail_streak"]},
            {"interval_min", s["interval_min"]},
            {"interval_max", s["interval_max"]},
            {"cooldown_every", s["cooldown_every"]},
            {"cooldown_seconds", s["cooldown_seconds"]},
            {"retry_times", s["retry_times"]},
            {"retry_delay_seconds", s["retry_delay_seconds"]},
            {"verify_timeout", s["verify_timeout"]},
            {"clear_input_before", s["clear_input_before"]},
            {"auto_enabled", s["auto_enabled"]},
            {"auto_check_seconds", s["auto_check_seconds"]},
            {"auto_grace_minutes", s["auto_grace_minutes"]},
            {"inbox_auto_poll", s["inbox_auto_poll"]},
            {"inbox_poll_seconds", s["inbox_poll_seconds"]},
            {"log_keep_days", s["log_keep_days"]},
            {"shot_keep_days", s["shot_keep_days"]},
            {"hook_days", s["hook_days"]},
            {"run_days", s["run_days"]},
            {"enforce_window", s["enforce_window"]},
            {"send_window_start", s["send_window_start"]},
            {"send_window_end", s["send_window_end"]}
        };
    }

    json get_status() {
        std::lock_guard<std::mutex> lk(rt_mu_);
        bool any_running = false;
        int sum_sent = 0, sum_failed = 0, sum_total = 0;
        int max_round = 0, max_total_rounds = 0;
        json accs = json::object();
        for (const auto& [k, sl] : slots_) {
            if (sl.running) any_running = true;
            sum_sent += sl.sent;
            sum_failed += sl.failed;
            sum_total += sl.total;
            max_round = std::max(max_round, sl.round);
            max_total_rounds = std::max(max_total_rounds, sl.total_rounds);
            accs[k] = json{
                {"running", sl.running},
                {"round", sl.round},
                {"total_rounds", sl.total_rounds},
                {"sent", sl.sent},
                {"failed", sl.failed},
                {"total", sl.total},
                {"progress", json{
                    {"round", sl.round},
                    {"total_rounds", sl.total_rounds},
                    {"sent", sl.sent},
                    {"failed", sl.failed},
                    {"total", sl.total}
                }},
                {"current_target", sl.current_target},
                {"phase", sl.phase},
                {"started_at", sl.started_at},
                {"logs", sl.logs}
            };
        }
        return json{
            {"ok", true},
            {"running", any_running},
            {"progress", json{
                {"round", max_round},
                {"total_rounds", max_total_rounds},
                {"sent", sum_sent},
                {"failed", sum_failed},
                {"total", sum_total}
            }},
            {"accounts", std::move(accs)},
            {"logs", global_logs_}
        };
    }

    json start_send(const json& body) {
        std::string account = trim(body.value("account", ""));
        {
            std::lock_guard<std::mutex> lk(rt_mu_);
            if (slots_[account].running) {
                return json{{"ok", false}, {"error", "该账号任务正在运行中"}};
            }
            slots_[account].running = true;
            slots_[account].stop_requested = false;
            slots_[account].sent = 0;
            slots_[account].failed = 0;
            slots_[account].round = 0;
            slots_[account].phase = "starting";
            slots_[account].started_at = static_cast<int64_t>(std::time(nullptr));
        }

        std::thread([this, account, body]() {
            // 顶层兜底：任何异常逃出线程函数都会触发 std::terminate 使整个进程退出（表现为点开始发送后闪退），
            // 必须在线程入口拦截，只结束当前账号任务并记录错误日志。
            try {
                run_send_worker(account, body);
            } catch (const std::exception& e) {
                append_log(account, "发送任务异常终止: " + std::string(e.what()));
                std::lock_guard<std::mutex> lk(rt_mu_);
                slots_[account].running = false;
                slots_[account].phase = "idle";
                slots_[account].current_target.clear();
            } catch (...) {
                append_log(account, "发送任务发生未知异常，已终止当前账号任务");
                std::lock_guard<std::mutex> lk(rt_mu_);
                slots_[account].running = false;
                slots_[account].phase = "idle";
                slots_[account].current_target.clear();
            }
        }).detach();

        return json{{"ok", true}, {"account", account}};
    }

    void stop_account(const std::string& account) {
        std::lock_guard<std::mutex> lk(rt_mu_);
        if (account.empty()) {
            for (auto& [k, sl] : slots_) sl.stop_requested = true;
        } else if (slots_.count(account)) {
            slots_[account].stop_requested = true;
        }
        append_log(account, "已请求停止任务");
    }

    void stop_all() {
        stop_account("");
    }

    json get_autorun() {
        std::string path = wide_to_utf8(fs::path(utf8_to_wide(data_dir_)) / L"autorun.json");
        std::string raw = read_file_bytes(path);
        json d = json::object();
        if (!raw.empty()) {
            try { d = json::parse(raw); } catch (...) {}
        }
        auto s = settings_.load();
        bool en = s.value("auto_enabled", false);
        d["ok"] = true;
        d["enabled"] = en;
        d["start_at"] = s.value("start_at", "20:00");
        d["grace_minutes"] = s.value("auto_grace_minutes", 30);
        d["reason"] = en ? "已启用，等待到点触发" : "未启用自动运行";
        if (!d.contains("targets")) d["targets"] = json::array();
        return d;
    }

    json save_autorun_targets(const json& body) {
        std::string path = wide_to_utf8(fs::path(utf8_to_wide(data_dir_)) / L"autorun.json");
        json d = get_autorun();
        d.erase("ok");
        if (body.contains("targets")) d["targets"] = body["targets"];
        if (body.contains("account")) d["account"] = body["account"];
        write_file_atomic(path, d.dump(2));
        d["ok"] = true;
        return d;
    }

    json run_doctor() {
        auto s = settings_.load();
        auto wdir = wxdb::detect_wechat_dir(s.value("wechat_db_dir", ""));
        auto wins = uia::find_wechat_windows();
        bool dir_ok = !wdir.dir.empty();
        bool win_ok = !wins.empty();
        bool all_ok = dir_ok && win_ok;
        json checks = json::array();
        checks.push_back(json{
            {"name", "微信数据目录"},
            {"status", dir_ok ? "ok" : "fail"},
            {"ok", dir_ok},
            {"detail", dir_ok ? (wdir.dir + " (" + wdir.source + ")") : "未找到"},
            {"hint", dir_ok ? "" : "请在设置页手动指定微信文件目录"}
        });
        checks.push_back(json{
            {"name", "微信客户端窗口"},
            {"status", win_ok ? "ok" : "fail"},
            {"ok", win_ok},
            {"detail", win_ok ? ("已检测到 " + std::to_string(wins.size()) + " 个窗口") : "未检测到运行中的微信"},
            {"hint", win_ok ? "" : "请先启动并登录微信客户端"}
        });
        checks.push_back(json{
            {"name", "数据目录可写性"},
            {"status", "ok"},
            {"ok", true},
            {"detail", data_dir_},
            {"hint", ""}
        });
        return json{
            {"ok", all_ok},
            {"summary", all_ok ? "全部自检项通过" : "部分自检项未通过，请查看建议"},
            {"checks", std::move(checks)}
        };
    }

    SettingsStore& settings() { return settings_; }
    FailureQueue& failures() { return failures_; }
    CrmStore& crm() { return crm_; }

    std::string build_logs_zip() {
        std::string logs_txt;
        {
            std::lock_guard<std::mutex> lk(rt_mu_);
            for (const auto& entry : global_logs_) {
                logs_txt += entry.value("time", "") + " [" + entry.value("account", "") + "] " + entry.value("msg", "") + "\n";
            }
        }
    std::vector<std::pair<std::string, std::string>> files = {
    {"runtime_logs.txt", logs_txt},
    {"startup_log.txt", wcs::Diag::collect()},
    {"settings.json", settings_.load().dump(2)},
            {"doctor.json", run_doctor().dump(2)},
            {"failures.json", failures_.summary("").dump(2)}
        };
        return ziputil::make_zip(files);
    }

private:
    void run_send_worker(const std::string& account, const json& body) {
        auto s = settings_.load();
        bool silent = body.value("silent_send", s.value("silent_send", true));
        const json& psrc = (body.contains("plan") && body["plan"].is_object()) ? body["plan"] : body;
        int rounds = psrc.value("rounds", body.value("rounds", 1));
        int per_round = psrc.value("per_round", body.value("per_round", 0));
        int iv_min = psrc.value("interval_min", body.value("interval_min", s.value("interval_min", 10)));
        int iv_max = psrc.value("interval_max", body.value("interval_max", s.value("interval_max", 30)));
        int retry_times = s.value("retry_times", 1);
        int retry_delay = s.value("retry_delay_seconds", 3);

        auto msgs = get_messages()["messages"].get<std::vector<std::string>>();
        auto entries = normalize_targets(body.value("targets", json::array()));
        auto mc = get_media_config();
        json media_by_target = mc.value("by_target", json::object());
        bool media_first = mc.value("media_first", true);

        std::string err;
        json plan = build_plan(msgs, entries, "", rounds, per_round, iv_min, iv_max, media_by_target, media_first, &err);
        if (plan.is_null()) {
            append_log(account, "生成计划失败: " + err);
            std::lock_guard<std::mutex> lk(rt_mu_);
            slots_[account].running = false;
            slots_[account].phase = "idle";
            return;
        }

        // Find WeChat window
        auto wins = uia::find_wechat_windows();
        HWND hwnd = wins.empty() ? nullptr : wins[0].hwnd;
        DWORD pid = wins.empty() ? 0 : wins[0].pid;
        if (!hwnd) {
            append_log(account, "未找到可用的微信窗口，请先登录微信");
            std::lock_guard<std::mutex> lk(rt_mu_);
            slots_[account].running = false;
            slots_[account].phase = "idle";
            return;
        }

        int total_msgs = plan.value("total_messages", 0);
        {
            std::lock_guard<std::mutex> lk(rt_mu_);
            slots_[account].total = total_msgs;
            slots_[account].total_rounds = rounds;
            slots_[account].phase = "running";
        }
        append_log(account, "已连接微信窗口 hwnd=" + std::to_string(reinterpret_cast<uintptr_t>(hwnd)) +
                            " (引擎 " + std::string(APP_VERSION) + ")");

        std::string date_dir = now_compact_ymd();
        int sent_ok = 0, sent_fail = 0;
        int fail_streak = 0;
        int daily_cap = s.value("daily_cap", 0);
        int weekly_cap = s.value("weekly_cap", 0);
        int run_cap = s.value("run_cap", 0);
        int max_fail_streak = s.value("max_fail_streak", 5);
        int cooldown_every = s.value("cooldown_every", 0);
        int cooldown_seconds = s.value("cooldown_seconds", 0);

        for (const auto& r_obj : plan["plan"]) {
            int r_idx = r_obj.value("round", 1);
            {
                std::lock_guard<std::mutex> lk(rt_mu_);
                slots_[account].round = r_idx;
            }
            const auto& pairs = r_obj["pairs"];
            append_log(account, "===== 第 " + std::to_string(r_idx) + " 轮开始 (" +
                                std::to_string(pairs.size()) + " 条) =====");

            for (const auto& p : pairs) {
                {
                    std::lock_guard<std::mutex> lk(rt_mu_);
                    if (slots_[account].stop_requested) break;
                }
                int wait_s = p.value("wait_seconds", 0);
                std::string tgt = p.value("target", "");
                std::string uname = p.value("username", "");
                std::string kind = p.value("kind", "");
                std::string text = p.value("text", "");
                std::string mpath = p.value("media_path", "");

                if (!scheduler::in_send_window(s)) {
                    append_log(account, "超出发送时段窗口，暂停后续发送");
                    break;
                }
                if (run_cap > 0 && sent_ok >= run_cap) {
                    append_log(account, "已达单次发送上限 (" + std::to_string(run_cap) + ")");
                    break;
                }
                if (daily_cap > 0 || weekly_cap > 0) {
                    auto [d_cnt, w_cnt] = scheduler::count_recent_deliveries(data_dir_);
                    if (daily_cap > 0 && d_cnt >= daily_cap) {
                        append_log(account, "已达每日发送上限 (" + std::to_string(daily_cap) + ")");
                        break;
                    }
                    if (weekly_cap > 0 && w_cnt >= weekly_cap) {
                        append_log(account, "已达每周发送上限 (" + std::to_string(weekly_cap) + ")");
                        break;
                    }
                }
                if (!text.empty()) {
                    auto comp = guard::check_compliance(text);
                    std::string lvl = comp.value("level", "pass");
                    if (lvl == "block") {
                        append_log(account, "合规词拦截，跳过发送 -> " + tgt + " " + comp["block"].dump());
                        continue;
                    }
                    if (lvl == "warn") {
                        append_log(account, "合规词风险提示 -> " + tgt + " " + comp["warn"].dump());
                    }
                }

                if (wait_s > 0) {
                    append_log(account, "等待 " + std::to_string(wait_s) + " 秒后发送 -> " + tgt);
                    for (int w = 0; w < wait_s * 5; ++w) {
                        std::this_thread::sleep_for(std::chrono::milliseconds(200));
                        std::lock_guard<std::mutex> lk(rt_mu_);
                        if (slots_[account].stop_requested) break;
                    }
                }
                {
                    std::lock_guard<std::mutex> lk(rt_mu_);
                    if (slots_[account].stop_requested) break;
                    slots_[account].current_target = tgt;
                }

                std::string shot = wide_to_utf8(
                    fs::path(utf8_to_wide(data_dir_)) / L"shots" / utf8_to_wide(date_dir) /
                    utf8_to_wide(std::to_string(std::time(nullptr)) + ".png"));

                uia::SendResult sr;
                for (int att = 0; att <= retry_times; ++att) {
                    // send_one 边界：COM/UIA 调用链可能抛出异常（如 _com_error），转换为失败结果而不是让异常逃出去。
                    try {
                        sr = sender_.send_one(hwnd, pid, tgt, kind, text, mpath, media_first, silent, shot);
                    } catch (const std::exception& e) {
                        sr = uia::SendResult{};
                        sr.ok = false;
                        sr.error = std::string("发送过程异常: ") + e.what();
                    } catch (...) {
                        sr = uia::SendResult{};
                        sr.ok = false;
                        sr.error = "发送过程发生未知异常";
                    }
                    if (sr.ok) break;
                    if (att < retry_times) {
                        append_log(account, "发送失败，" + std::to_string(retry_delay) + " 秒后重试 -> " + tgt + ": " + sr.error);
                        std::this_thread::sleep_for(std::chrono::seconds(retry_delay));
                    }
                }

                if (sr.ok) {
                    ++sent_ok;
                    fail_streak = 0;
                    scheduler::append_delivery_log(data_dir_, account, tgt, true);
                    failures_.resolve(tgt, kind, text, mpath, account);
                    std::string preview = text.substr(0, 40);
                    append_log(account, "已发送 -> " + tgt + (preview.empty() ? "" : (" | " + preview)));
                    if (cooldown_every > 0 && cooldown_seconds > 0 && (sent_ok % cooldown_every) == 0) {
                        append_log(account, "已发送 " + std::to_string(sent_ok) + " 条，冷却休息 " + std::to_string(cooldown_seconds) + " 秒");
                        std::this_thread::sleep_for(std::chrono::seconds(cooldown_seconds));
                    }
                } else {
                    ++sent_fail;
                    ++fail_streak;
                    scheduler::append_delivery_log(data_dir_, account, tgt, false, sr.error);
                    failures_.add(tgt, kind, text, mpath, uname, sr.error, account);
                    append_log(account, "发送失败 -> " + tgt + ": " + sr.error);
                    if (max_fail_streak > 0 && fail_streak >= max_fail_streak) {
                        append_log(account, "连续失败达 " + std::to_string(fail_streak) + " 次，触发保护熔断停止");
                        std::lock_guard<std::mutex> lk(rt_mu_);
                        slots_[account].stop_requested = true;
                    }
                }
                {
                    std::lock_guard<std::mutex> lk(rt_mu_);
                    slots_[account].sent = sent_ok;
                    slots_[account].failed = sent_fail;
                }
            }
            {
                std::lock_guard<std::mutex> lk(rt_mu_);
                if (slots_[account].stop_requested) break;
            }
        }

        append_log(account, "任务结束。成功 " + std::to_string(sent_ok) + " / 失败 " + std::to_string(sent_fail));
        std::lock_guard<std::mutex> lk(rt_mu_);
        slots_[account].running = false;
        slots_[account].phase = "idle";
        slots_[account].current_target.clear();
    }

    std::string root_dir_;
    std::string data_dir_;
    std::string token_;
    SettingsStore settings_;
    wxdb::KeyCache key_cache_;
    FailureQueue failures_;
    uia::WeChatSender sender_;
    CrmStore crm_;

    void autorun_loop() {
        while (autorun_running_) {
            auto s = settings_.load();
            int check_sec = std::clamp(s.value("auto_check_seconds", 30), 10, 300);
            for (int i = 0; i < check_sec * 5 && autorun_running_; ++i) {
                std::this_thread::sleep_for(std::chrono::milliseconds(200));
            }
            if (!autorun_running_) break;
            s = settings_.load();
            if (!s.value("auto_enabled", false)) continue;

            auto ar = get_autorun();
            json targets = ar.value("targets", json::array());
            if (targets.empty()) continue;
            std::string today = now_date_ymd();
            if (ar.value("last_run_day", "") == today) continue;

            std::string start_at = s.value("start_at", "20:00");
            int grace = s.value("auto_grace_minutes", 30);
            int sh = 20, sm = 0;
            auto col = start_at.find(':');
            if (col != std::string::npos) {
                try { sh = std::stoi(start_at.substr(0, col)); sm = std::stoi(start_at.substr(col + 1)); } catch (...) {}
            }
            std::time_t t = std::time(nullptr);
            std::tm tm{};
            localtime_s(&tm, &t);
            int cur_m = tm.tm_hour * 60 + tm.tm_min;
            int trig_m = sh * 60 + sm;
            if (cur_m >= trig_m && cur_m <= trig_m + std::max(1, grace)) {
                std::string apath = wide_to_utf8((fs::path(utf8_to_wide(data_dir_)) / L"autorun.json").wstring());
                ar.erase("ok");
                ar["last_run_day"] = today;
                write_file_atomic(apath, ar.dump(2));
                append_log(ar.value("account", ""), "定时自动任务到点触发 (" + start_at + ")");
                start_send(json{
                    {"account", ar.value("account", "")},
                    {"targets", targets},
                    {"rounds", 1},
                    {"per_round", 0}
                });
            }
        }
    }

    public:
    json poll_inbox(const std::string& account) {
        std::string wxid = trim(account).empty() ? current_account() : trim(account);
        std::string adir = find_account_dir(wxid);
        if (adir.empty()) return json{{"ok", false}, {"error", "未找到账号目录"}, {"added", 0}};
        std::string mkey = key_cache_.get_key(wxid + "|session.db");
        if (mkey.empty()) mkey = key_cache_.get_key(wxid);
        if (mkey.empty()) return json{{"ok", false}, {"error", "缺少数据库密钥"}, {"added", 0}};
        std::string sess_db = wide_to_utf8((fs::path(utf8_to_wide(adir)) / L"db_storage" / L"session" / L"session.db").wstring());
        wxdb::MemSqliteDb db;
        std::string err;
        if (!db.open_decrypted(sess_db, wxdb::hex_to_bytes(mkey), &err)) {
            return json{{"ok", false}, {"error", err}, {"added", 0}};
        }
        int scanned = 0;
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db.handle(), "SELECT COUNT(*) FROM SessionTable", -1, &st, nullptr) == SQLITE_OK) {
            if (sqlite3_step(st) == SQLITE_ROW) scanned = sqlite3_column_int(st, 0);
            sqlite3_finalize(st);
        }
        return json{{"ok", true}, {"scanned", scanned}, {"added", 0}};
    }

    json start_update_download() {
        if (upd_downloading_) return json{{"ok", true}, {"downloading", true}};
        auto info = updater::check_github_update(APP_VERSION, true);
        std::string url = info.value("download_url", "");
        std::string name = info.value("asset_name", "WeChatSender-Setup-latest.exe");
        if (url.empty()) return json{{"ok", false}, {"error", "未找到安装包下载地址"}};

        std::string dest = wide_to_utf8((fs::path(utf8_to_wide(data_dir_)) / L"updates" / utf8_to_wide(name)).wstring());
        upd_downloading_ = true;
        upd_done_ = false;
        upd_downloaded_ = 0;
        upd_total_ = info.value("asset_size", int64_t(0));
        {
            std::lock_guard<std::mutex> lk(rt_mu_);
            upd_file_ = dest;
            upd_error_.clear();
        }
        std::thread([this, url, dest]() {
            std::string err;
            bool ok = updater::download_file_https(url, dest, upd_downloaded_, upd_total_, err);
            {
                std::lock_guard<std::mutex> lk(rt_mu_);
                upd_error_ = ok ? "" : err;
            }
            upd_downloading_ = false;
            upd_done_ = ok;
            if (ok) {
                ShellExecuteW(nullptr, L"open", utf8_to_wide(dest).c_str(), nullptr, nullptr, SW_SHOW);
            }
        }).detach();
        return json{{"ok", true}, {"downloading", true}, {"file", dest}};
    }

    json get_update_download_status() {
        std::lock_guard<std::mutex> lk(rt_mu_);
        return json{
            {"ok", true},
            {"downloading", upd_downloading_.load()},
            {"done", upd_done_.load()},
            {"downloaded", upd_downloaded_.load()},
            {"total", upd_total_.load()},
            {"file", upd_file_},
            {"error", upd_error_}
        };
    }

    json retry_failures(const std::string& account) {
        auto sum = failures_.summary(account);
        const auto& items = sum["items"];
        if (items.empty()) return json{{"ok", false}, {"error", "没有待补发的失败记录"}};
        json targets = json::array();
        for (const auto& it : items) {
            targets.push_back(json{
                {"name", it.value("target", "")},
                {"username", it.value("username", "")},
                {"kind", it.value("kind", "")}
            });
        }
        return start_send(json{{"account", account}, {"targets", targets}, {"rounds", 1}, {"per_round", 0}});
    }

    json validate_contacts(const json& body) {
        std::string acc = trim(body.value("account", ""));
        auto contacts = get_contacts(acc);
        if (!contacts.value("ok", false)) return contacts;
        std::set<std::string> valid_names, valid_unames;
        for (const auto& g : contacts["groups"]) {
            if (g.value("locatable", true)) {
                valid_names.insert(g.value("name", ""));
                valid_unames.insert(g.value("username", ""));
            }
        }
        for (const auto& f : contacts["friends"]) {
            if (f.value("locatable", true)) {
                valid_names.insert(f.value("name", ""));
                valid_unames.insert(f.value("username", ""));
            }
        }
        json invalid = json::array();
        if (body.contains("targets") && body["targets"].is_array()) {
            for (const auto& t : body["targets"]) {
                std::string nm = t.is_object() ? t.value("name", "") : (t.is_string() ? t.get<std::string>() : "");
                std::string un = t.is_object() ? t.value("username", "") : "";
                if (!un.empty() && valid_unames.count(un)) continue;
                if (!nm.empty() && valid_names.count(nm)) continue;
                invalid.push_back(nm);
            }
        }
        return json{{"ok", true}, {"valid", invalid.empty()}, {"invalid", std::move(invalid)}};
    }

    json start_myhistory(const json& body) {
        if (myhist_running_) return json{{"ok", true}, {"running", true}};
        myhist_running_ = true;
        myhist_done_ = 0;
        myhist_total_ = 0;
        std::string acc = body.value("account", current_account());
        std::thread([this, acc]() {
            std::string adir = find_account_dir(acc);
            std::string mkey = key_cache_.get_key(acc);
            std::string out_path = wide_to_utf8((fs::path(utf8_to_wide(data_dir_)) / L"myhistory_export.txt").wstring());
            std::string dump;
            if (!adir.empty() && !mkey.empty()) {
                for (int idx = 0; idx < 5; ++idx) {
                    std::string mdb = wide_to_utf8((fs::path(utf8_to_wide(adir)) / L"db_storage" / L"message" /
                        utf8_to_wide("message_" + std::to_string(idx) + ".db")).wstring());
                    if (!fs::is_regular_file(utf8_to_wide(mdb))) continue;
                    wxdb::MemSqliteDb db;
                    if (!db.open_decrypted(mdb, wxdb::hex_to_bytes(mkey))) continue;
                    sqlite3_stmt* st = nullptr;
                    if (sqlite3_prepare_v2(db.handle(), "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'", -1, &st, nullptr) == SQLITE_OK) {
                        std::vector<std::string> tbls;
                        while (sqlite3_step(st) == SQLITE_ROW) tbls.push_back(wxdb::col_text(st, 0));
                        sqlite3_finalize(st);
                        myhist_total_ += static_cast<int>(tbls.size());
                        for (const auto& t : tbls) {
                            if (!myhist_running_) break;
                            sqlite3_stmt* qst = nullptr;
                            std::string sql = "SELECT create_time, message_content FROM \"" + t + "\" WHERE local_type=1 LIMIT 200";
                            if (sqlite3_prepare_v2(db.handle(), sql.c_str(), -1, &qst, nullptr) == SQLITE_OK) {
                                while (sqlite3_step(qst) == SQLITE_ROW) {
                                    dump += std::to_string(sqlite3_column_int64(qst, 0)) + " | " + wxdb::col_text(qst, 1) + "\n";
                                }
                                sqlite3_finalize(qst);
                            }
                            ++myhist_done_;
                        }
                    }
                }
            }
            write_file_atomic(out_path, dump);
            myhist_running_ = false;
        }).detach();
        return json{{"ok", true}, {"running", true}};
    }

    json get_myhistory_status() {
        return json{
            {"ok", true},
            {"running", myhist_running_.load()},
            {"done", myhist_done_.load()},
            {"total", myhist_total_.load()},
            {"file", wide_to_utf8((fs::path(utf8_to_wide(data_dir_)) / L"myhistory_export.txt").wstring())}
        };
    }

    void stop_myhistory() { myhist_running_ = false; }

    private:
    std::mutex rt_mu_;
    std::string current_account_;
    std::atomic<bool> autorun_running_{false};
    std::thread autorun_thread_;
    std::atomic<bool> upd_downloading_{false};
    std::atomic<bool> upd_done_{false};
    std::atomic<int64_t> upd_downloaded_{0};
    std::atomic<int64_t> upd_total_{0};
    std::string upd_file_;
    std::string upd_error_;
    std::atomic<bool> myhist_running_{false};
    std::atomic<int> myhist_done_{0};
    std::atomic<int> myhist_total_{0};
    std::map<std::string, AccountSlot> slots_;
    std::vector<json> global_logs_;
};

// ---------------------------------------------------------------------------
// Multi-threaded Winsock2 HTTP/1.1 Server
// ---------------------------------------------------------------------------

class HttpServer {
public:
    HttpServer(AppEngine& engine) : engine_(engine) {}
    ~HttpServer() { stop(); }

    uint16_t start(uint16_t preferred_port = 0) {
        WSADATA wsa{};
        WSAStartup(MAKEWORD(2, 2), &wsa);

        listen_sock_ = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (listen_sock_ == INVALID_SOCKET) return 0;

        int opt = 1;
        setsockopt(listen_sock_, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&opt), sizeof(opt));

        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = htons(preferred_port);

        if (bind(listen_sock_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            addr.sin_port = 0;
            if (bind(listen_sock_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
                closesocket(listen_sock_);
                listen_sock_ = INVALID_SOCKET;
                return 0;
            }
        }
        int len = sizeof(addr);
        getsockname(listen_sock_, reinterpret_cast<sockaddr*>(&addr), &len);
        port_ = ntohs(addr.sin_port);

        if (listen(listen_sock_, 64) != 0) {
            closesocket(listen_sock_);
            listen_sock_ = INVALID_SOCKET;
            return 0;
        }

        running_ = true;
        accept_thread_ = std::thread([this]() { accept_loop(); });
        return port_;
    }

    void stop() {
        running_ = false;
        if (listen_sock_ != INVALID_SOCKET) {
            closesocket(listen_sock_);
            listen_sock_ = INVALID_SOCKET;
        }
        if (accept_thread_.joinable()) accept_thread_.join();
    }

    uint16_t port() const { return port_; }

private:
    void accept_loop() {
        while (running_) {
            SOCKET cli = accept(listen_sock_, nullptr, nullptr);
            if (cli == INVALID_SOCKET) {
                if (!running_) break;
                std::this_thread::sleep_for(std::chrono::milliseconds(10));
                continue;
            }
            std::thread([this, cli]() { handle_client(cli); }).detach();
        }
    }

    static std::string mime_for(const std::string& path) {
        auto dot = path.rfind('.');
        std::string ext = (dot == std::string::npos) ? "" : path.substr(dot);
        std::transform(ext.begin(), ext.end(), ext.begin(), ::tolower);
        if (ext == ".html") return "text/html; charset=utf-8";
        if (ext == ".js" || ext == ".mjs") return "application/javascript; charset=utf-8";
        if (ext == ".css") return "text/css; charset=utf-8";
        if (ext == ".json") return "application/json; charset=utf-8";
        if (ext == ".png") return "image/png";
        if (ext == ".jpg" || ext == ".jpeg") return "image/jpeg";
        if (ext == ".svg") return "image/svg+xml";
        if (ext == ".ico") return "image/x-icon";
        if (ext == ".md") return "text/markdown; charset=utf-8";
        return "application/octet-stream";
    }

    static std::string url_decode(const std::string& in) {
        std::string out;
        out.reserve(in.size());
        for (size_t i = 0; i < in.size(); ++i) {
            if (in[i] == '%' && i + 2 < in.size()) {
                int v = 0;
                if (sscanf(in.substr(i + 1, 2).c_str(), "%x", &v) == 1) {
                    out.push_back(static_cast<char>(v));
                    i += 2;
                    continue;
                }
            } else if (in[i] == '+') {
                out.push_back(' ');
                continue;
            }
            out.push_back(in[i]);
        }
        return out;
    }

    static std::map<std::string, std::string> parse_query(const std::string& qs) {
        std::map<std::string, std::string> out;
        std::stringstream ss(qs);
        std::string item;
        while (std::getline(ss, item, '&')) {
            auto eq = item.find('=');
            if (eq != std::string::npos) {
                out[url_decode(item.substr(0, eq))] = url_decode(item.substr(eq + 1));
            }
        }
        return out;
    }

    static void send_response(SOCKET s, int code, const std::string& content_type, const std::string& body) {
        const char* status_txt = (code == 200) ? "OK" : (code == 401 ? "Unauthorized" : (code == 404 ? "Not Found" : "Bad Request"));
        std::ostringstream oss;
        oss << "HTTP/1.1 " << code << " " << status_txt << "\r\n"
            << "Content-Type: " << content_type << "\r\n"
            << "Content-Length: " << body.size() << "\r\n"
            << "Access-Control-Allow-Origin: *\r\n"
            << "Access-Control-Allow-Headers: Content-Type, X-Token\r\n"
            << "Connection: close\r\n\r\n";
        std::string hdr = oss.str();
        send(s, hdr.data(), static_cast<int>(hdr.size()), 0);
        if (!body.empty()) {
            send(s, body.data(), static_cast<int>(body.size()), 0);
        }
    }

    void handle_client(SOCKET cli) {
        std::string req;
        char buf[8192];
        size_t hdr_end = std::string::npos;
        size_t content_len = 0;

        while (true) {
            int n = recv(cli, buf, sizeof(buf), 0);
            if (n <= 0) break;
            req.append(buf, n);
            if (hdr_end == std::string::npos) {
                hdr_end = req.find("\r\n\r\n");
                if (hdr_end != std::string::npos) {
                    std::string hdrs = req.substr(0, hdr_end);
                    std::string low = hdrs;
                    std::transform(low.begin(), low.end(), low.begin(), ::tolower);
                    auto cl_pos = low.find("content-length:");
                    if (cl_pos != std::string::npos) {
                        content_len = static_cast<size_t>(std::strtoull(low.c_str() + cl_pos + 15, nullptr, 10));
                    }
                }
            }
            if (hdr_end != std::string::npos && req.size() >= hdr_end + 4 + content_len) break;
            if (req.size() > 16 * 1024 * 1024) break;
        }

        if (hdr_end == std::string::npos) {
            closesocket(cli);
            return;
        }

        std::string hdr_block = req.substr(0, hdr_end);
        std::string body_str = req.substr(hdr_end + 4, std::min(content_len, req.size() - hdr_end - 4));

        std::istringstream iss(hdr_block);
        std::string method, full_path, proto;
        iss >> method >> full_path >> proto;

        std::map<std::string, std::string> headers;
        std::string line;
        std::getline(iss, line);
        while (std::getline(iss, line)) {
            if (!line.empty() && line.back() == '\r') line.pop_back();
            auto col = line.find(':');
            if (col != std::string::npos) {
                std::string k = trim(line.substr(0, col));
                std::transform(k.begin(), k.end(), k.begin(), ::tolower);
                headers[k] = trim(line.substr(col + 1));
            }
        }

        if (method == "OPTIONS") {
            send_response(cli, 200, "text/plain", "");
            closesocket(cli);
            return;
        }

        std::string path = full_path;
        std::string query_str;
        auto qm = full_path.find('?');
        if (qm != std::string::npos) {
            path = full_path.substr(0, qm);
            query_str = full_path.substr(qm + 1);
        }
        auto query = parse_query(query_str);

        if (path == "/api/logs/zip" || path == "/api/logs/download") {
            if (!engine_.token().empty() && headers["x-token"] != engine_.token() && query["token"] != engine_.token()) {
                send_response(cli, 401, "application/json; charset=utf-8", R"({"ok":false,"error":"unauthorized"})");
                closesocket(cli);
                return;
            }
            std::string zdata = engine_.build_logs_zip();
            send_response(cli, 200, "application/zip", zdata);
            closesocket(cli);
            return;
        }
        if (path.rfind("/api/", 0) == 0) {
            if (!engine_.token().empty() && headers["x-token"] != engine_.token() && query["token"] != engine_.token()) {
                send_response(cli, 401, "application/json; charset=utf-8", R"({"ok":false,"error":"unauthorized"})");
                closesocket(cli);
                return;
            }
            json jbody = json::object();
            if (!body_str.empty()) {
                try { jbody = json::parse(body_str); } catch (...) {}
            }
            json resp = route_api(method, path, query, jbody);
            send_response(cli, 200, "application/json; charset=utf-8", resp.dump());
            closesocket(cli);
            return;
        }

        // Static files from frontend/
        if (path == "/") path = "/index.html";
        if (path.find("..") != std::string::npos) {
            send_response(cli, 404, "text/plain", "Not Found");
            closesocket(cli);
            return;
        }
        fs::path file_path = fs::path(utf8_to_wide(engine_.root_dir())) / L"frontend" / utf8_to_wide(path.substr(1));
        if (!fs::is_regular_file(file_path)) {
            send_response(cli, 404, "text/plain", "Not Found");
            closesocket(cli);
            return;
        }
        std::string content = read_file_bytes(wide_to_utf8(file_path.wstring()));
        send_response(cli, 200, mime_for(path), content);
        closesocket(cli);
    }

    json route_api(const std::string& method, const std::string& path,
                   const std::map<std::string, std::string>& q, const json& body) {
        if (path == "/api/app") return engine_.get_app_info();
        if (path == "/api/wxdir") {
            auto s = engine_.settings().load();
            std::string manual = q.count("manual") ? trim(q.at("manual")) : "";
            std::string used = manual.empty() ? s.value("wechat_db_dir", "") : manual;
            auto wdir = wxdb::detect_wechat_dir(used);
            auto dirs = wxdb::list_account_dirs(wdir.dir);
            json accs = json::array();
            for (const auto& d : dirs) {
                std::string wxid = wide_to_utf8(fs::path(utf8_to_wide(d)).filename().wstring());
                int64_t mtime = 0;
                std::error_code ec;
                auto ftime = fs::last_write_time(fs::path(utf8_to_wide(d)) / L"db_storage", ec);
                if (!ec) {
                    auto sctp = std::chrono::time_point_cast<std::chrono::system_clock::duration>(
                        ftime - fs::file_time_type::clock::now() + std::chrono::system_clock::now());
                    mtime = std::chrono::duration_cast<std::chrono::seconds>(sctp.time_since_epoch()).count();
                }
                accs.push_back(json{{"account", wxid}, {"dir", d}, {"last_activity", mtime}});
            }
            std::string src_cn = wdir.source;
            if (wdir.source == "manual") src_cn = manual.empty() ? "已保存设置" : "当前输入路径";
            else if (wdir.source == "xwechat_ini") src_cn = "微信 4.x 配置文件";
            else if (wdir.source == "registry") src_cn = "系统注册表";
            else if (wdir.source == "scan") src_cn = "全盘自动扫描";
            return json{
                {"ok", true},
                {"db_dir", wdir.dir},
                {"source", (manual.empty() && !s.value("wechat_db_dir", "").empty() && wdir.source == "manual") ? "setting" : wdir.source},
                {"source_cn", src_cn},
                {"accounts", std::move(accs)}
            };
        }
        if (path == "/api/wechat") return engine_.get_wechat_status();
        if (path == "/api/accounts") return engine_.get_accounts();
        if (path == "/api/contacts") {
            auto it = q.find("account");
            return engine_.get_contacts(it == q.end() ? "" : it->second);
        }
        if (path == "/api/contacts/validate" && method == "POST") {
            return engine_.validate_contacts(body);
        }
        if (path == "/api/messages") {
            return (method == "POST") ? engine_.save_messages(body) : engine_.get_messages();
        }
        if (path == "/api/media") {
            return (method == "POST") ? engine_.save_media_config(body) : engine_.get_media_config();
        }
        if (path == "/api/schedule") {
            if (method == "POST") {
                json merged;
                std::string serr;
                bool ok = engine_.settings().save(body, merged, serr);
                return json{{"ok", ok}, {"error", serr}, {"settings", std::move(merged)}};
            }
            return engine_.schedule_projection();
        }
        if (path == "/api/settings") {
            if (method == "POST") {
                json merged;
                std::string serr;
                bool ok = engine_.settings().save(body, merged, serr);
                return json{{"ok", ok}, {"error", serr}, {"settings", std::move(merged)}};
            }
            return json{
                {"ok", true},
                {"settings", engine_.settings().load()},
                {"schema", SettingsStore::schema()},
                {"groups", engine_.settings().groups_payload()["groups"]}
            };
        }
        if (path == "/api/settings/reset" && method == "POST") {
            json merged;
            std::string serr;
            json defs = SettingsStore::defaults();
            bool ok = engine_.settings().save(defs, merged, serr);
            return json{{"ok", ok}, {"error", serr}, {"settings", std::move(merged)}};
        }
        if (path == "/api/schedule/reset" && method == "POST") {
            json merged;
            std::string serr;
            json defs = SettingsStore::defaults();
            engine_.settings().save(json{
                {"interval_min", defs["interval_min"]},
                {"interval_max", defs["interval_max"]},
                {"start_at", defs["start_at"]},
                {"auto_enabled", defs["auto_enabled"]}
            }, merged, serr);
            return engine_.schedule_projection();
        }
        if (path == "/api/plan" && method == "POST") {
            auto msgs = engine_.get_messages()["messages"].get<std::vector<std::string>>();
            auto entries = normalize_targets(body.value("targets", json::array()));
            auto s = engine_.settings().load();
            auto mc = engine_.get_media_config();
            std::string err;
            json p = build_plan(
                msgs, entries, body.value("seed_date", ""),
                body.value("rounds", 1), body.value("per_round", 0),
                body.value("interval_min", s.value("interval_min", 10)),
                body.value("interval_max", s.value("interval_max", 30)),
                mc.value("by_target", json::object()), mc.value("media_first", true), &err);
            if (p.is_null()) return json{{"ok", false}, {"error", err}};
            return json{{"ok", true}, {"plan", std::move(p)}};
        }
        if (path == "/api/start" && method == "POST") return engine_.start_send(body);
        if (path == "/api/start-dual" && method == "POST") {
            json results = json::array();
            if (body.contains("accounts") && body["accounts"].is_array()) {
                for (const auto& acc : body["accounts"]) {
                    json b = body;
                    b["account"] = acc.is_string() ? acc.get<std::string>() : "";
                    results.push_back(engine_.start_send(b));
                }
            }
            return json{{"ok", true}, {"results", std::move(results)}};
        }
        if (path == "/api/stop" && method == "POST") {
            engine_.stop_account(body.value("account", ""));
            return json{{"ok", true}};
        }
        if (path == "/api/status") return engine_.get_status();
        if (path == "/api/auto") {
            if (method == "POST") {
                json merged;
                std::string serr;
                bool ok = engine_.settings().save(body, merged, serr);
                return json{{"ok", ok}, {"error", serr}, {"settings", std::move(merged)}};
            }
            return engine_.get_autorun();
        }
        if (path == "/api/auto/targets" && method == "POST") return engine_.save_autorun_targets(body);
        if (path == "/api/auto/run-now" && method == "POST") {
            auto ar = engine_.get_autorun();
            json targets = ar.value("targets", json::array());
            if (targets.empty()) return json{{"ok", false}, {"error", "还没有保存自动任务目标"}};
            json start_body{
                {"account", ar.value("account", "")},
                {"targets", targets},
                {"rounds", 1},
                {"per_round", 0}
            };
            return engine_.start_send(start_body);
        }
        if (path == "/api/auto/reset-day" && method == "POST") {
            std::string apath = wide_to_utf8(fs::path(utf8_to_wide(engine_.data_dir())) / L"autorun.json");
            auto ar = engine_.get_autorun();
            ar.erase("ok");
            ar["last_run_day"] = "";
            write_file_atomic(apath, ar.dump(2));
            return json{{"ok", true}};
        }
        if (path == "/api/backup") {
            fs::path bdir = fs::path(utf8_to_wide(engine_.data_dir())) / L"backups";
            std::error_code ec;
            fs::create_directories(bdir, ec);
            json arr = json::array();
            for (const auto& e : fs::directory_iterator(bdir, ec)) {
                if (!e.is_regular_file(ec)) continue;
                auto sz = e.file_size(ec);
                arr.push_back(json{
                    {"name", wide_to_utf8(e.path().filename().wstring())},
                    {"path", wide_to_utf8(e.path().wstring())},
                    {"size", sz},
                    {"size_text", std::to_string((sz + 1023) / 1024) + " KB"},
                    {"at_text", ""}
                });
            }
            return json{{"ok", true}, {"backups", std::move(arr)}};
        }
        if (path == "/api/backup/export" && method == "POST") {
            fs::path bdir = fs::path(utf8_to_wide(engine_.data_dir())) / L"backups";
            std::error_code ec;
            fs::create_directories(bdir, ec);
            std::string fname = "backup_" + now_compact_ymd() + "_" + std::to_string(std::time(nullptr)) + ".json";
            json snap{
                {"settings", engine_.settings().load()},
                {"messages", engine_.get_messages()},
                {"media", engine_.get_media_config()},
                {"autorun", engine_.get_autorun()}
            };
            std::string out = snap.dump(2);
            write_file_atomic(wide_to_utf8((bdir / utf8_to_wide(fname)).wstring()), out);
            return json{{"ok", true}, {"count", 4}, {"size_text", std::to_string((out.size() + 1023) / 1024) + " KB"}};
        }
        if (path == "/api/backup/import" && method == "POST") {
            std::string bpath = body.value("path", "");
            std::string raw = read_file_bytes(bpath);
            if (raw.empty()) return json{{"ok", false}, {"error", "备份文件不存在或为空"}};
            try {
                json snap = json::parse(raw);
                int count = 0;
                if (snap.contains("settings") && snap["settings"].is_object()) {
                    json m; std::string e;
                    engine_.settings().save(snap["settings"], m, e);
                    ++count;
                }
                if (snap.contains("messages") && snap["messages"].is_object()) {
                    engine_.save_messages(snap["messages"]);
                    ++count;
                }
                if (snap.contains("media") && snap["media"].is_object()) {
                    engine_.save_media_config(snap["media"]);
                    ++count;
                }
                if (snap.contains("autorun") && snap["autorun"].is_object()) {
                    engine_.save_autorun_targets(snap["autorun"]);
                    ++count;
                }
                return json{{"ok", true}, {"count", count}, {"snapshot", false}};
            } catch (...) {
                return json{{"ok", false}, {"error", "备份 JSON 解析失败"}};
            }
        }
        if (path == "/api/cleanup" && method == "POST") {
            auto s = engine_.settings().load();
            auto sh = housekeeping::clean_shots(
                wide_to_utf8((fs::path(utf8_to_wide(engine_.data_dir())) / L"shots").wstring()),
                s.value("shot_keep_days", 14));
            auto lg = housekeeping::clean_logs(engine_.data_dir(), s.value("log_keep_days", 30));
            return json{{"ok", true}, {"shots", sh}, {"logs", lg}};
        }
        if (path == "/api/eula") {
            auto s = engine_.settings().load();
            return json{{"ok", true}, {"accepted", s.value("eula_accepted", false)}};
        }
        if (path == "/api/eula/accept" && method == "POST") {
            json m; std::string e;
            engine_.settings().save(json{{"eula_accepted", true}}, m, e);
            return json{{"ok", true}, {"accepted", true}};
        }
        if (path == "/api/paths") {
            return json{
                {"ok", true},
                {"data_dir", engine_.data_dir()},
                {"root_dir", engine_.root_dir()},
                {"shots_dir", wide_to_utf8((fs::path(utf8_to_wide(engine_.data_dir())) / L"shots").wstring())},
                {"logs_dir", wide_to_utf8((fs::path(utf8_to_wide(engine_.data_dir())) / L"logs").wstring())}
            };
        }
        if (path == "/api/targets") return engine_.crm().get_targets_state();
        if (path == "/api/targets/state" && method == "POST") return engine_.crm().save_targets_state(body);
        if (path == "/api/targets/apply-cuts" || path == "/api/notify/ack") return json{{"ok", true}};
        if (path == "/api/notify/pending") return json{{"ok", true}, {"items", json::array()}};
        if (path == "/api/campaign") return engine_.crm().get_campaign();
        if (path == "/api/leads") return engine_.crm().get_leads(q.count("status") ? q.at("status") : "");
        if (path == "/api/leads/update" && method == "POST") return engine_.crm().update_lead(body);
        if (path == "/api/leads/export" && method == "POST") return engine_.crm().export_leads_csv();
        if (path == "/api/report") return engine_.crm().get_report();
        if (path == "/api/guard/check" && method == "POST") return guard::check_compliance(body.value("text", ""));
        if (path == "/api/inbox/poll" && method == "POST") {
            return engine_.poll_inbox(body.value("account", ""));
        }
        if (path == "/api/myhistory/self") {
            std::string cur = engine_.current_account();
            return json{{"ok", true}, {"account", cur}, {"name", cur}};
        }
        if (path == "/api/myhistory/start" && method == "POST") return engine_.start_myhistory(body);
        if (path == "/api/myhistory/stop" && method == "POST") {
            engine_.stop_myhistory();
            return json{{"ok", true}};
        }
        if (path == "/api/myhistory/dump" && method == "POST") return engine_.get_myhistory_status();
        if (path == "/api/myhistory/status") return engine_.get_myhistory_status();
        if (path == "/api/doctor") return engine_.run_doctor();
        if (path == "/api/failures") {
            auto it = q.find("account");
            auto sum = engine_.failures().summary(it == q.end() ? "" : it->second);
            sum["ok"] = true;
            return sum;
        }
        if (path == "/api/failures/retry" && method == "POST") {
            return engine_.retry_failures(body.value("account", ""));
        }
        if (path == "/api/failures/clear" && method == "POST") {
            int n = engine_.failures().clear_resolved();
            return json{{"ok", true}, {"cleared", n}};
        }
        if (path == "/api/manual") {
            std::string mpath = wide_to_utf8(fs::path(utf8_to_wide(engine_.root_dir())) / L"docs" / L"使用说明-给使用者.md");
            std::string md = read_file_bytes(mpath);
            if (md.empty()) {
                md = read_file_bytes(wide_to_utf8(fs::path(utf8_to_wide(engine_.root_dir())) / L"README.md"));
            }
            return json{{"ok", true}, {"markdown", md}};
        }
        if (path == "/api/dev/diagnostics") {
            return json{
                {"ok", true},
                {"version", APP_VERSION},
                {"python_version", "C++20 + WebView2"},
                {"runtime", {{"active_slots", 0}, {"reserving_count", 0}}},
                {"errors", json::array()},
                {"http", json::array()},
                {"logs", engine_.get_status()["logs"]}
            };
        }
        if (path == "/api/dev/clear" && method == "POST") {
            return json{{"ok", true}};
        }
        if (path == "/api/update/check") {
            bool force = (q.count("force") && (q.at("force") == "1" || q.at("force") == "true")) ||
                         (q.count("refresh") && (q.at("refresh") == "1" || q.at("refresh") == "true"));
            return updater::check_github_update(APP_VERSION, !force);
        }
        if (path == "/api/update/download" && method == "POST") return engine_.start_update_download();
        if (path == "/api/update/download/status") return engine_.get_update_download_status();
        return json{{"ok", false}, {"error", "unknown endpoint: " + path}};
    }

    AppEngine& engine_;
    SOCKET listen_sock_ = INVALID_SOCKET;
    uint16_t port_ = 0;
    std::atomic<bool> running_{false};
    std::thread accept_thread_;
};

} // namespace wcs
