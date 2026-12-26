#pragma once
#include "common.hpp"
#include <set>

namespace wcs {

inline constexpr int INTERVAL_MIN_BOUND = 1;
inline constexpr int INTERVAL_MAX_BOUND = 36000;
inline constexpr int DEFAULT_INTERVAL_MIN = 180;
inline constexpr int DEFAULT_INTERVAL_MAX = 300;

class SettingsStore {
public:
    explicit SettingsStore(std::string data_dir) : data_dir_(std::move(data_dir)) {}

    static json defaults() {
        return json{
            {"message_mode", "line"},
            {"use_campaign", false},
            {"start_at", "20:00"},
            {"hook_delay_minutes", 30.0},
            {"hook_days", json::array({"tue", "thu", "sat"})},
            {"run_days", json::array()},
            {"send_window_start", "08:00"},
            {"send_window_end", "22:00"},
            {"enforce_window", false},
            {"weekly_cap", 0},
            {"daily_cap", 0},
            {"run_cap", 0},
            {"max_fail_streak", 3},
            {"interval_unit", "seconds"},
            {"interval_min", DEFAULT_INTERVAL_MIN},
            {"interval_max", DEFAULT_INTERVAL_MAX},
            {"cooldown_every", 0},
            {"cooldown_seconds", 60},
            {"retry_times", 1},
            {"retry_delay_seconds", 3},
            {"verify_timeout", 8},
            {"clear_input_before", true},
            {"shot_enabled", true},
            {"silent_send", true},
            {"silent_hook", false},
            {"auto_enabled", false},
            {"auto_check_seconds", 60},
            {"auto_grace_minutes", 30},
            {"inbox_auto_poll", false},
            {"inbox_poll_seconds", 300},
            {"keywords_need", json::array({"客户", "收购", "发票", "台账", "备案", "自产", "承包",
                                           "合作社", "税负", "个体户", "一般纳税人", "反向开票",
                                           "收储", "经纪人", "账务", "企业", "公司", "加工厂",
                                           "贸易", "代账", "事务所", "分润", "合作"})},
            {"keywords_hook", json::array({"资料", "清单", "模板", "表格", "pdf", "发我", "要一份",
                                           "来一份", "怎么领", "领取"})},
            {"lead_notify", true},
            {"lead_notify_seconds", 60},
            {"log_keep_days", 30},
            {"shot_keep_days", 30},
            {"pan_url", "https://pan.baidu.com/s/1uX-YcOyonI7ALNkEY-WtnQ?pwd=c26c"},
            {"pan_code", "c26c"},
            {"wechat_db_dir", ""},
            {"my_nickname", ""},
            {"myhistory_pages", 3},
            {"myhistory_names_extra", json::array()},
            {"compat_mode", false},
        };
    }

