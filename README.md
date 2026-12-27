# 微信定时群发控制台（C++20 原生引擎 + WebView2 · v3.0.0.003）

基于 **C++20 原生引擎 + Windows WebView2 + COM UIAutomation** 驱动 **Windows 微信 3.x / 4.x** 桌面客户端的定时群发工具。

- **全新 C++20 + WebView2 架构（v3.0.0+）**：彻底移除 Electron 与 Python 运行时，安装包体积缩减至约 **3.3 MB**，运行时常驻内存低至 **11 ~ 15 MB**，秒级启动、零外部运行环境依赖。
- **白屏自愈与兼容模式（v3.0.0.001）**：启动时预检 WebView2 运行时；页面加载后 8 秒收不到前端心跳即判定白屏，自动切「兼容模式」（朴素样式 + 软件渲染）并重载；托盘新增「生成排查日志包」「打开日志目录」。
- **发送闪退修复（v3.0.0.002）**：发送线程入口与 `send_one` 边界增加顶层异常兜底，COM/UIA 链路异常不再导致整个进程退出，按失败重试路径处理。
- **失败补发面板修复（v3.0.0.003）**：修复「读取失败记录」面板报错打不开（前端按旧后端结构读取字段）；读库失败提示按「文件读不到 / 密钥不匹配 / 库结构变化」分类给出可操作办法。
- **双分支隔离**：
  - `main` 分支：C++20 + WebView2 现行维护主线（v3.0.0.003+，详见 [DEVELOPMENT.md](docs/DEVELOPMENT.md)）。
  - `python-legacy` 分支：历史 Python + Electron 版本（v2.3.0，已冻结停止维护）。
- **微信原生搜索与数据库直读**：Windows CNG 硬件加速解密 `contact.db` / `session.db`，支持微信 `4.2.x` `com.Tencent.WCDB.Config.Cipher` 密钥自动提取与 `sqlite3_deserialize` 纯内存只读加载（180+ 群聊与好友百毫秒内读取，零明文临时文件落盘）；支持 `%APPDATA%\Tencent\xwechat\config\*.ini`、注册表及全盘扫描定位微信数据目录。
- **多级静默发送与风控守卫**：`WS_EX_LAYERED alpha=1` 防穿透隐身发送 + `SetFocus()` + `ValuePattern` 粘贴校验与 `send_btn` 兜底；内置后台定时 `AutoRun` 调度、合规词三级拦截、日/周/单次限额、时段窗口、冷却熔断与失败一键补发。

---

## 一、快速开始

### 下载安装包（普通用户看这里）

| 渠道 | 地址 |
|---|---|
| GitHub Releases（推荐） | https://github.com/Alanine-gH/wechat-scheduled-sender/releases/latest |
| **百度网盘**（国内备用） | `https://pan.baidu.com/s/1uX-YcOyonI7ALNkEY-WtnQ?pwd=c26c`　提取码 **c26c** |

- 安装包文件名：`WeChatSender-Setup-3.0.0.003-x64.exe`（仅依赖 Windows 10/11 系统自带 Edge WebView2 Runtime）。
- 未做代码签名，双击时 Windows 提示「未知发布者」请选择「仍要运行」。
- **建议安装到可写目录**（如 `%LOCALAPPDATA%\Programs\WeChatSender` 或 `D:\WeChatSender`），不建议装在 `Program Files` 下（虽已兼容自动回退用户数据至 `%LOCALAPPDATA%\WeChatSender-Data`，但可写目录更便于备份迁移且升级无需提权）。
- 详细使用教程见 [使用说明-给使用者.md](docs/使用说明-给使用者.md)。

### 源码运行与编译（开发者）

1. 环境要求：**MSVC 2022 x64**（Visual Studio 2022）、Windows 10/11 SDK、NSIS 3.x（打包用）。
2. 双击 **`启动.bat`**（自动检查并在需要时编译 `cpp\build\WeChatSender.exe` 后启动），或命令行编译：
   ```powershell
   powershell -ExecutionPolicy Bypass -File cpp\build.ps1
   ```
3. 打包 Windows 安装包：双击 **`打包.bat`**，产物输出至 `dist\WeChatSender-Setup-3.0.0.003-x64.exe`。

---

## 二、目录结构

```
wechat-scheduled-sender/
├─ 启动.bat                        编译并启动 C++20 桌面版
├─ 打包.bat                        编译并打包 NSIS x64 安装包
├─ cpp/
│   ├─ app.ico / app.rc            多分辨率应用图标与 Win32 资源
│   ├─ build.ps1                   MSVC 2022 x64 编译脚本
│   ├─ installer.nsi               NSIS 安装包脚本（支持旧版 InstallDir 继承）
│   ├─ bin/wcs_cloak_x64.dll       进程内窗口隐身 Hook DLL
│   └─ src/                        C++20 核心源码（CNG 解密、UIA、HTTP、WebView2）
├─ frontend/                       深/浅色液态玻璃前端页面（index / settings / help）
├─ docs/                           使用说明（Markdown/PDF）与开发规范 DEVELOPMENT.md
├─ data/                           示例模板（messages.example.txt / campaign.example.txt）
└─ tests/test_r1_ui.mjs            前端回归测试套件
```

---

## 三、数据目录与升级机制

- 程序优先在可执行文件同级目录读写 `data/`、`logs/`、`shots/`、`webview2_cache/`；若安装目录只读（如 `Program Files`），自动回退到 `%LOCALAPPDATA%\WeChatSender-Data\`。
- 数据库密钥缓存（`keys.json`）使用 Windows **DPAPI**（`CryptProtectData`）按当前系统用户加密落盘，解密后的 SQLite 数据库仅在内存中只读挂载，绝不落地明文库文件。
- 升级覆盖安装时，NSIS 安装包会自动读取 `HKCU\Software\WeChatSender\InstallDir` 及 v2.x 卸载注册表，默认继承原有安装目录；用户配置、消息池、失败记录与截图均保留在数据目录不受影响。

---

## 四、主要功能一览

1. **多账号与群友检索**：自动识别本机所有微信账号目录及当前在线账号，支持多选框选、搜索过滤与无效目标预检拦截。
2. **消息池与编排**：支持「每行一条」与「`---` 分隔多行消息」模式、图片/文件素材轮换、日期确定性随机计划预览与整数秒级间隔（`1 ~ 36000` 秒）。
3. **静默发送与风控保护**：支持 `WS_EX_LAYERED alpha=1` 隐身发送（自动还原微信及原前台窗口）、合规词三级检测、时段窗口、日/周/单次上限、冷却休眠与连续失败熔断。
4. **高级设置与自检**：独立原生 WebView2 设置页与使用手册页、开机自启（注册表）、备份导出/恢复、过期截图/日志自动清理、一键下载 PKZIP 排查日志包（`/api/logs/download`）以及 GitHub Releases 检查与一键下载更新。
