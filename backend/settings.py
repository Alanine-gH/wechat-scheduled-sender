# -*- coding: utf-8 -*-
"""统一配置中心：所有可调行为集中在这里，带默认值、范围校验与前端表单描述。

为什么单独做一层（而不是继续往 settings.json 里随手塞）：
配置一多就会失控 —— 有的键在 server.py 里读、有的在 scheduler.py 里读，
默认值分散、校验各写一遍、改了不知道影响谁。
这里把「有什么设置、默认多少、合法范围、界面上叫什么」全部声明在一处，
其余模块只按 key 取值。

分层：``DEFAULTS`` 给代码用（取值快），``SCHEMA`` 给界面用（渲染表单 + 校验）。
两者用同一份 key，测试里会校验它们不漂移。
"""
from __future__ import annotations

import json
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

SETTINGS_FILE = "settings.json"

INTERVAL_UNIT = "seconds"
INTERVAL_MIN_BOUND = 1
INTERVAL_MAX_BOUND = 36000
DEFAULT_INTERVAL_MIN = 180
DEFAULT_INTERVAL_MAX = 300

_INT_STR_RE = re.compile(r"^[+-]?\d+$")

WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# ---------------------------------------------------------------------------
# 默认值（代码取值用）
# ---------------------------------------------------------------------------
DEFAULTS: Dict[str, Any] = {
    # 内容
    "message_mode": "line",              # line | separator
    "use_campaign": False,

    # 调度
    "start_at": "20:00",
    "hook_delay_minutes": 30.0,
    "hook_days": ["tue", "thu", "sat"],
    "run_days": [],                      # 空 = 每天都允许

    # 发送时段：超出这个区间不发（半夜发消息最容易被投诉）
    "send_window_start": "08:00",
    "send_window_end": "22:00",
    "enforce_window": False,

    # 限额
    "weekly_cap": 0,                     # 每群每周上限，0=不限
    "daily_cap": 0,                      # 每群每日上限，0=不限
    "run_cap": 0,                        # 单次运行总条数上限，0=不限
    "max_fail_streak": 3,                # 连续失败 N 条即中止，0=不中止

    # 节奏
    "interval_unit": INTERVAL_UNIT,      # 间隔单位标记（固定 seconds，用于旧版分钟配置迁移）
    "interval_min": DEFAULT_INTERVAL_MIN,  # 相邻两条间隔下限（整数秒）
    "interval_max": DEFAULT_INTERVAL_MAX,  # 相邻两条间隔上限（整数秒）
    "cooldown_every": 0,                 # 每发 N 条强制休息一次，0=关
    "cooldown_seconds": 60,              # 休息时长（秒）

    # 可靠性
    "retry_times": 1,                    # 单条失败重试次数，0=不重试
    "retry_delay_seconds": 3,
    "verify_timeout": 8,                 # 回读校验最长等待（秒）
    "clear_input_before": True,          # 发送前清空输入框
    "shot_enabled": True,                # 发送后自动截图存档（可关，省磁盘/隐私）
    "silent_send": True,                 # 静默发送：发完自动把微信退回后台/原最小化或托盘状态，并切回原前台窗口
    "silent_hook": True,                 # 优先启用轻量 DWM 隐身 Hook（不可用时自动降级到透明沉底 / 快闪归位）

    # 自动运行
    "auto_enabled": False,               # 到点自动执行
    "auto_check_seconds": 60,            # 守护线程检查间隔
    # 宽限：程序在 20:00 之后才打开时，还允许补跑多久。
    # 不设宽限的话，晚上 23 点才打开程序会立刻发一轮 —— 那个时间点发消息
    # 比不发更糟。设为 0 表示「过了点就不补跑」。
    "auto_grace_minutes": 30,

    # 接收
    "inbox_auto_poll": False,            # 自动轮询私聊
    "inbox_poll_seconds": 300,
    "keywords_need": ["客户", "收购", "发票", "台账", "备案", "自产", "承包",
                      "合作社", "税负", "个体户", "一般纳税人", "反向开票",
                      "收储", "经纪人", "账务", "企业", "公司", "加工厂",
                      "贸易", "代账", "事务所", "分润", "合作"],
    "keywords_hook": ["资料", "清单", "模板", "表格", "pdf", "发我", "要一份",
                      "来一份", "怎么领", "领取"],
    # 收到「高意向」私聊时弹桌面通知（低意向不弹，否则会被关掉通知）
    "lead_notify": True,
    "lead_notify_seconds": 60,           # 检查新线索的间隔

    # 清理
    "log_keep_days": 30,
    "shot_keep_days": 30,

    # 关于 / 分发渠道
    # 用户在国内，GitHub 访问不稳定，所以另有百度网盘同步发布。
    # 放设置里而不是写死在代码里：换分享链接不用重新打包。
    "pan_url": "https://pan.baidu.com/s/1uX-YcOyonI7ALNkEY-WtnQ?pwd=c26c",
    "pan_code": "c26c",

    # 微信连接
    # 留空 = 自动查找。有些设备把微信文件改到了别的盘、或用绿色版，
    # 自动找不到时需要用户手动指一下（填到哪一级都行，程序会自己往上/往下对齐）。
    "wechat_db_dir": "",

    # 我的群消息（本人在群里发了什么）
    # 昵称全自动：从 chat_room.ext_buffer 按群解析本人群昵称，
    # 没设群昵称的群退回微信昵称。此项只是「识别不到时的兜底补充」。
    "my_nickname": "",
    "myhistory_pages": 3,                # 界面模式最多翻几屏
    "myhistory_names_extra": [],         # 追加 UIA 控件候选名（一行一个）
}

