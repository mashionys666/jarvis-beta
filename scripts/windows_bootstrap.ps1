# Windows PowerShell 5.1 reads BOM-free script files using the system code page.
# Keep the entry point ASCII and explicitly decode the UTF-8 script in the comment.
$ErrorActionPreference = 'Stop'
$source = [IO.File]::ReadAllText($PSCommandPath, [Text.UTF8Encoding]::new($false, $true))
$body = [regex]::Match($source, '(?s)<#\r?\n(?<body>.*)\r?\n#>\s*\z').Groups['body'].Value
exit (& ([scriptblock]::Create($body)) $PSScriptRoot)

<#
param([string]$ScriptRoot)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -LiteralPath $ScriptRoot
$headless = $env:JARVIS_BOOTSTRAP_HEADLESS -eq '1' -or -not [Environment]::UserInteractive -or
    [Console]::IsOutputRedirected -or ([Environment]::GetCommandLineArgs() -contains '-NonInteractive')
if ($headless -and [Console]::IsOutputRedirected) {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
}
$resume = @{ Stage = 0 }
$worker = {
    param([string]$Root, $Messages, [hashtable]$Resume)

    Set-StrictMode -Version Latest
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    [Net.ServicePointManager]::SecurityProtocol = (
        [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    )

    function Publish([string]$Text, [int]$Percent = -1) {
        if ($null -eq $Messages) {
            Write-Host $Text
        } else {
            $Messages.Enqueue(@{ Text = $Text; Percent = $Percent })
        }
    }

    function Invoke-Program([string]$Executable, [string[]]$Arguments, [int]$Timeout = 120) {
        # ProcessStartInfo on .NET Framework takes a single Windows command line.
        $quoted = foreach ($argument in $Arguments) {
            '"' + ($argument -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
        }
        $start = [Diagnostics.ProcessStartInfo]::new($Executable, ($quoted -join ' '))
        $start.WorkingDirectory = $Root
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $start.StandardOutputEncoding = [Text.Encoding]::UTF8
        $start.StandardErrorEncoding = [Text.Encoding]::UTF8
        $start.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'

        $process = [Diagnostics.Process]::Start($start)
        try {
            $stdout = $process.StandardOutput.ReadToEndAsync()
            $stderr = $process.StandardError.ReadToEndAsync()
            if (-not $process.WaitForExit($Timeout * 1000)) {
                if (-not $process.HasExited) {
                    $process.Kill()
                }
                throw ('{0} 运行超时（{1} 秒）。' -f $Executable, $Timeout)
            }
            # Detached children may outlive a controller command.
            $null = [Threading.Tasks.Task]::WaitAll(@($stdout, $stderr), 2000)
            return @{
                Code = $process.ExitCode
                Stdout = if ($stdout.IsCompleted) { $stdout.GetAwaiter().GetResult().Trim() } else { '' }
                Stderr = if ($stderr.IsCompleted) { $stderr.GetAwaiter().GetResult().Trim() } else { '' }
            }
        } finally {
            $process.Dispose()
        }
    }

    function Report-Output($Result) {
        $output = ($Result.Stdout, $Result.Stderr -join [Environment]::NewLine).Trim()
        if ($output.Length -gt 4000) {
            $output = $output.Substring($output.Length - 4000)
        }
        if ($output) {
            Publish $output
        }
    }

    function Assert-ProgramSucceeded($Result, [string]$Action) {
        Report-Output $Result
        if ($Result.Code -ne 0) {
            throw ('{0}失败（退出代码 {1}）。' -f $Action, $Result.Code)
        }
    }

    function Test-Python([string]$Path, [switch]$Virtual) {
        if (-not $Path -or $Path -match '(?i)[\\/]WindowsApps(?:[\\/]|$)' -or
            -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
            return $false
        }

        $code = @'
import pathlib
import sys

if sys.version_info < (3, 10):
    raise SystemExit(1)
import ensurepip
import tkinter
import venv

tcl = tkinter.Tcl()
tk = pathlib.Path(tcl.eval('info library')).parent / ('tk' + str(tkinter.TkVersion))
if not (tk / 'tk.tcl').is_file():
    raise SystemExit(1)
'@
        if ($Virtual) {
            $code += [Environment]::NewLine + 'import pip; raise SystemExit(sys.prefix == sys.base_prefix)'
        }
        try {
            $result = Invoke-Program $Path @('-I', '-X', 'utf8', '-c', $code) 10
            return $result.Code -eq 0
        } catch {
            Publish $_.Exception.Message
            return $false
        }
    }

    function Find-BasePython {
        $candidates = @(
            if ($env:LOCALAPPDATA) {
                Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'
            }
            $launchers = @(
                Get-Command py.exe -CommandType Application -All -ErrorAction SilentlyContinue |
                    ForEach-Object { $_.Path }
                if ($env:LOCALAPPDATA) {
                    Join-Path $env:LOCALAPPDATA 'Programs\Python\Launcher\py.exe'
                }
            )
            foreach ($launcher in ($launchers | Select-Object -Unique)) {
                if ($launcher -match '(?i)[\\/]WindowsApps(?:[\\/]|$)' -or
                    -not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
                    continue
                }
                try {
                    $result = Invoke-Program $launcher @('-3', '-I', '-X', 'utf8', '-c', 'import sys; print(sys.executable)') 10
                    if ($result.Code -eq 0) {
                        $result.Stdout
                    }
                } catch {
                    Publish $_.Exception.Message
                }
            }
            Get-Command python.exe, python3.exe -CommandType Application -All -ErrorAction SilentlyContinue |
                ForEach-Object { $_.Path }

            $registryRoots = @(
                'HKCU:\Software\Python\PythonCore'
                'HKLM:\Software\Python\PythonCore'
                'HKLM:\Software\WOW6432Node\Python\PythonCore'
            )
            foreach ($registryRoot in $registryRoots) {
                foreach ($version in (Get-ChildItem -LiteralPath $registryRoot -ErrorAction SilentlyContinue)) {
                    $installPath = Get-Item -LiteralPath ($version.PSPath + '\InstallPath') -ErrorAction SilentlyContinue
                    if ($null -eq $installPath) {
                        continue
                    }
                    $executable = $installPath.GetValue('ExecutablePath')
                    if ($executable) {
                        $executable
                    } elseif ($installPath.GetValue('')) {
                        Join-Path ($installPath.GetValue('')) 'python.exe'
                    }
                }
            }
        )
        foreach ($candidate in ($candidates | Select-Object -Unique)) {
            if (Test-Python $candidate) {
                return $candidate
            }
        }
    }

    function Install-Python {
        if (-not [Environment]::Is64BitOperatingSystem) {
            throw '自动安装需要 64 位 Windows。请先安装支持 Tcl/Tk 和 venv 的 Python 3.10 或更高版本。'
        }
        $version = '3.13.5'
        $file = 'python-3.13.5-amd64.exe'
        $sha256 = 'c1cb40978b28f696b111c36034a1bdeda17d25e35c74a08ef5e5ff405a63fc20'
        $mirrors = @(
            "https://registry.npmmirror.com/-/binary/python/$version/$file"
            "https://mirrors.huaweicloud.com/python/$version/$file"
            "https://www.python.org/ftp/python/$version/$file"
        )
        $tempPath = Join-Path ([IO.Path]::GetTempPath()) ('jarvis-bootstrap-' + [guid]::NewGuid().ToString('N'))
        $download = Join-Path $tempPath $file
        $installLog = Join-Path $tempPath 'python-install.log'
        try {
            $null = [IO.Directory]::CreateDirectory($tempPath)
            $verified = $false
            foreach ($uri in $mirrors) {
                Publish ('正在下载 Python（{0}）…' -f ([uri]$uri).Host) 15
                try {
                    Invoke-WebRequest -Uri $uri -OutFile $download -UseBasicParsing -TimeoutSec 90
                    $actual = (Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash
                    if ($actual -ine $sha256) {
                        throw ('SHA-256 校验失败，实测 {0}。' -f $actual)
                    }
                    $verified = $true
                    break
                } catch {
                    Publish ("$uri | " + $_.Exception.Message)
                    Remove-Item -LiteralPath $download -Force -ErrorAction SilentlyContinue
                }
            }
            if (-not $verified) {
                throw '所有镜像均未能提供通过 SHA-256 校验的 Python 安装包。'
            }

            Publish '正在为当前用户安装 Python…' 30
            $result = Invoke-Program $download @(
                '/quiet', '/norestart', '/log', $installLog, 'InstallAllUsers=0', 'Include_tcltk=1',
                'Include_launcher=1', 'InstallLauncherAllUsers=0', 'PrependPath=0', 'SimpleInstall=1'
            ) 600
            Report-Output $result
            if ($result.Code -notin @(0, 3010)) {
                if (Test-Path -LiteralPath $installLog -PathType Leaf) {
                    Publish ((Get-Content -LiteralPath $installLog -Encoding UTF8 -Tail 25) -join [Environment]::NewLine)
                }
                throw ('Python 安装失败（退出代码 {0}）。' -f $result.Code)
            }
        } finally {
            if (Test-Path -LiteralPath $tempPath -PathType Container) {
                Get-ChildItem -LiteralPath $tempPath -File -Force -ErrorAction SilentlyContinue |
                    Remove-Item -Force -ErrorAction SilentlyContinue
                Remove-Item -LiteralPath $tempPath -ErrorAction SilentlyContinue
            }
        }
    }

    function Get-PipIndexes {
        Add-Type -AssemblyName System.Net.Http
        $indexes = @(
            'https://pypi.tuna.tsinghua.edu.cn/simple'
            'https://mirrors.aliyun.com/pypi/simple/'
            'https://pypi.org/simple'
        )
        $client = [Net.Http.HttpClient]::new()
        $client.Timeout = [TimeSpan]::FromSeconds(5)
        $reachable = [Collections.Generic.List[string]]::new()
        try {
            # Probe the same package on each index concurrently and keep response order.
            $pending = @(
                foreach ($index in $indexes) {
                    @{
                        Index = $index
                        Request = $client.GetAsync("$($index.TrimEnd('/'))/pip/", [Net.Http.HttpCompletionOption]::ResponseHeadersRead)
                    }
                }
            )
            while ($pending.Count) {
                $tasks = [Threading.Tasks.Task[]]@($pending | ForEach-Object { $_.Request })
                $winner = [Threading.Tasks.Task]::WaitAny($tasks, 5500)
                if ($winner -lt 0) {
                    break
                }
                $probe = $pending[$winner]
                $pending = @($pending | Where-Object { $_.Index -ne $probe.Index })
                try {
                    $response = $probe.Request.GetAwaiter().GetResult()
                    try {
                        if ($response.IsSuccessStatusCode) {
                            $reachable.Add($probe.Index)
                        } else {
                            Publish ('{0} | HTTP {1}' -f $probe.Index, [int]$response.StatusCode)
                        }
                    } finally {
                        $response.Dispose()
                    }
                } catch {
                    Publish ($probe.Index + ' | ' + $_.Exception.Message)
                }
            }
        } finally {
            $client.Dispose()
        }
        $reachable.ToArray()
        # A failed probe can be transient, and local wheels may already satisfy the requirements.
        $indexes | Where-Object { $_ -notin $reachable }
    }

    try {
        $venvPath = Join-Path $Root '.venv'
        $venv = Join-Path $venvPath 'Scripts\python.exe'
        if ($Resume.Stage -lt 1) {
            Publish '正在检查运行环境...' 5
            if (-not (Test-Python $venv -Virtual)) {
                $python = Find-BasePython
                if (-not $python) {
                    Publish '未检测到 Python，正在自动部署 Python 3.13 运行环境...' 10
                    Install-Python
                    $python = Find-BasePython
                }
                if (-not $python) {
                    throw '未找到支持 Tcl/Tk 和 venv 的 Python 3.10 或更高版本。'
                }

                Publish '正在配置独立虚拟环境与核心组件...' 40
                Publish $python
                $venvConfig = Join-Path $venvPath 'pyvenv.cfg'
                if (Test-Path -LiteralPath $venvConfig -PathType Leaf) {
                    # Preserve a broken environment so an interpreter switch cannot reuse its wheels.
                    $backup = '.venv.bootstrap-backup-' + [guid]::NewGuid().ToString('N')
                    Rename-Item -LiteralPath $venvPath -NewName $backup
                    Publish ('旧虚拟环境已保留在 {0}。' -f $backup)
                }
                $result = Invoke-Program $python @('-I', '-m', 'venv', $venvPath) 180
                Assert-ProgramSucceeded $result '创建虚拟环境'
                if (-not (Test-Python $venv -Virtual)) {
                    throw '新虚拟环境未通过 Python、Tcl/Tk 或 pip 检查。'
                }
            }
            $Resume.Stage = 1
        }

        if ($Resume.Stage -lt 2) {
            Publish '正在配置独立虚拟环境与核心组件...' 50
            $installed = $false
            foreach ($index in (Get-PipIndexes)) {
                Publish ('正在安装依赖（{0}）…' -f ([uri]$index).Host) 60
                try {
                    $result = Invoke-Program $venv @(
                        '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', 'install', '--no-input',
                        '--upgrade', '--retries', '1', '--timeout', '15', '--index-url', $index, '-r', 'requirements.txt'
                    ) 600
                    Assert-ProgramSucceeded $result '安装依赖'
                    $installed = $true
                    break
                } catch {
                    Publish $_.Exception.Message
                }
            }
            if (-not $installed) {
                throw '所有依赖镜像均未能完成安装。'
            }
            $Resume.Stage = 2
        }

        if ($Resume.Stage -lt 3) {
            Publish '正在初始化个人管家并创建快捷方式...' 80
            $result = Invoke-Program $venv @('jarvis_ctl.py', 'install', '--no-launch')
            Assert-ProgramSucceeded $result '初始化 Jarvis'
            $Resume.Stage = 3
        }

        if ($Resume.Stage -lt 4) {
            Publish '正在打开驾驶舱…' 90
            $result = Invoke-Program $venv @('jarvis_ctl.py', 'cockpit')
            Assert-ProgramSucceeded $result '打开驾驶舱'
            $Resume.Stage = 4
        }

        if ($Resume.Stage -lt 5) {
            Publish '正在启动桌面 HUD…' 95
            $result = Invoke-Program $venv @('jarvis_ctl.py', 'hud', '--skip-onboarding')
            Assert-ProgramSucceeded $result '启动桌面 HUD'
            $Resume.Stage = 5
        }

        Publish '安装完成，Jarvis 已启动。' 100
    } catch {
        Publish $_.Exception.Message
        throw
    }
}

# Prevent overlapping attempts in the same checkout.
$hash = [Security.Cryptography.SHA256]::Create()
try {
    $rootKey = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($root.ToUpperInvariant()))).Replace('-', '')
} finally {
    $hash.Dispose()
}

$mutex = [Threading.Mutex]::new($false, "Local\JarvisWindowsBootstrap-$rootKey")
$ownsMutex = $false
try {
    try {
        $ownsMutex = $mutex.WaitOne(0)
    } catch [Threading.AbandonedMutexException] {
        $ownsMutex = $true
    }
    if (-not $ownsMutex) {
        if ($headless) {
            [Console]::Error.WriteLine('此目录已有 Jarvis 安装任务正在运行。')
        } else {
            Add-Type -AssemblyName System.Windows.Forms
            $null = [Windows.Forms.MessageBox]::Show('此目录已有 Jarvis 安装任务正在运行。', 'Jarvis OS 安装')
        }
        return 1
    }

    if ($headless) {
        try {
            & $worker $root $null $resume
            return 0
        } catch {
            return 1
        }
    }

    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [Windows.Forms.Application]::EnableVisualStyles()
    $surface = [Drawing.Color]::FromArgb(18, 23, 32)
    $panel = [Drawing.Color]::FromArgb(28, 37, 49)
    $ink = [Drawing.Color]::FromArgb(233, 241, 249)
    $muted = [Drawing.Color]::FromArgb(162, 180, 201)
    $accent = [Drawing.Color]::FromArgb(64, 197, 221)
    $errorColor = [Drawing.Color]::FromArgb(255, 163, 156)
    $font = [Drawing.Font]::new('Microsoft YaHei UI', 10)
    $titleFont = [Drawing.Font]::new('Microsoft YaHei UI', 20, [Drawing.FontStyle]::Bold)

    $form = [Windows.Forms.Form]::new()
    $form.Text = 'Jarvis OS 安装'
    $form.ClientSize = [Drawing.Size]::new(560, 352)
    $form.StartPosition = 'CenterScreen'
    $form.FormBorderStyle = 'FixedDialog'
    $form.MaximizeBox = $false
    $form.BackColor = $surface
    $form.ForeColor = $ink
    $form.Font = $font

    $heading = [Windows.Forms.Label]::new()
    $heading.Text = '安装 Jarvis OS'
    $heading.Font = $titleFont
    $heading.AutoSize = $true
    $heading.Location = [Drawing.Point]::new(24, 20)

    $status = [Windows.Forms.Label]::new()
    $status.Location = [Drawing.Point]::new(26, 74)
    $status.Size = [Drawing.Size]::new(508, 27)
    $status.Text = '正在准备安装…'
    $status.ForeColor = $muted

    $track = [Windows.Forms.Panel]::new()
    $track.Location = [Drawing.Point]::new(26, 110)
    $track.Size = [Drawing.Size]::new(508, 5)
    $track.BackColor = $panel
    $bar = [Windows.Forms.Panel]::new()
    $bar.BackColor = $accent
    $bar.Height = $track.Height
    $bar.Width = 0
    $track.Controls.Add($bar)

    $details = [Windows.Forms.TextBox]::new()
    $details.Location = [Drawing.Point]::new(26, 133)
    $details.Size = [Drawing.Size]::new(508, 152)
    $details.BackColor = $panel
    $details.ForeColor = $muted
    $details.BorderStyle = 'FixedSingle'
    $details.Multiline = $true
    $details.ReadOnly = $true
    $details.ScrollBars = 'Vertical'
    $details.TabStop = $false

    $copy = [Windows.Forms.Button]::new()
    $copy.Text = '复制错误详情'
    $copy.SetBounds(26, 301, 118, 34)
    $retry = [Windows.Forms.Button]::new()
    $retry.Text = '重试'
    $retry.SetBounds(416, 301, 118, 34)
    foreach ($button in @($copy, $retry)) {
        $button.FlatStyle = 'Flat'
        $button.BackColor = $panel
        $button.FlatAppearance.BorderColor = $panel
        $button.Visible = $false
    }
    $retry.ForeColor = $accent
    $form.Controls.AddRange(@($heading, $status, $track, $details, $copy, $retry))

    $state = @{
        Messages = [Collections.Concurrent.ConcurrentQueue[object]]::new()
        Runner = $null
        Pending = $null
        Result = 1
        CloseAt = $null
    }
    $timer = [Windows.Forms.Timer]::new()
    $timer.Interval = 100

    function Start-Setup {
        $details.Clear()
        $status.Text = '正在准备安装…'
        $status.ForeColor = $muted
        $bar.Width = 0
        $copy.Text = '复制错误详情'
        $copy.Hide()
        $retry.Hide()
        try {
            $state.Runner = [PowerShell]::Create()
            $null = $state.Runner.AddScript($worker.ToString()).AddArgument($root).AddArgument($state.Messages).AddArgument($resume)
            $state.Pending = $state.Runner.BeginInvoke()
        } catch {
            $details.Text = $_.Exception.Message
            Show-SetupFailure
        }
    }

    function Show-SetupFailure {
        if ($null -ne $state.Runner) {
            $state.Runner.Dispose()
        }
        $state.Runner = $null
        $state.Pending = $null
        $status.Text = '安装未完成。可重试或复制详情。'
        $status.ForeColor = $errorColor
        $copy.Show()
        $retry.Show()
    }

    $copy.Add_Click({
        try {
            [Windows.Forms.Clipboard]::SetText($details.Text)
            $copy.Text = '已复制'
        } catch {
            $null = $details.Focus()
            $details.SelectAll()
            $status.Text = '复制失败，按 Ctrl+C 可复制选中的详情。'
        }
    })
    $retry.Add_Click({ Start-Setup })
    $form.Add_Shown({ Start-Setup })
    $form.Add_FormClosing({
        param($sender, $eventArgs)
        if ($null -ne $state.Runner -and $eventArgs.CloseReason -eq 'UserClosing') {
            $eventArgs.Cancel = $true
        }
    })
    $timer.Add_Tick({
        $message = $null
        while ($state.Messages.TryDequeue([ref]$message)) {
            if ($message.Percent -ge 0) {
                $status.Text = $message.Text
                $bar.Width = [int]($track.Width * ($message.Percent / 100))
            }
            $details.AppendText($message.Text + [Environment]::NewLine)
        }
        if ($null -ne $state.Pending -and $state.Pending.IsCompleted -and $state.Messages.IsEmpty) {
            try {
                $null = $state.Runner.EndInvoke($state.Pending)
                $state.Runner.Dispose()
                $state.Runner = $null
                $state.Pending = $null
                $state.Result = 0
                $state.CloseAt = [DateTime]::UtcNow.AddSeconds(1)
            } catch {
                $details.AppendText($_.Exception.Message + [Environment]::NewLine)
                Show-SetupFailure
            }
        }
        if ($null -ne $state.CloseAt -and [DateTime]::UtcNow -ge $state.CloseAt) {
            $form.Close()
        }
    })

    try {
        $timer.Start()
        $null = $form.ShowDialog()
        return $state.Result
    } finally {
        $timer.Dispose()
        if ($null -ne $state.Runner) {
            $state.Runner.Dispose()
        }
        $form.Dispose()
        $titleFont.Dispose()
        $font.Dispose()
    }
} finally {
    if ($ownsMutex) {
        $mutex.ReleaseMutex()
    }
    $mutex.Dispose()
}
#>
