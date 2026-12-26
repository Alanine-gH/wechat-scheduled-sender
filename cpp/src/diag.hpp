#pragma once
#include "common.hpp"
#include <map>
#include <mutex>

namespace wcs {

// 启动与渲染诊断：把「为什么白屏」这类一次性事实落到磁盘日志，
// 界面坏掉时用户也能通过托盘「生成排查日志包」把证据交回来。
//
// 设计约束：
//   - 只写不读业务数据，不含账号、群名、消息正文（隐私红线）；
//   - 任何写入失败都必须静默降级，绝不能影响主流程；
//   - 单文件按天追加，便于用户直接回传。
class Diag {
public:
    static void init(const std::string& data_dir) {
        std::lock_guard<std::mutex> lk(mu_);
        data_dir_ = data_dir;
        std::error_code ec;
        fs::create_directories(fs::path(utf8_to_wide(data_dir_)) / L"logs", ec);
        log_path_ = wide_to_utf8((fs::path(utf8_to_wide(data_dir_)) / L"logs" /
                                  (L"startup-" + utf8_to_wide(now_compact_ymd()) + L".log")).wstring());
    }

    // 追加一行启动日志（失败静默）
    static void log(const std::string& msg) {
        std::lock_guard<std::mutex> lk(mu_);
        if (log_path_.empty()) return;
        std::ofstream f(fs::path(utf8_to_wide(log_path_)), std::ios::binary | std::ios::app);
        if (!f.is_open()) return;
        f << now_time_hms() << " " << msg << "\n";
    }

    // 记录一条环境事实（WebView2 版本、兼容模式开关等）
    static void fact(const std::string& key, const std::string& value) {
        std::lock_guard<std::mutex> lk(mu_);
        facts_[key] = value;
    }

    static std::string log_path() {
        std::lock_guard<std::mutex> lk(mu_);
        return log_path_;
    }

    // 汇总成文本，进排查日志包
    static std::string collect() {
        std::lock_guard<std::mutex> lk(mu_);
        std::string out = "=== 环境事实 ===\n";
        for (const auto& kv : facts_) out += kv.first + ": " + kv.second + "\n";
        out += "\n=== 启动日志 ===\n";
        if (!log_path_.empty()) out += read_file_bytes(fs::path(utf8_to_wide(log_path_)));
        return out;
    }

private:
    inline static std::mutex mu_;
    inline static std::string data_dir_;
    inline static std::string log_path_;
    inline static std::map<std::string, std::string> facts_;
};

} // namespace wcs
