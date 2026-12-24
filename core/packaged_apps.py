"""Registered Windows packaged GUI apps, addressed only by their display name."""
from __future__ import annotations

from dataclasses import dataclass
import ctypes as ct
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

from core import proc as jarvis_proc


@dataclass(frozen=True)
class PackagedApp:
    aumid: str
    package: str


# The script is fixed; the display name is data read from stdin, never code.
_QUERY = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$name = [Console]::In.ReadToEnd()
$entries = @(Get-StartApps | Where-Object { [String]::Equals($_.Name, $name, [StringComparison]::OrdinalIgnoreCase) })
if ($entries.Count -gt 64) { throw 'too many matches' }
$result = @()
foreach ($item in $entries) {
  if ($item.AppID -notmatch '^([A-Za-z0-9][A-Za-z0-9._-]*_[A-Za-z0-9]{13})!([A-Za-z0-9][A-Za-z0-9._-]*)$') { continue }
  $family = $Matches[1]; $id = $Matches[2]
  foreach ($pkg in @(Get-AppxPackage -Name $family.Substring(0,$family.LastIndexOf('_')))) {
    if ($pkg.SignatureKind -notin 'System','Store' -or $pkg.IsDevelopmentMode) { continue }
    if ($pkg.PackageFamilyName -cne $family -or $pkg.IsFramework -or $pkg.IsResourcePackage -or [int]$pkg.Status -ne 0) { continue }
    $manifest = Get-AppxPackageManifest -Package $pkg.PackageFullName
    $apps = @($manifest.SelectNodes("//*[local-name()='Applications']/*[local-name()='Application']"))
    foreach ($app in $apps) {
      if ($app.Id -ceq $id -and $app.SelectSingleNode("./*[local-name()='VisualElements']")) {
        $result += @{ aumid = $item.AppID; package = $pkg.PackageFullName }
      }
    }
  }
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
ConvertTo-Json -InputObject @($result) -Compress
'''


def resolve(name: str) -> tuple[set[PackagedApp], bool]:
    if sys.platform != 'win32':
        return set(), False
    executable = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        result = jarvis_proc.run([str(executable), '-NoProfile', '-NonInteractive', '-Command', _QUERY],
                                input=name.encode('utf-8'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=6, check=True)
        if len(result.stdout) > 65536:
            return set(), False
        entries = json.loads(result.stdout.decode('utf-8'))
        if not isinstance(entries, list) or len(entries) > 64:
            return set(), False
        found = set()
        for entry in entries:
            aumid, package = entry['aumid'], entry['package']
            if (not isinstance(aumid, str) or not isinstance(package, str)
                    or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*_[A-Za-z0-9]{13}![A-Za-z0-9][A-Za-z0-9._-]*', aumid)
                    or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', package)):
                return set(), False
            found.add(PackagedApp(aumid, package))
        return found, True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return set(), False


def running(app: PackagedApp) -> bool | None:
    """Check process package and application identity in this login session."""
    import psutil  # Only the Windows desktop uses process inspection.

    k = ct.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.argtypes = [ct.c_uint32, ct.c_int, ct.c_uint32]
    k.OpenProcess.restype = ct.c_void_p
    k.CloseHandle.argtypes = [ct.c_void_p]
    k.GetPackageFullName.argtypes = [ct.c_void_p, ct.POINTER(ct.c_uint32), ct.c_wchar_p]
    k.GetApplicationUserModelId.argtypes = [ct.c_void_p, ct.POINTER(ct.c_uint32), ct.c_wchar_p]
    session = ct.c_uint32()
    if not k.ProcessIdToSessionId(os.getpid(), ct.byref(session)):
        return None
    unknown = False
    for proc in psutil.process_iter(['pid']):
        pid = proc.info['pid']
        other = ct.c_uint32()
        if not k.ProcessIdToSessionId(pid, ct.byref(other)) or other.value != session.value:
            continue
        handle = k.OpenProcess(0x1000, False, pid)
        if not handle:
            unknown = True
            continue
        try:
            def identity(fn):
                size = ct.c_uint32(0)
                rc = fn(handle, ct.byref(size), None)
                if rc == 15700:  # APPMODEL_ERROR_NO_PACKAGE
                    return ''
                if rc != 122 or not 1 <= size.value <= 4096:
                    return None
                buf = ct.create_unicode_buffer(size.value)
                return buf.value if fn(handle, ct.byref(size), buf) == 0 else None
            package = identity(k.GetPackageFullName)
            if package is None:
                unknown = True
            elif package.casefold() == app.package.casefold():
                aumid = identity(k.GetApplicationUserModelId)
                if aumid is None:
                    unknown = True
                elif aumid.casefold() == app.aumid.casefold():
                    return True
        finally:
            k.CloseHandle(handle)
    return None if unknown else False


def activate(app: PackagedApp) -> None:
    """Activate the validated app ID using IApplicationActivationManager."""
    ole = ct.OleDLL('ole32')
    ole.CoInitializeEx(None, 2)
    obj = ct.c_void_p()
    try:
        cls = UUID('45ba127d-10a8-46ea-8ab7-56ea9078943c').bytes_le
        iid = UUID('2e941141-7f97-4756-ba1d-9decde894a3d').bytes_le
        ole.CoCreateInstance(cls, None, 4, iid, ct.byref(obj))
        table = ct.cast(obj, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
        call = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, ct.c_wchar_p, ct.c_wchar_p,
                              ct.c_uint32, ct.POINTER(ct.c_uint32))(table[3])
        pid = ct.c_uint32()
        hr = call(obj, app.aumid, None, 0, ct.byref(pid))
        if hr < 0:
            raise OSError('Package activation failed', hr)
    finally:
        if obj:
            table = ct.cast(obj, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
            ct.WINFUNCTYPE(ct.c_ulong, ct.c_void_p)(table[2])(obj)
        ole.CoUninitialize()