    static json schema() {
        return json::array({
            {{"key","interval_min"},{"group","节奏"},{"label","间隔下限（秒）"},{"type","number"},{"min",INTERVAL_MIN_BOUND},{"max",INTERVAL_MAX_BOUND},{"step",1},{"integer",true},{"help","相邻两条之间随机等待的整数秒下限"},{"desc","两条消息之间最少等待的整数秒数。正式批量发送建议设为 180~300 秒。"}},
            {{"key","interval_max"},{"group","节奏"},{"label","间隔上限（秒）"},{"type","number"},{"min",INTERVAL_MIN_BOUND},{"max",INTERVAL_MAX_BOUND},{"step",1},{"integer",true},{"help","相邻两条之间随机等待的整数秒上限"},{"desc","两条消息之间最多等待的整数秒数。"}},
            {{"key","cooldown_every"},{"group","节奏"},{"label","每 N 条休息一次"},{"type","number"},{"min",0},{"max",999},{"help","0 = 关闭"},{"desc","累计发送满指定条数后强制暂停休息。"}},
            {{"key","cooldown_seconds"},{"group","节奏"},{"label","休息时长（秒）"},{"type","number"},{"min",0},{"max",3600},{"help","触发分段休息后的暂停秒数"},{"desc","达到阈值后的暂停秒数。"}},
            {{"key","daily_cap"},{"group","限额"},{"label","每群每日上限"},{"type","number"},{"min",0},{"max",99},{"help","0 = 不限"},{"desc","每天最多向同一个群发送的消息条数。"}},
            {{"key","weekly_cap"},{"group","限额"},{"label","每群每周上限"},{"type","number"},{"min",0},{"max",999},{"help","0 = 不限"},{"desc","每周累计向同一个群发送的消息条数上限。"}},
            {{"key","run_cap"},{"group","限额"},{"label","单次运行总条数上限"},{"type","number"},{"min",0},{"max",99999},{"help","0 = 不限"},{"desc","单次执行最多发送的总条数上限。"}},
            {{"key","max_fail_streak"},{"group","限额"},{"label","连续失败 N 条中止"},{"type","number"},{"min",0},{"max",99},{"help","0 = 不中止"},{"desc","连续失败达到设定条数自动中止任务。"}},
            {{"key","retry_times"},{"group","可靠性"},{"label","单条失败重试次数"},{"type","number"},{"min",0},{"max",5},{"help","0 = 不重试"},{"desc","发送失败时自动重试次数。"}},
            {{"key","retry_delay_seconds"},{"group","可靠性"},{"label","重试间隔（秒）"},{"type","number"},{"min",1},{"max",60},{"help","失败后等几秒再试"},{"desc","重试前等待秒数。"}},
            {{"key","verify_timeout"},{"group","可靠性"},{"label","回读校验最长等待（秒）"},{"type","number"},{"min",2},{"max",30},{"help","等待数据库回读确认的最长秒数"},{"desc","触发发送后等待数据库回读确认的最长秒数。"}},
            {{"key","clear_input_before"},{"group","可靠性"},{"label","发送前清空输入框"},{"type","bool"},{"help","避免残留混入"},{"desc","发送前清空微信输入框。"}},
            {{"key","shot_enabled"},{"group","可靠性"},{"label","发送后自动截图存档"},{"type","bool"},{"help","关闭后不再写 shots/ 目录"},{"desc","发送完成后自动保存截图。"}},
            {{"key","silent_send"},{"group","可靠性"},{"label","静默发送（发送后自动恢复原窗口）"},{"type","bool"},{"help","发完自动把微信退回托盘/原窗口并恢复焦点"},{"desc","仅在发送瞬间唤醒微信，发完立即退回原状态。"}},
            {{"key","silent_hook"},{"group","可靠性"},{"label","实验性：无感透明隐身（自动多级降级）"},{"type","bool"},{"help","默认关闭以保证最高兼容性"},{"desc","发送期间窗口透明，失败自动降级。"}},
            {{"key","wechat_db_dir"},{"group","微信连接"},{"label","微信文件目录"},{"type","text"},{"help","留空自动查找"},{"desc","指定本机微信数据根目录。"}},
            {{"key","enforce_window"},{"group","发送时段"},{"label","启用发送时段限制"},{"type","bool"},{"help","只在此时间段内发送"},{"desc","启用每日允许发送时间段。"}},
            {{"key","send_window_start"},{"group","发送时段"},{"label","时段起"},{"type","time"},{"help","每日开始时间"},{"desc","开始时刻（24 小时制）。"}},
            {{"key","send_window_end"},{"group","发送时段"},{"label","时段止"},{"type","time"},{"help","每日结束时间"},{"desc","结束时刻（24 小时制）。"}},
            {{"key","run_days"},{"group","发送时段"},{"label","允许投放日（全不选=每天）"},{"type","weekdays"},{"help","不勾代表每天都发"},{"desc","限定每周可发送的星期。"}},
            {{"key","start_at"},{"group","内容编排"},{"label","每日开跑时间"},{"type","time"},{"help","第一条消息发送时刻"},{"desc","编排模式每日开跑时刻。"}},
            {{"key","hook_delay_minutes"},{"group","内容编排"},{"label","资料钩子延迟（分钟）"},{"type","number"},{"min",1},{"max",180},{"help","发完主文案几分钟后补资料钩子"},{"desc","主文案发送后延迟补发资料钩子的分钟数。"}},
            {{"key","hook_days"},{"group","内容编排"},{"label","资料钩子只在这些天发"},{"type","weekdays"},{"help","只在选中的星期几跟进资料钩子"},{"desc","每周跟进资料钩子的日期。"}},
            {{"key","auto_check_seconds"},{"group","自动运行"},{"label","守护线程检查间隔（秒）"},{"type","number"},{"min",10},{"max",600},{"help","到点自动运行检查频率"},{"desc","后台守护线程检查间隔秒数。"}},
            {{"key","auto_grace_minutes"},{"group","自动运行"},{"label","过点补跑宽限（分钟）"},{"type","number"},{"min",0},{"max",720},{"help","0 = 过了点不补跑"},{"desc","启动晚于预定触发时间时的补跑宽限分钟数。"}},
            {{"key","inbox_poll_seconds"},{"group","接收"},{"label","轮询间隔（秒）"},{"type","number"},{"min",30},{"max",3600},{"help","自动轮询私聊间隔秒数"},{"desc","自动轮询私聊消息间隔。"}},
            {{"key","keywords_need"},{"group","接收"},{"label","高意向关键词"},{"type","list"},{"help","每行一个关键词"},{"desc","命中后标记为高意向线索。"}},
            {{"key","keywords_hook"},{"group","接收"},{"label","低意向关键词"},{"type","list"},{"help","每行一个关键词"},{"desc","命中后标记为低意向。"}},
            {{"key","lead_notify"},{"group","接收"},{"label","高意向线索弹桌面通知"},{"type","bool"},{"help","有高意向私聊时提醒"},{"desc","捕获高意向线索时弹窗提醒。"}},
            {{"key","lead_notify_seconds"},{"group","接收"},{"label","通知检查间隔（秒）"},{"type","number"},{"min",15},{"max",3600},{"help","检查新线索频率"},{"desc","桌面通知检查间隔秒数。"}},
            {{"key","my_nickname"},{"group","我的群消息"},{"label","补充昵称"},{"type","text"},{"help","多个用 | 分隔"},{"desc","群内发言昵称兜底。"}},
            {{"key","myhistory_pages"},{"group","我的群消息"},{"label","界面截屏最多翻几屏"},{"type","number"},{"min",1},{"max",10},{"help","翻屏次数上限"},{"desc","向上翻屏次数上限。"}},
            {{"key","myhistory_names_extra"},{"group","我的群消息"},{"label","追加控件候选名"},{"type","list"},{"help","一行一个控件名"},{"desc","UIA 控件候选名兜底。"}},
            {{"key","log_keep_days"},{"group","清理"},{"label","日志保留天数"},{"type","number"},{"min",1},{"max",3650},{"help","历史日志保留天数"},{"desc","logs/ 保留天数。"}},
            {{"key","shot_keep_days"},{"group","清理"},{"label","截图保留天数"},{"type","number"},{"min",1},{"max",3650},{"help","发送截图保留天数"},{"desc","shots/ 保留天数。"}},
            {{"key","pan_url"},{"group","关于"},{"label","百度网盘分享链接"},{"type","text"},{"help","备用网盘下载地址"},{"desc","主界面检查更新展示用。"}},
            {{"key","pan_code"},{"group","关于"},{"label","百度网盘提取码"},{"type","text"},{"help","4 位提取码"},{"desc","备用网盘提取码。"}},
            {{"key","compat_mode"},{"group","兼容"},{"label","兼容模式（界面渲染异常时启用）"},{"type","bool"},{"help","界面空白时开启"},{"desc","部分电脑的旧显卡或旧 WebView2 运行时会导致界面整页空白。开启后界面改用朴素样式（关闭毛玻璃与动画），并在下次启动时改用软件渲染。若是刚开启，需要重启程序才生效。"}},
        });
    }

