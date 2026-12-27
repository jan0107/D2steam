# D2steam

一个面向《命运2》(Destiny 2) Steam 用户的无状态、自愈式覆盖层屏蔽启动器，用于缓解 Steam 覆盖层渲染器注入导致的帧率下降与卡顿。

> **致谢 / 原作者**：本项目基于 **[d2checkpoint-com/D2SteamFix](https://github.com/d2checkpoint-com/D2SteamFix)** 的原创技术路径重写而来，**原作者是 `d2checkpoint-com`**。D2steam 沿用了「阻断 `GameOverlayRenderer*.dll` 注入」这一核心思路，并在其基础上改为无状态（不依赖备份文件）、失败即中止（fail-closed）、崩溃自愈、进程树追踪等实现。原版仓库的技术路径架构图见下方。

![D2SteamFix architecture diagram](docs/d2steamfix-architecture.png)

*上图为原作者 `d2checkpoint-com/D2SteamFix` 的架构 / 技术路径图（来源：[GitDiagram](https://gitdiagram.com/d2checkpoint-com/d2steamfix)），用于说明本项目所继承的技术路径。版权归原作者所有。*

---

## 为什么需要它

Steam 的「针对此游戏关闭叠加界面」对《命运2》**不能**阻止 `GameOverlayRenderer64.dll` / `GameOverlayRenderer.dll` 注入游戏进程——该 DLL 同时承载 Steamworks 等组件，仍会被加载并拖累帧率。真正有效的方式是让该 DLL 无法以执行权限打开，从而阻断注入第一步。D2steam（及原版 D2SteamFix）采用的就是这一路径。

## 工作原理

1. **精确 ACL 拒绝执行**：给当前用户添加针对两个 `GameOverlayRenderer*.dll` 的 `DENY EXECUTE` ACE，仅阻止执行/加载，不删除、不修改 Steam 任何文件。
2. **无状态 & 幂等**：不保存备份文件。「还原」= 精确删除自己添加的那条 DENY ACE（按 ACE 类型/标志/掩码/SID 匹配，而非文件哈希），因此 Steam 更新替换 DLL 也不会导致恢复失配。每次启动先清理残留保护，再重新加保护，意外中断/断电/强杀都能在下次启动自愈。
3. **失败即中止 (fail-closed)**：若保护无法施加（UAC 被拒、安全软件拦截、目录 ACL 锁定、DLL 缺失），**不会**带着未屏蔽的覆盖层进游戏，而是中止启动并弹窗给出精确 Win32 错误诊断与「重试（自修复）/ 取消」按钮。
4. **内核级生命周期**：用 Job Object + IOCP 追踪整个进程树；启动器退出后给残留子进程一个宽限期，超时则 `TerminateJobObject` 强制清理；并设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，本进程意外死亡时由系统回收整个游戏树。
5. **按需提权**：主程序以普通权限运行（保证 Steam 与游戏不以管理员身份启动），仅 ACL 变更通过 `ShellExecuteEx("runas")` 拉起同 exe 的提权子进程完成。
6. **中文/英文自动兜底**：检测系统 UI 语言与中文字体，中文环境显示中文，无中文字库的英文 Windows 自动切换英文，避免乱码方块。

## 下载

成品可执行文件请在 **[Releases](https://github.com/jan0107/D2steam/releases/latest)** 页面下载最新版的 `D2steam.exe`（本仓库不直接存放编译产物，只保留源码）。也可按下方说明自行从源码构建。

## 使用方法

1. 从 [Releases](https://github.com/jan0107/D2steam/releases/latest) 下载 `D2steam.exe`，放到《命运2》安装目录（与 `destiny2launcher.exe` 同目录）。
2. Steam → 库 → 右键《命运2》→ 属性 → 通用 → **启动选项**，填入：

```text
"<命运2安装目录>\D2steam.exe" %command%
```

例如：

```text
"D:\Game\SteamLibrary\steamapps\common\Destiny 2\D2steam.exe" %command%
```

3. 正常从 Steam 启动游戏即可。启动与退出时会短暂居中显示一个进度窗口，成功后自动关闭；若启动或权限还原失败，窗口会驻留并恢复关闭按钮以便排错。

## 从源码构建

需要 Windows + Python 3.13 + PyInstaller：

```bash
python -m PyInstaller --noconfirm --clean spec/D2steam.spec
```

产物在 `dist/D2steam.exe`。可用 `D2steam.exe --selftest` 运行内置自检（ACL 加删/幂等/精确还原 + Job Object 进程树等待 + 目标发现）。

## 许可证

**PolyForm Noncommercial License 1.0.0** —— 详见 [LICENSE](LICENSE)。

允许个人非商业使用、学习、修改与免费分享源码；**禁止出售本软件、禁止任何商业使用或借其牟利**，且不得转授权。这是一个非商业许可证（非 OSI 开源许可证）。

本项目不含 Valve / Steam 的任何专有文件，仅修改本机 DLL 的 ACL；`D2steam` 与原作者 `d2checkpoint-com/D2SteamFix` 均非 Valve 官方工具。

## 免责声明

本软件按「现状」提供，不提供任何担保。它通过修改系统 ACL 生效，请自行评估风险并仅从可信来源获取可执行文件。对因使用本软件产生的任何问题，作者不承担法律责任。

---

## English summary

D2steam is a stateless, self-healing Steam overlay blocker for Destiny 2, based on the original technique of **[d2checkpoint-com/D2SteamFix](https://github.com/d2checkpoint-com/D2SteamFix)** (original author credited above). It applies an exact `DENY EXECUTE` ACE for the current user on `GameOverlayRenderer*.dll` to prevent overlay injection without deleting any Steam files, self-heals on every launch, aborts with precise diagnostics on failure (fail-closed), and tracks the whole process tree with a Job Object.

Licensed under **PolyForm Noncommercial License 1.0.0** — free for personal/noncommercial use, **no resale or commercial use**. See [LICENSE](LICENSE).
