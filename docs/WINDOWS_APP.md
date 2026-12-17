# Windows 应用构建与验收

目标环境为 Windows 10/11 x64，使用系统 .NET Framework 4.8。最终用户无需系统 Python、开发工具或管理员权限。首次启动可以离线完成。联网服务、模型和语音包需要用户另行配置或按需下载。

## 安装、迁移和卸载

双击 `Jarvis-Setup-1.1.0.exe`，确认安装路径，按需要勾选登录后启动。从开始菜单打开「Jarvis 助手」或「Jarvis 总览」。首次使用先完成或跳过引导。若来源或摘要无法确认，请停止安装并核对发行信息。

- 程序安装在 `%LOCALAPPDATA%\Programs\Jarvis`。其中 `Jarvis.exe` 为 GUI 启动器，`engine\` 为应用代码，`runtime\` 为嵌入式 Python。
- 记忆、看板、认证、配置和语音组件保存在 `%LOCALAPPDATA%\JarvisOS`。卸载默认保留数据。只有交互式卸载时主动勾选并二次确认才会删除归属清晰的整个数据目录。先备份其中需要的文件。
- 从便携版迁移时先完全退出旧版。**在首次初始化前**选择「Jarvis 导入便携包」并选中包含 `jarvis_ctl.py` 的旧根目录。首次普通启动也会检查常用解压目录。确认后复制 `instance\`、根目录 `.env` 及旧总览认证和大脑配置，保留旧文件。已有实例内容优先。拒绝链接、重叠目录及向已有配置的目标合并。若选择全新配置后再想迁移，先备份并移走新数据目录，再从开始菜单导入。
- 可识别的旧版桌面与开始菜单链接会改指新程序，非本应用的同名链接保留。固定到任务栏的旧链接需手工重新固定。
- 引擎更新须通过 Ed25519 签名及清单核对。内置解释器、依赖或启动器需要更换时，关闭 HUD、总览及其后台服务后运行新安装器。安装器会替换整个程序树，请勿把个人文件放在其中。便携版仍可使用原来的 VBS 和更新入口。

在 PowerShell 中可等候静默安装结束并检查退出码。

```powershell
$setup = (Resolve-Path .\dist\Jarvis-Setup-1.1.0.exe).Path
$job = Start-Process -FilePath $setup -ArgumentList '/S','/NOAUTOSTART' -WindowStyle Hidden -Wait -PassThru
$job.ExitCode
```

`/S` 为静默模式。首次安装默认关闭自启，升级默认保留已有选择。`/AUTOSTART` 和 `/NOAUTOSTART` 可显式设置。静默卸载用安装器 `/UNINSTALL /S` 或安装目录内的 `Uninstall.exe /S`，始终保留个人数据。运行中的卸载器会移至用户临时目录，留待系统清理。退出码 0 成功，1 错误，2 参数无效，1602 取消，1618 已有另一安装进程。

| 启动参数 | 行为 |
| --- | --- |
| 无参数 | 首次进入引导，之后打开或唤醒 HUD |
| `--overview` | 打开本机总览，使用 Edge、Chrome 或默认浏览器 |
| `--hud` | 直接启动 HUD，便于诊断 |
| `--hidden` | 已初始化时后台启动，防止登录抢占首次导入 |
| `--migrate-from [目录]` | 选择旧包并确认迁移 |
| `--self-test` | 检查内置运行时、GUI 依赖、路径和入口，返回 0 表示成功 |

## 构建

构建机准备 x64 CPython 3.13 和 pip，及 Windows 自带的 `Framework64\v4.0.30319\csc.exe`、Windows Installer 只读接口和 `expand.exe`。用已安装项目依赖的解释器，在仓库根目录运行。下面以项目虚拟环境为例，虚拟环境只供开发机使用。

```powershell
.\.venv\Scripts\python.exe scripts\build_windows_app.py --version 1.1.0
```

首次构建从 [Python 官方目录](https://www.python.org/ftp/python/3.13.17/) 获取 x64 embed ZIP 与同版本的 Tcl/Tk MSI，从 PyPI 下载锁定的二进制 wheel。缓存位于 `build/windows-cache`。输入齐备后可增加 `--offline`，缺件或哈希不符会停止。构建不会执行 MSI 安装操作，也不拷贝构建机的 site-packages。修改依赖时复核 `requirements.txt` 摘要、`scripts/windows-runtime.lock.txt` 和所选 CPython 的 ABI，核对来源和许可证后再更新锁文件。

每次构建使用全新临时目录，严格公开导出通过后再做文件路径、私钥、链接和自检。输出都在 Git 忽略的 `dist\` 下。

- `Jarvis-Setup-1.1.0.exe` 为本地验收安装包。
- `Jarvis-Setup-1.1.0.exe.sha256` 用于比对传输或保存过程中是否改变。
- `Jarvis-Setup-1.1.0.manifest.json` 记录输入摘要、编译器摘要、逐文件清单及安装器摘要。卸载程序由打包阶段生成，安装器对包含它的内嵌 ZIP 整体校验。

固定输入、文件顺序与 ZIP 时间便于重建。Framework 编译器产生的构建标识可能变化，重新构建后要使用配套的新摘要。默认流程不读发行私钥，不产生正式发行签名。

## 自动验收

```powershell
$env:PYTHONPATH = (Get-Location).Path
.\.venv\Scripts\python.exe -m unittest app.test_windows_build app.test_windows_launcher app.test_windows_setup app.test_windows_update
.\.venv\Scripts\python.exe scripts\verify_windows_app.py dist\Jarvis-Setup-1.1.0.exe
.\.venv\Scripts\python.exe -m unittest discover -s app -p "test_*.py" -t .
Get-FileHash -Algorithm SHA256 .\dist\Jarvis-Setup-1.1.0.exe
& "$env:ProgramFiles\Windows Defender\MpCmdRun.exe" -Scan -ScanType 3 -File (Resolve-Path .\dist\Jarvis-Setup-1.1.0.exe).Path
$LASTEXITCODE
```

仅验证自己构建的可信安装包。验收脚本创建带标记的临时用户目录，生成真实快捷方式，以文本替代注册表，清除系统 Python 路径，核对安装内容，使用内置解释器检查回环总览 HTML、提醒存储、独立桌面上的原生浮球及低功耗恢复。模拟更新只用临时密钥，随后重装和卸载并逐字节比对用户数据。无可用桌面或图形测试失败会返回错误。验收不验证实际浏览器绘制、系统托盘、登录和真实卸载注册。

对最终文件记录 Defender 版本、摘要、退出码和检测结果。服务不可用、命令出错或扫描不完整时应保留待验状态。外发前应由发行负责人签署引擎清单、启动器、卸载器和最终安装包，添加时间戳，重新生成摘要并验签复扫。签名后新文件仍可能有 [SmartScreen 信誉提示](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation)，不要关闭系统防护。

## 十分钟真机验收清单

请使用 Windows Sandbox 或没有现有配置的临时标准账户，准备已核验的安装包和可丢弃的便携样本。使用测试资料，避免在已有个人数据的账户测试清空。

1. **0–2 分钟**　断网双击安装，确认无提权提示和命令窗，检查开始菜单、桌面、设置中的卸载项及可选自启。
2. **2–4 分钟**　先导入旧包样本，确认旧目录不变。另在空白环境检查初次引导，完成或跳过后双击两次助手，确认只有一个 HUD。
3. **4–6 分钟**　打开总览，保存一项测试设置并设一分钟提醒。检查浮球切换、托盘唤醒、提醒触发及低功耗恢复。查看用户目录，确认程序树无新建实例和密钥。
4. **6–8 分钟**　退出应用并等总览服务结束。覆盖安装后检查设置、记忆和快捷方式，注销再登录检查所选自启。用已签名测试包核对引擎更新，或核查上面的隔离验收结果。
5. **8–10 分钟**　从设置卸载并保留数据，检查程序与入口已消失。重装验证数据仍在。仅在可丢弃账户核对主动清空需要再次确认。