    json load() const {
        std::lock_guard<std::mutex> lk(mu_);
        json out = defaults();
        fs::path p = fs::path(utf8_to_wide(data_dir_)) / L"settings.json";
        std::string raw = read_file_bytes(p);
        if (!raw.empty()) {
            try {
                json parsed = json::parse(raw);
                if (parsed.is_object()) {
                    for (auto it = parsed.begin(); it != parsed.end(); ++it) {
                        out[it.key()] = it.value();
                    }
                }
            } catch (...) {}
        }
        // 旧版分钟迁移到整数秒
        if (out.value("interval_unit", "") != "seconds") {
            out["interval_unit"] = "seconds";
            out["interval_min"] = DEFAULT_INTERVAL_MIN;
            out["interval_max"] = DEFAULT_INTERVAL_MAX;
        }
        return out;
    }

    bool save(const json& patch, json& out_merged, std::string& err) {
        std::lock_guard<std::mutex> lk(mu_);
        json cur = defaults();
        fs::path p = fs::path(utf8_to_wide(data_dir_)) / L"settings.json";
        std::string raw = read_file_bytes(p);
        if (!raw.empty()) {
            try {
                json parsed = json::parse(raw);
                if (parsed.is_object()) {
                    for (auto it = parsed.begin(); it != parsed.end(); ++it) cur[it.key()] = it.value();
                }
            } catch (...) {}
        }
        if (patch.is_object()) {
            for (auto it = patch.begin(); it != patch.end(); ++it) {
                cur[it.key()] = it.value();
            }
        }
        int imin = cur.value("interval_min", DEFAULT_INTERVAL_MIN);
        int imax = cur.value("interval_max", DEFAULT_INTERVAL_MAX);
        if (imin < INTERVAL_MIN_BOUND || imax > INTERVAL_MAX_BOUND || imin > imax) {
            err = "发送间隔必须在 1~36000 整数秒之间且下限不能大于上限";
            return false;
        }
        cur["interval_unit"] = "seconds";
        if (!write_file_atomic(p, cur.dump(2))) {
            err = "写入 settings.json 失败";
            return false;
        }
        out_merged = cur;
        return true;
    }

    json get(const std::string& key, const json& fallback = nullptr) const {
        json all = load();
        if (all.contains(key)) return all[key];
        return fallback;
    }

    json groups_payload() const {
        json cur = load();
        json sch = schema();
        static const std::vector<std::string> primary_groups = {"节奏", "限额", "可靠性", "微信连接"};
        std::vector<std::string> order;
        for (const auto& g : primary_groups) order.push_back(g);
        for (const auto& item : sch) {
            std::string g = item.value("group", "");
            if (std::find(order.begin(), order.end(), g) == order.end()) order.push_back(g);
        }
        json groups = json::array();
        for (const auto& gname : order) {
            json items = json::array();
            for (auto item : sch) {
                if (item.value("group", "") == gname) {
                    std::string k = item.value("key", "");
                    item["value"] = cur.contains(k) ? cur[k] : defaults().value(k, json(nullptr));
                    items.push_back(item);
                }
            }
            bool is_primary = std::find(primary_groups.begin(), primary_groups.end(), gname) != primary_groups.end();
            groups.push_back({{"name", gname}, {"primary", is_primary}, {"items", items}});
        }
        return {{"groups", groups}, {"values", cur}};
    }

private:
    std::string data_dir_;
    mutable std::mutex mu_;
};

} // namespace wcs