# ---------------------------------------------------------------------------
# 表单描述（界面渲染 + 校验用）
# 每项：key / 分组 / 标签 / 类型 / 最小 / 最大 / 说明
# ---------------------------------------------------------------------------
PRIMARY_GROUPS = ("节奏", "限额", "可靠性", "微信连接")

SCHEMA: List[Dict[str, Any]] = [
    # ── 节奏（主要） ──
    {"key": "interval_min", "group": "节奏", "label": "间隔下限（秒）", "type": "number",
     "min": INTERVAL_MIN_BOUND, "max": INTERVAL_MAX_BOUND, "step": 1, "integer": True,
     "help": "相邻两条之间随机等待的整数秒下限",
     "desc": "两条消息之间最少等待的整数秒数。正式批量发送建议设为 180~300 秒（3~5 分钟）以降低风控风险；小范围测试可设为 1~30 秒。"},
    {"key": "interval_max", "group": "节奏", "label": "间隔上限（秒）", "type": "number",
     "min": INTERVAL_MIN_BOUND, "max": INTERVAL_MAX_BOUND, "step": 1, "integer": True,
     "help": "相邻两条之间随机等待的整数秒上限",
     "desc": "两条消息之间最多等待的整数秒数；实际每次等待在 [下限, 上限] 之间随机取整数秒。"},
    {"key": "cooldown_every", "group": "节奏", "label": "每 N 条休息一次", "type": "number",
     "min": 0, "max": 999, "help": "一口气连发几十条最像机器人，0 = 关闭",
     "desc": "累计成功或尝试发送满指定条数后，强制进入一次较长时间的休息，再继续后续发送任务。\n"
             "设为 0 表示关闭分段休息；当单轮目标超过 20 个群时，建议设为 10~15 条休息一次以降低高频发送风险。"},
    {"key": "cooldown_seconds", "group": "节奏", "label": "休息时长（秒）", "type": "number",
     "min": 0, "max": 3600, "help": "触发「每 N 条休息一次」后的暂停秒数",
     "desc": "当达到「每 N 条休息一次」设定的条数阈值时，任务会暂停并等待这里指定的秒数。\n"
             "仅在「每 N 条休息一次」大于 0 时生效，建议设为 60~180 秒。"},

    # ── 限额（主要） ──
    {"key": "max_fail_streak", "group": "限额", "label": "连续失败即中止", "type": "number",
     "min": 0, "max": 99, "help": "连续失败达到该条数就停下来（0 = 不中止）",
     "desc": "保护机制：当连续出现指定条数的发送失败时，自动中止本轮任务，防止微信掉线或窗口异常时继续空跑报错。\n"
             "只要中间有任意一条发送成功，连续失败计数就会清零；设为 0 表示不自动中止。"},
    {"key": "daily_cap", "group": "限额", "label": "每群每日上限", "type": "number",
     "min": 0, "max": 999, "help": "0 = 不限；防手滑重复跑",
     "desc": "限制同一个群或好友在单个自然日内最多接收的消息条数（仅统计已成功发出的消息）。\n"
             "设为 0 表示不限制；开启后可有效防止一天内不小心多次点击开始造成重复打扰。"},
    {"key": "weekly_cap", "group": "限额", "label": "每群每周上限", "type": "number",
     "min": 0, "max": 999, "help": "0 = 不限；达到上限的群本轮自动跳过",
     "desc": "限制同一个群或好友在单个自然周内最多接收的消息条数，达到上限的目标会在生成计划或发送时自动跳过。\n"
             "设为 0 表示不限制；适合按周控制触达频次的运营场景。"},
    {"key": "run_cap", "group": "限额", "label": "单次运行上限（条）", "type": "number",
     "min": 0, "max": 9999, "help": "0 = 不限；一次最多发多少条",
     "desc": "限制单次点击「开始发送」后最多执行的总消息条数，达到条数后本轮任务自动结束。\n"
             "设为 0 表示不限制；适合临时只想发前几条试跑的场景。"},

    # ── 可靠性（主要） ──
    {"key": "retry_times", "group": "可靠性", "label": "单条重试次数", "type": "number",
     "min": 0, "max": 5, "help": "打开会话失败时重试几次，0 = 不重试",
     "desc": "当某条消息打开会话或触发发送失败时，自动重试的最大次数。\n"
             "设为 1~2 次可以自动兜底偶发的微信界面卡顿或失焦；设为 0 则失败后直接跳过并记入失败记录。"},
    {"key": "retry_delay_seconds", "group": "可靠性", "label": "重试间隔（秒）", "type": "number",
     "min": 1, "max": 60, "help": "单条失败后等待几秒再重试",
     "desc": "单条发送失败后，在发起下一次重试之前等待的秒数。\n"
             "给微信留出短暂的窗口恢复或控件重绘时间，一般保持默认 3 秒即可。"},
    {"key": "verify_timeout", "group": "可靠性", "label": "回读校验超时（秒）", "type": "number",
     "min": 1, "max": 60, "help": "发送后等数据库落库的最长时间",
     "desc": "触发微信发送后，程序会通过输入框清空状态和本地微信数据库回读来确认消息是否真正发出。此项设置等待数据库落库的最长秒数。\n"
             "硬盘较慢或消息较多时可适当调大到 10~15 秒，避免误判发送失败。"},
    {"key": "clear_input_before", "group": "可靠性", "label": "发送前清空输入框",
     "type": "bool", "help": "避免上一条的残留和这一条混在一起",
     "desc": "切入目标会话后、粘贴新内容前，先清空微信输入框里可能残留的草稿或上次未发完的文字。\n"
             "强烈建议保持开启；仅当你需要保留手工输入在草稿框的半截内容时才关闭。"},
    {"key": "shot_enabled", "group": "可靠性", "label": "发送后自动截图存档",
     "type": "bool", "help": "关闭后不再写 shots/ 目录，省磁盘也不留聊天画面",
     "desc": "每条消息发送完成后，自动截取微信窗口画面保存到本地 shots/<日期>/ 目录，方便事后核对发送结果。\n"
             "若电脑磁盘空间紧张或对聊天截图隐私有顾虑，可直接关闭。"},
    {"key": "silent_send", "group": "可靠性", "label": "静默发送（发送后自动恢复原窗口）",
     "type": "bool",
     "help": "发完一条后自动把微信退回后台/原最小化或托盘状态，并切回你正在操作的窗口",
     "desc": "开启后，即使发送前微信最小化在任务栏或系统托盘，程序也只会在实际按键发送的几秒内短暂唤醒微信，发完立即把微信退回后台/原状态并恢复你之前的窗口焦点。\n"
             "等待下一条的间隔期间不会把微信一直留在屏幕最前面挡住操作。"},
    {"key": "silent_hook", "group": "可靠性", "label": "优先使用轻量隐身 Hook（自动多级降级）",
     "type": "bool",
     "help": "发消息期间让微信在屏幕隐身不闪屏；被安全软件拦截时自动降级，不影响发送",
     "desc": "开启「静默发送」后，程序会按：进程内 DWM 隐身 Hook → 无 Hook 透明沉底 → 快闪自动归位 的顺序自动降级执行。\n"
             "该轻量 Hook 仅控制窗口隐身、不篡改微信发包协议；若遇到兼容问题可关闭此项，仅使用无 Hook 降级链。"},

    # ── 微信连接（主要） ──
    {"key": "wechat_db_dir", "group": "微信连接", "label": "微信文件目录",
     "type": "text",
     "help": "留空自动查找。找不到时填微信的存储目录（微信：设置→文件管理），填到哪一级都行",
     "desc": "指定本机微信本地数据的存储根目录，用于读取群聊/好友列表与发送结果回读校验。\n"
             "留空时程序会自动搜索常见路径；若你在微信里把文件存储位置改到了其他磁盘，把微信「设置 → 文件管理」显示的路径粘贴到这里即可。"},

    # ── 发送时段（次要） ──
    {"key": "enforce_window", "group": "发送时段", "label": "启用发送时段限制",
     "type": "bool", "help": "开启后只在下面的时间段内发送",
     "desc": "总开关：开启后，程序只会在「时段起」至「时段止」的时间范围内执行发送；超出时段会自动跳过或等待。\n"
             "适合搭配自动运行使用，避免深夜或凌晨误发消息打扰客户。"},
    {"key": "send_window_start", "group": "发送时段", "label": "时段起", "type": "time",
     "help": "允许发送的每日开始时间",
     "desc": "与「时段止」配合使用，定义每天允许发送的开始时刻（24 小时制，例如 08:00）。\n"
             "仅在「启用发送时段限制」勾选后生效。"},
    {"key": "send_window_end", "group": "发送时段", "label": "时段止", "type": "time",
     "help": "跨零点也支持（如 22:00 ~ 06:00）",
     "desc": "与「时段起」配合使用，定义每天允许发送的结束时刻（24 小时制，例如 22:00）。\n"
             "若结束时间早于开始时间（如 22:00 ~ 06:00），系统会自动按跨零点时段处理。"},

    # ── 自动运行（次要） ──
    {"key": "auto_enabled", "group": "自动运行", "label": "启用自动运行",
     "type": "bool", "help": "程序常驻时，到点自动按计划执行，不用每天手动点",
     "desc": "开启后，只要本软件处于打开状态（可最小化），后台守护线程就会每天在设定时间自动触发发送任务。\n"
             "需配合下方的「自动运行」面板保存目标，并建议勾选开机自启实现无人值守。"},
    {"key": "auto_check_seconds", "group": "自动运行", "label": "检查间隔（秒）",
     "type": "number", "min": 10, "max": 600, "help": "后台检查是否到达执行时间的频率",
     "desc": "自动运行守护线程每隔多少秒醒来检查一次当前时间与当日执行标记。\n"
             "默认 60 秒即可满足绝大多数场景，无需设得过小。"},
    {"key": "auto_grace_minutes", "group": "自动运行", "label": "错过补跑宽限（分钟）",
     "type": "number", "min": 0, "max": 720,
     "help": "程序晚开时，超过这个时间就不再补跑当天；0 = 过点就不补",
     "desc": "如果电脑或软件在「每天起始时间」之后才打开，且晚开时长不超过这里设定的宽限分钟数，会自动补跑当天任务；超过宽限则当天不再补发。\n"
             "设为 0 表示只要过了计划时间就不再补跑，防止半夜开机误发。"},

    # ── 调度（次要） ──
    {"key": "start_at", "group": "调度", "label": "每天起始时间", "type": "time",
     "help": "内容编排模式的第一个事件时间",
     "desc": "设置内容编排模式（campaign.txt）以及自动运行每日触发的基准开始时间。\n"
             "例如设为 20:00，则每天 20:00 后开始按计划发送。"},
    {"key": "hook_delay_minutes", "group": "调度", "label": "钩子延迟（分钟）",
     "type": "number", "min": 0, "max": 1440, "step": 5,
     "help": "主文案发出后多久补发资料钩子",
     "desc": "在内容编排模式下，主文案发出后等待多少分钟再向同一目标补发「资料钩子」消息。\n"
             "仅在使用内容编排模式时生效；普通手动群发不会触发此项。"},
    {"key": "hook_days", "group": "调度", "label": "钩子投放日", "type": "weekdays",
     "help": "只在选中的星期投钩子，其余日子只发主文案",
     "desc": "指定一周内哪些星期会在内容编排模式中附带发送资料钩子，未选中的星期仅发送主文案。\n"
             "仅在使用内容编排模式时生效。"},
    {"key": "run_days", "group": "调度", "label": "允许投放的星期", "type": "weekdays",
     "help": "留空表示每天都允许；选中后不在名单里的日子会跳过",
     "desc": "限制一周内允许执行自动任务/编排任务的星期。全部不勾选表示周一到周日每天都允许执行。\n"
             "若只希望工作日发送，可仅勾选周一至周五。"},

    # ── 接收（次要） ──
    {"key": "inbox_auto_poll", "group": "接收", "label": "自动轮询私聊",
     "type": "bool", "help": "定时读取数据库里新收到的私聊消息",
     "desc": "开启后，后台会定期扫描本机微信数据库中的新私聊消息，配合关键词识别潜在客户线索。\n"
             "完全在本地只读查询数据库，不会向任何外部服务器上传聊天记录。"},
    {"key": "inbox_poll_seconds", "group": "接收", "label": "轮询间隔（秒）",
     "type": "number", "min": 30, "max": 3600, "help": "自动轮询私聊消息的间隔秒数",
     "desc": "设置「自动轮询私聊」每次扫描数据库的时间间隔。\n"
             "默认 300 秒（5 分钟）对性能影响极小；仅在需要更快响应新私聊时适当调小。"},
    {"key": "keywords_need", "group": "接收", "label": "高意向关键词", "type": "list",
     "help": "命中即判为「有具体需求」，当天该转组长",
     "desc": "每行填写一个关键词。当私聊消息包含任意高意向关键词时，会在「线索与周报」中标记为高意向线索。\n"
             "可根据自身业务行业词汇自由增删，修改后保存即生效。"},
    {"key": "keywords_hook", "group": "接收", "label": "低意向关键词", "type": "list",
     "help": "命中即判为「仅领资料」",
     "desc": "每行填写一个关键词。当私聊消息仅命中此类词汇时，会归类为低意向/领资料咨询，便于与高意向客户区分跟进。\n"
             "支持按行编辑，留空则不单独归类。"},
    {"key": "lead_notify", "group": "接收", "label": "高意向线索弹桌面通知",
     "type": "bool", "help": "有人主动私聊且提到客户/业务时提醒你；仅领资料不弹",
     "desc": "开启后，一旦轮询捕获到命中「高意向关键词」的新私聊消息，软件会弹出桌面通知提醒你及时人工跟进。\n"
             "低意向消息不会弹窗，避免频繁打扰。"},
    {"key": "lead_notify_seconds", "group": "接收", "label": "通知检查间隔（秒）",
     "type": "number", "min": 15, "max": 3600, "help": "检查是否有新高意向线索需要弹窗的频率",
     "desc": "控制高意向线索桌面通知的检查间隔秒数。\n"
             "一般保持默认 60 秒即可。"},

    # ── 我的群消息（次要） ──
    {"key": "my_nickname", "group": "我的群消息", "label": "补充昵称（一般不用填）",
     "type": "text",
     "help": "昵称已按群自动识别；只有个别群匹配不到时才在这里补，多个用 | 分隔",
     "desc": "用于「我的群消息」功能识别你在群内的发言。程序默认会从数据库自动解析你在每个群的群昵称和微信昵称。\n"
             "只有极少数群聊无法自动识别时，才需要把你的群昵称填在这里（多个昵称用 | 分隔）。"},
    {"key": "myhistory_pages", "group": "我的群消息", "label": "界面截屏最多翻几屏",
     "type": "number", "min": 1, "max": 10, "help": "抓取群内历史消息时向上翻屏的次数上限",
     "desc": "使用「我的群消息」界面截屏模式时，程序会在群聊天窗口中向上翻页查找你的历史消息。此项控制最多向上翻几屏。\n"
             "翻屏越多耗时越长，一般保持默认 3 屏即可。"},
    {"key": "myhistory_names_extra", "group": "我的群消息", "label": "追加控件候选名",
     "type": "list",
     "help": "微信改版导致找不到按钮时，把「探测控件树」里的真实名字一行一个填这里",
     "desc": "高级兼容项：若微信更新后「我的群消息」找不到群成员或搜索按钮，可通过主界面的「探测控件树」导出真实控件名，一行一个填在这里做兜底匹配。\n"
             "正常情况下无需填写。"},

    # ── 清理（次要） ──
    {"key": "log_keep_days", "group": "清理", "label": "日志保留天数", "type": "number",
     "min": 1, "max": 3650, "help": "超过该天数的运行日志会被自动/手动清理",
     "desc": "控制 logs/ 目录中历史运行日志文件的保留天数。\n"
             "默认保留 30 天，点击「立即清理截图与日志」或定期维护时会自动删除过期旧日志。"},
    {"key": "shot_keep_days", "group": "清理", "label": "截图保留天数", "type": "number",
     "min": 1, "max": 3650, "help": "超过该天数的发送截图会被清理",
     "desc": "控制 shots/ 目录中发送留痕截图的保留天数。\n"
             "截图较多时建议设为 7~30 天，避免长期占用磁盘空间。"},

    # ── 关于（次要） ──
    {"key": "pan_url", "group": "关于", "label": "百度网盘分享链接", "type": "text",
     "help": "国内访问 GitHub 慢，新版同时同步到这里",
     "desc": "用于版本更新或分享给同事时展示备用百度网盘下载地址。\n"
             "若作者更换了网盘分享链接，可在此直接更新而无需重新安装软件。"},
    {"key": "pan_code", "group": "关于", "label": "百度网盘提取码", "type": "text",
     "help": "对应上方百度网盘链接的提取码",
     "desc": "与「百度网盘分享链接」配套使用的 4 位提取码。\n"
             "在主界面检查更新面板中会一并展示，方便直接复制。"},
]

