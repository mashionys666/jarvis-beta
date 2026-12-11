# PowerShell 5.1 uses the system code page for scripts without a BOM.
$source = [IO.File]::ReadAllText($PSCommandPath, [Text.UTF8Encoding]::new($false, $true))
$body = [regex]::Match($source, '(?s)<#\r?\n(?<body>.*)\r?\n#>\s*\z').Groups['body'].Value
exit (& ([scriptblock]::Create($body)) $PSScriptRoot $args)

<#
param(
    [string]$LauncherDir,
    [string[]]$LauncherArguments
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$root = Split-Path -LiteralPath $LauncherDir
$target = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313'
$mode = $LauncherArguments[0]
$shell = New-Object -ComObject WScript.Shell

function Invoke-Program([string]$Executable, [string[]]$Arguments, [int]$Timeout = 120) {
    # ProcessStartInfo on .NET Framework takes a single Windows command line.
    $quoted = foreach ($argument in $Arguments) {
        '"' + ($argument -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
    }
    $start = [Diagnostics.ProcessStartInfo]::new($Executable, ($quoted -join ' '))
    $start.WorkingDirectory = $root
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

            try {
                Invoke-WebRequest -Uri $uri -OutFile $download -UseBasicParsing -TimeoutSec 90
                $actual = (Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash
                if ($actual -ine $sha256) {
                    throw ('SHA-256 校验失败，实测 {0}。' -f $actual)
                }
                $verified = $true
                break
            } catch {
                Remove-Item -LiteralPath $download -Force -ErrorAction SilentlyContinue
            }
        }
        if (-not $verified) {
            throw '所有镜像均未能提供通过 SHA-256 校验的 Python 安装包。'
        }

        $result = Invoke-Program $download @(
            '/passive', '/norestart', '/log', $installLog, 'InstallAllUsers=0', 'Include_tcltk=1', "TargetDir=$target",
            'Include_launcher=1', 'InstallLauncherAllUsers=0', 'PrependPath=0', 'SimpleInstall=1'
        ) 600
        if ($result.Code -notin @(0, 3010)) {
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


# The lock also covers concurrent first launches from different checkouts.
$lock = [Threading.Mutex]::new($false, 'Local\JarvisOS-ProvisionPython')
$ownsLock = $false
try {
    try { $ownsLock = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsLock = $true }
    if (-not $ownsLock) { return 0 }
    $runner = Join-Path $target 'pythonw.exe'
    if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { Install-Python }
    if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw '未找到 Python 安装结果。' }
    $script = Join-Path $LauncherDir 'bootstrap.py'
    $shell.CurrentDirectory = $root
    $null = $shell.Run(('"{0}" "{1}" "{2}"' -f $runner, $script, $mode), 1, $false)
    return 0
} catch {
    $null = $shell.Popup($_.Exception.Message, 0, 'Jarvis OS', 16)
    return 1
} finally {
    if ($ownsLock) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
#>
