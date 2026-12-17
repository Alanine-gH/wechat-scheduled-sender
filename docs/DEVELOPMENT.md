# WeChatSender C++20 + WebView2 开发规范与架构文档

## 1. 仓库与分支隔离规范（强制）

本仓库严格执行 **Python 历史版** 与 **C++20 现行版** 物理隔离，禁止跨分支混入对方语言源码：

| 分支 | 定位 | 允许包含的源码 | 禁止出现的内容 |
|---|---|---|---|
| `python-legacy` | 历史 Python + Electron 版本（v2.3.0，已停止维护） | `backend/`、`electron/`、`launch.js`、`build.js`、`package.json`、`frontend/`、`docs/` | **禁止出现 `cpp/` 目录及任何 `.cpp/.hpp/.rc/.nsi` 文件** |
| `main`（C++ 维护主线） | C++20 原生引擎 + Windows WebView2（v3.0.0+ 持续维护） | `cpp/`、`frontend/`、`docs/`、`tests/test_r1_ui.mjs` | **禁止出现 `backend/`、`electron/`、`.py` 脚本或 `package.json`**（`wcs_cloak_x64.dll` 置于 `cpp/bin/`） |

> 若需维护历史版本，请先 `git checkout python-legacy`；日常开发默认在 `main` 进行。

---

## 2. 技术栈与目录结构

- **编译器**：MSVC 2022 x64（`/std:c++20 /EHsc /O2 /MT /utf-8`）
- **桌面宿主**：Windows 原生 Win32 窗口 + Edge WebView2 (`WebView2LoaderStatic.lib`) + DWM 深色/Mica 特效 + 系统托盘 (`Shell_NotifyIconW`)
- **HTTP 服务**：Winsock2 多线程 HTTP/1.1 本地服务（仅绑定 `127.0.0.1:<port>`，全部 `/api/*` 校验随机 `X-Token`）
- **加密与数据库**：Windows CNG (`bcrypt.dll`) 实现 PBKDF2-HMAC-SHA512 (256,000) / AES-256-CBC / HMAC-SHA512 + SQLite3 (`sqlite3_deserialize` 纯内存加载，零明文落盘)
- **自动化引擎**：原生 COM `IUIAutomation` + `Weixin.dll` `qt.accessibility.core` gate 热激活 + `wcs_cloak_x64.dll` 多级隐身降级

```
cpp/
├── app.ico                  # 多分辨率应用图标
├── app.rc                   # Win32 资源脚本
├── build.ps1                # MSVC 2022 编译脚本
├── installer.nsi            # NSIS x64 安装包脚本（含 InstallDirRegKey 升级继承）
├── bin/
│   └── wcs_cloak_x64.dll    # 进程内 DWMWA_CLOAK 隐身 Hook DLL
├── src/
│   ├── common.hpp           # UTF-8/UTF-16、路径回退、DPAPI、原子写入
│   ├── settings.hpp         # 设置 schema、分组与区间校验
│   ├── wx_crypto_db.hpp     # 微信目录探测、WCDB Config.Cipher 密钥提取、SQLCipher4 解密
│   ├── planner.hpp          # 消息池解析、日期确定性随机计划、失败去重队列
│   ├── silent_hook.hpp      # Tier1a~Tier4 多级降级静默窗口控制器
│   ├── wx_uia_sender.hpp    # Gate 热激活、IUIAutomation 原生搜索与发送、GDI+ 截图
│   ├── guard_scheduler.hpp  # 合规词拦截、频控/窗口/熔断、自动清理
│   ├── crm_campaign.hpp     # 内容编排、线索管理、PKZIP 打包
│   ├── updater.hpp          # WinHTTP GitHub Releases 检查与下载
│   ├── http_server.hpp      # 业务引擎、AutoRun 定时线程、HTTP 路由
│   └── webview_main.cpp     # Win32 宿主、WebView2 异步桥接、托盘菜单
└── third_party/             # json.hpp / sqlite3 / webview2 SDK
```

---

## 3. 编译与验证步骤

1. **编译原生程序**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File cpp\build.ps1
   ```
   产出：`cpp\build\WeChatSender.exe`（约 2.1 MB）。

2. **无头接口与实机联调测试**：
   ```powershell
   cpp\build\WeChatSender.exe --headless-server --port 18776 --token testtoken123
   ```
   验证 `/api/app`、`/api/accounts`、`/api/contacts`、`/api/settings`、`/api/wxdir`、`/api/logs/zip`。

3. **前端 UI 回归测试**：
   ```powershell
   node tests/test_r1_ui.mjs
   ```

4. **打包 Windows 安装包（需用户确认发布时执行）**：
   ```powershell
   makensis.exe /INPUTCHARSET UTF8 /V2 cpp\installer.nsi
   ```

---

## 4. 代码与接口开发约束

1. **跨进程安全**：读取微信内存（`ReadProcessMemory`）或修改无障碍 gate 字节（`WriteProcessMemory`）必须做指针边界校验与回读确认，禁止向未知地址盲写。
2. **零明文落盘**：解密后的 SQLite 数据库必须通过 `sqlite3_deserialize` 在内存中只读挂载；密钥缓存必须经过 Windows DPAPI（`CryptProtectData`）加密存储。
3. **只读目录兼容**：禁止硬编码写入安装目录；`resolve_data_root()` 检测到安装目录不可写（如 `Program Files`）时必须自动回退到 `%LOCALAPPDATA%\WeChatSender-Data`。
4. **前端深浅色一致性**：所有新增 UI 组件必须使用 `frontend/common.css` 变量（`--glass`、`--glass-line`、`--ink`、`--ink2`），禁止写死 `#fff` / `#000`。
5. **前后端接口契约**：`/api/settings` 的 `groups` 必须为数组；`/api/app` 必须透出 `data_root`；`/api/accounts` 与 `/api/contacts` 必须透出 `current_account`。