SCHEMA_KEYS = {s["key"] for s in SCHEMA}


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------
def _path(data_dir: str) -> str:
    return os.path.join(data_dir, SETTINGS_FILE)


def parse_strict_int(
    raw: Any,
    label: str = "值",
    lo: Optional[int] = None,
    hi: Optional[int] = None,
) -> Tuple[bool, Optional[int], str]:
    """严格解析整数（拒绝 bool、NaN/Inf、小数、科学计数法及小数字符串如 '5.0'）。"""
    if raw is None or isinstance(raw, bool):
        return False, None, "%s 必须为整数" % label
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or raw != int(raw):
            return False, None, "%s 必须为整数" % label
        val = int(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not _INT_STR_RE.fullmatch(s):
            return False, None, "%s 必须为整数" % label
        val = int(s)
    else:
        return False, None, "%s 必须为整数" % label

    if lo is not None and val < lo:
        return False, None, "%s 不能小于 %s" % (label, lo)
    if hi is not None and val > hi:
        return False, None, "%s 不能大于 %s" % (label, hi)
    return True, val, ""


def validate_interval_bounds(
    raw_min: Any,
    raw_max: Any,
    *,
    lo: int = INTERVAL_MIN_BOUND,
    hi: int = INTERVAL_MAX_BOUND,
) -> Tuple[bool, Optional[int], Optional[int], str]:
    """严格校验消息间隔下限与上限（整数秒，且 min <= max）。"""
    ok1, v_min, err1 = parse_strict_int(raw_min, label="间隔下限（秒）", lo=lo, hi=hi)
    if not ok1:
        return False, None, None, err1
    ok2, v_max, err2 = parse_strict_int(raw_max, label="间隔上限（秒）", lo=lo, hi=hi)
    if not ok2:
        return False, None, None, err2
    assert v_min is not None and v_max is not None
    if v_min > v_max:
        return False, None, None, "间隔下限（秒）不能大于间隔上限（秒）"
    return True, v_min, v_max, ""


def load(data_dir: str) -> Dict[str, Any]:
    """读配置：以默认值为底，用文件里的值覆盖。

    若检测到旧版以分钟为单位的配置（缺少 ``interval_unit == "seconds"``），
    丢弃旧的分钟值 ``interval_min`` / ``interval_max`` 并重置为默认整数秒。
    """
    out = dict(DEFAULTS)
    try:
        with open(_path(data_dir), "r", encoding="utf-8") as f:
            loaded = json.load(f)
            saved = loaded if isinstance(loaded, dict) else {}
    except Exception:
        saved = {}
    for k, v in saved.items():
        if k in DEFAULTS and k not in ("interval_unit", "interval_min", "interval_max"):
            out[k] = v

    if saved.get("interval_unit") == INTERVAL_UNIT:
        ok_min, v_min, _ = coerce("interval_min", saved.get("interval_min"))
        ok_max, v_max, _ = coerce("interval_max", saved.get("interval_max"))
        i_min = v_min if ok_min else DEFAULTS["interval_min"]
        i_max = v_max if ok_max else DEFAULTS["interval_max"]
        if i_min > i_max:
            i_max = max(i_min, i_max)
        out["interval_min"] = i_min
        out["interval_max"] = i_max
    else:
        out["interval_min"] = DEFAULTS["interval_min"]
        out["interval_max"] = DEFAULTS["interval_max"]
    out["interval_unit"] = INTERVAL_UNIT
    return out


def get(data_dir: str, key: str, default: Any = None) -> Any:
    return load(data_dir).get(key, DEFAULTS.get(key, default))


def coerce(key: str, raw: Any) -> Tuple[bool, Any, str]:
    """把一个原始输入转成合法值。返回 (是否合法, 值, 原因)。"""
    spec = next((s for s in SCHEMA if s["key"] == key), None)
    if spec is None:
        return False, None, "未知设置项 %s" % key
    t = spec.get("type")
    if t == "bool":
        if isinstance(raw, bool):
            return True, raw, ""
        return True, str(raw).lower() in ("1", "true", "yes", "on"), ""
    if t == "number":
        if spec.get("integer"):
            return parse_strict_int(
                raw,
                label=spec.get("label", key),
                lo=spec.get("min"),
                hi=spec.get("max"),
            )
        if isinstance(raw, bool):
            return False, None, "%s 需要是数字" % spec.get("label", key)
        try:
            v = float(raw)
        except Exception:
            return False, None, "%s 需要是数字" % spec.get("label", key)
        if not math.isfinite(v):
            return False, None, "%s 需要是数字" % spec.get("label", key)
        lo, hi = spec.get("min"), spec.get("max")
        if lo is not None and v < lo:
            return False, None, "%s 不能小于 %s" % (spec.get("label", key), lo)
        if hi is not None and v > hi:
            return False, None, "%s 不能大于 %s" % (spec.get("label", key), hi)
        # 整数字段存整数，别把 30 存成 30.0
        if spec.get("step") is None and v == int(v):
            return True, int(v), ""
        return True, v, ""
    if t == "weekdays":
        vals = raw if isinstance(raw, (list, tuple)) else [raw]
        days = [str(x).lower() for x in vals if str(x).lower() in WEEKDAY_KEYS]
        return True, days, ""
    if t == "list":
        if isinstance(raw, (list, tuple)):
            vals = [str(x).strip() for x in raw]
        else:
            vals = [x.strip() for x in str(raw or "").split("\n")]
        return True, [x for x in vals if x], ""
    # time 与其它字符串型
    s = str(raw or "").strip()
    if t == "time":
        parts = s.split(":")
        try:
            h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        except Exception:
            return False, None, "%s 需要是 HH:MM 格式" % spec.get("label", key)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return False, None, "%s 不是合法时间" % spec.get("label", key)
        return True, "%02d:%02d" % (h, m), ""
    return True, s, ""


def save(data_dir: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    """合并保存，逐项校验。返回 ``{ok, saved, errors, settings}``。

    只接受 SCHEMA 里声明过的键 —— 防止拼错的键悄悄写进配置文件
    （写进去不会报错，但永远不生效，最难查）。
    任意一项校验失败（或区间下限大于上限）时不写盘。
    """
    cur = load(data_dir)
    saved: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for k, v in (patch or {}).items():
        if k == "interval_unit":
            if v != INTERVAL_UNIT:
                errors[k] = "interval_unit 固定为 %s，不允许修改" % INTERVAL_UNIT
            else:
                cur[k] = INTERVAL_UNIT
                saved[k] = INTERVAL_UNIT
            continue
        if k not in DEFAULTS:
            errors[k] = "未知设置项"
            continue
        if k not in SCHEMA_KEYS:
            # 有默认值但没进表单的（如 message_mode），直接原样接受
            cur[k] = v
            saved[k] = v
            continue
        ok, val, why = coerce(k, v)
        if not ok:
            errors[k] = why
            continue
        cur[k] = val
        saved[k] = val

    cur["interval_unit"] = INTERVAL_UNIT
    if cur["interval_min"] > cur["interval_max"]:
        errors.setdefault("interval_max", "间隔上限（秒）不能小于间隔下限（秒）")

    if errors:
        return {"ok": False, "saved": {}, "errors": errors, "settings": cur}

    os.makedirs(data_dir, exist_ok=True)
    try:
        with open(_path(data_dir), "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        return {"ok": False, "saved": {}, "errors": {"_io": str(exc)}, "settings": cur}
    return {"ok": True, "saved": saved, "errors": {}, "settings": cur}


def reset(data_dir: str, keys: Optional[List[str]] = None) -> Dict[str, Any]:
    """恢复默认值；``keys`` 为空则全部恢复。"""
    cur = load(data_dir)
    if not keys:
        cur = dict(DEFAULTS)
    else:
        for k in keys:
            if k in DEFAULTS:
                cur[k] = DEFAULTS[k]
    cur["interval_unit"] = INTERVAL_UNIT
    if cur["interval_min"] > cur["interval_max"]:
        cur["interval_max"] = cur["interval_min"]
    os.makedirs(data_dir, exist_ok=True)
    with open(_path(data_dir), "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    return cur


def describe(data_dir: str) -> Dict[str, Any]:
    """给前端：当前值 + 表单描述（按组分好）。"""
    cur = load(data_dir)
    groups: List[Dict[str, Any]] = []
    for s in SCHEMA:
        g = s.get("group") or "其它"
        bucket = next((x for x in groups if x["name"] == g), None)
        if bucket is None:
            bucket = {"name": g, "primary": g in PRIMARY_GROUPS, "items": []}
            groups.append(bucket)
        item = dict(s)
        item["value"] = cur.get(s["key"], DEFAULTS.get(s["key"]))
        bucket["items"].append(item)
    return {"settings": cur, "groups": groups, "defaults": dict(DEFAULTS)}