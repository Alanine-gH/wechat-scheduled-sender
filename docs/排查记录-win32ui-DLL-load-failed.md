# 排查记录 —— 目标机报「DLL load failed while importing win32ui」（v2.0.5）

> 日期：2026-12-06 ｜ 现象来源：用户在另一台机器安装 v2.0.5 后，账号下拉「读取失败」，
> toast：「缺少依赖 wechatauto-replica，请先运行 install.bat 安装。原始错误: DLL load
> failed while importing win32ui: 找不到指定的模块。」；同时实例面板显示
> 「1 个 · 已绑定 0 个 / 未识别账号」。

## 结论（先说根因）

**不是 wechatauto-replica 没装，而是目标机器缺少 VC++ 2015-2022 运行库里的
`mfc140u.dll`。** 我们的安装包从来没带这个 DLL。

依赖链（证据齐全）：

```
/api/accounts → contacts._import_wechatauto()
  → from wechatauto import WeChatDB, list_accounts
    → （链上某个第三方包）import win32ui
      → win32ui.pyd 的 PE 导入表含 mfc140u.dll / pywintypes314.dll / VCRUNTIME140.dll
        ├─ pywintypes314.dll ✔ 包内 pywin32_system32 有，pywin32.pth 的
        │   pywin32_bootstrap 会把该目录 add_dll_directory
        ├─ VCRUNTIME140.dll ✔ python embeddable 自带（vendor\python 根目录）
        └─ mfc140u.dll ✘ 包内没有任何副本（pywin32-312 的 RECORD 只带
            pythoncom314.dll + pywintypes314.dll，不随 MFC）
            → 只能靠系统里的 VC++ 2015-2022 x64 运行库
```

- 开发机装过 VC++ 运行库（`C:\Windows\System32\mfc140u.dll` 存在）→ 一切正常，
  本地自测/E2E 全绿 —— 因此仓库里从未暴露。
- 目标机没装 → mfc140u.dll 找不到 → 「找不到指定的模块」**指依赖 DLL 缺失**
  （win32ui.pyd 本体是找到了的，否则报 ModuleNotFoundError）。
- v2.0.3 起的安装包都一样有这个隐患（打包管线未变），不是 v2.0.5 代码回归；
  只是在这台机器上首次触发。
- toast 里「请先运行 install.bat 安装」是误导：仓库与 git 历史里**不存在**
  install.bat，真正缺的是系统运行库。

为什么「在线微信实例」还能找到窗口：枚举窗口走 win32gui（ctypes 级，不依赖
MFC）；密码学绑定要 `wechatauto.db` → 在 import 阶段就失败 → 被
`bind_wechat_instances` 的 try/except 降级成「未绑定」。所以两个现象同根。

## 处置

### 目标机立即解锁（不需要重装应用）

下载安装 VC++ 2015-2022 x64 运行库后重启程序即可：

```
https://aka.ms/vs/17/release/vc_redist.x64.exe
```

验证：账号下拉能读出账号、实例面板的「未识别账号」变成昵称 + 已绑定。

### 打包根治（✅ 已随 v2.2.6 构建生效，2026-12-06 发布）

把 `mfc140u.dll`（5.6 MB，来自开发机 System32；VC++ 运行库文件本身可再分发）
放进 `vendor\python\Lib\site-packages\pywin32_system32\` —— 这是 pywin32 wheel
布局的正当位置，`pywin32_bootstrap` 已把它加入 DLL 搜索目录，无需改任何代码。
打包按目录整拷贝，自动随包。v2.2.6 安装包已验证：dist 包内 `win32ui` 导入通过、
r3 核验通过。重打包后在没有 VC++ 运行库的干净机器上也能直接跑。

**注意**：`vendor\` 不进 git（被 .gitignore 排除），这份 DLL 只存在于构建机本地；
换机器重新搭建构建环境时要按本节重做一次拷贝。`contacts.py` 的导入失败文案已
同步改为区分「DLL 加载失败 → 装 vc_redist」与「包缺失 → 装 wechatauto-replica」，
不再指向不存在的 install.bat。

## 遗留

- ~~`contacts.py` 的友好提示文案里的「install.bat」指向不存在的脚本~~ 已改：现在
  区分「DLL 加载失败 → 装 vc_redist」与「wechatauto-replica 缺失 → 装包」两种情况。
- 若目标机装完运行库后仍报其它 DLL 错误（如 winsdk/numpy 链），vc_redist 一并
  覆盖 vcruntime140/msvcp140，理论上不会出现；出现再看。
