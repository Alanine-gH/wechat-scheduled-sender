<div align="center">

<!-- 可选：将自定义图标放到 docs/logo.png 后，把下方 img src 改为 docs/logo.png -->
<img src="https://avatars.githubusercontent.com/u/203503002?v=4" width="120" alt="微信定时群发控制台 · wechat-scheduled-sender" />

# 微信定时群发控制台 · wechat-scheduled-sender

**超低内存、极速启动 —— 基于 C++20 原生引擎与 WebView2 的微信 3.x/4.x 定时群发助手**

移除 Electron 与 Python 运行时，安装包约 3.3 MB、常驻内存低至 11 ~ 15 MB。
结合 Windows CNG 硬件加速解密只读数据库直读、COM UIAutomation 静默发送与后台定时调度，支持白屏自愈与合规风控守卫。

[![Release](https://img.shields.io/github/v/release/Alanine-gH/wechat-scheduled-sender?style=flat-square&label=release&color=4C8BF5)](https://github.com/Alanine-gH/wechat-scheduled-sender/releases/latest) [![Stars](https://img.shields.io/github/stars/Alanine-gH/wechat-scheduled-sender?style=flat-square&logo=github&color=4C8BF5)](https://github.com/Alanine-gH/wechat-scheduled-sender/stargazers) [![License](https://img.shields.io/badge/license-未声明-lightgrey?style=flat-square)](#许可证) ![platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows&logoColor=white) ![C++](https://img.shields.io/badge/C%2B%2B-C%2B%2B20-00599C?style=flat-square&logo=cplusplus&logoColor=white) ![UI](https://img.shields.io/badge/UI-WebView2%20%2B%20UIAutomation-512BD4?style=flat-square)

[简介](#简介) · [功能](#核心功能) · [使用](#快速开始) · [分支说明](#分支与目录) · [许可](#许可证)

</div>

---

> **安全与合规提示**：本工具仅用于合法合规的日常办公与社群通知场景，请严格遵守微信软件许可与服务协议；内置合规词三级拦截、发送限额与冷却熔断机制。

> 当前仓库尚未包含开源 `LICENSE` 文件，如需对外开源或二次分发，请先补充协议声明。

## 简介

`wechat-scheduled-sender` 是面向 Windows 桌面端微信 **3.x / 4.x** 的轻量级定时群发控制台。`v3.0.0+` 采用 **C++20 原生引擎 + Windows Edge WebView2 + COM UIAutomation** 架构，安装包缩减至约 **3.3 MB**，运行时常驻内存低至 **11 ~ 15 MB**，零外部运行环境依赖。

## 核心功能

- **原生轻量架构（v3.0.0+）**：彻底移除 Electron 与 Python 运行时，秒级启动；支持启动时 WebView2 预检与 8 秒无心跳自动切换兼容模式（白屏自愈）。
- **微信数据库内存直读**：通过 Windows CNG 硬件加速解密 `contact.db` / `session.db`，支持微信 `4.2.x` `com.Tencent.WCDB.Config.Cipher` 密钥自动提取与 `sqlite3_deserialize` 纯内存只读加载，零明文临时文件落盘。
- **静默发送与稳定性修复**：`WS_EX_LAYERED alpha=1` 隐身发送 + `ValuePattern` 校验与 `send_btn` 兜底；`v3.0.0.002` 增加发送线程顶层异常兜底，`v3.0.0.003` 修复失败补发面板并细分读库错误提示。
- **风控守卫与定时调度**：内置后台 `AutoRun` 定时调度、合规词三级拦截、日/周/单次限额、时段窗口、冷却熔断与失败一键补发。

## 快速开始

### 普通用户

1. 前往 [Releases 最新版](https://github.com/Alanine-gH/wechat-scheduled-sender/releases/latest) 下载 `WeChatSender-Setup-3.0.0.003-x64.exe`（仅依赖 Windows 10/11 自带 Edge WebView2 Runtime）。
2. 建议安装到可写目录（如 `%LOCALAPPDATA%\Programs\WeChatSender` 或 `D:\WeChatSender`），便于备份与免提权升级。
3. 详细操作教程见 [docs/使用说明-给使用者.md](docs/使用说明-给使用者.md)。

### 开发者编译

环境要求：**MSVC 2022 x64**、Windows 10/11 SDK、NSIS 3.x（打包用）。

```powershell
# 双击启动.bat，或执行命令行编译
powershell -ExecutionPolicy Bypass -File cpp\build.ps1
```

打包安装包请双击 **`打包.bat`**，产物输出至 `dist\`。

## 分支与目录

- `main` 分支：C++20 + WebView2 现行维护主线（详见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)）。
- `python-legacy` 分支：历史 Python + Electron 版本（v2.3.0，已冻结停止维护）。

核心目录：`cpp/`（C++20 引擎与构建脚本）、`frontend/`（WebView2 控制台界面）、`native/`（原生辅助组件）、`docs/`（使用与开发文档）、`tests/`（测试脚本）。

## 许可证

本仓库目前未添加 `LICENSE` 文件（默认保留所有权利）。建议作者后续补充 MIT 或 GPL 等开源协议文件。
