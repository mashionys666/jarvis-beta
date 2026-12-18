"""Console-free desktop setup and launcher. The bootstrap uses only the standard library."""

from __future__ import annotations

import ctypes
import hashlib
import os
import queue
import re
import subprocess
import sys
import threading
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from uuid import uuid4

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import proc as jarvis_proc
from core.paths import JARVIS_CTL, REQUIREMENTS, ROOT_DIR

_VENV = ROOT_DIR / ".venv"
_REQUIREMENTS = ROOT_DIR / REQUIREMENTS
_MARKER = _VENV / ".jarvis-requirements"
_PIP_INDEXES = ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://mirrors.aliyun.com/pypi/simple/",
                "https://pypi.org/simple")
_COMMANDS = {
    "all": (("cockpit",), ("hud", "--skip-onboarding")),
    "hud": (("hud",),),
    "wake": (("hud", "--skip-onboarding"),),
    "cockpit": (("cockpit",),),
    "hidden": (("hud", "--hidden"),),
    "sentinel": (("sentinel", "--foreground"),),
    "worker": (("worker", "daemon"),),
    "upgrade": (("update", "--wizard"),),
}


@contextmanager
def _launch_lock():
    if sys.platform != "win32":
        yield True
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    key = hashlib.sha256(os.fsencode(os.path.normcase(ROOT_DIR))).hexdigest()
    handle = kernel.CreateMutexW(None, False, "Local\\JarvisOS-Launch-" + key)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    finally:
        kernel.CloseHandle(handle)


def _run(python: Path, *args: str, timeout: int) -> subprocess.CompletedProcess[str]:
    return jarvis_proc.run([str(python), "-X", "utf8", *args], cwd=ROOT_DIR,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)


def _checked(python: Path, *args: str, timeout: int) -> None:
    result = _run(python, *args, timeout=timeout)
    if result.returncode:
        raise RuntimeError((result.stdout or "").strip()[-3500:] or f"退出代码 {result.returncode}")


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _base_python() -> Path:
    base = Path(sys._base_executable)
    if base.name.casefold() == "pythonw.exe":
        base = base.with_name("python.exe")
    return base


def _dependencies_ready(python: Path, requirements: str) -> bool:
    names = [re.match(r"[\w.-]+", line).group() for line in requirements.splitlines()
             if re.match(r"[\w.-]+", line)]
    try:
        return _run(
            python, "-I", "-c",
            "import sys; from importlib.metadata import version; "
            "assert sys.prefix != sys.base_prefix; "
            "[version(name) for name in sys.argv[1:] if name != 'tomli' or sys.version_info < (3, 11)]",
            *names, timeout=10,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _ready(python: Path, requirements: str, fingerprint: str) -> bool:
    return (
        python.is_file() and _MARKER.is_file()
        and _MARKER.read_text(encoding="utf-8").strip() == fingerprint
        and _dependencies_ready(python, requirements)
    )


def _install(publish, python: Path, requirements: str, fingerprint: str, *, wizard_only: bool = False) -> None:
    try:
        valid = _run(
            python, "-I", "-c", "import pip, sys; assert sys.prefix != sys.base_prefix", timeout=10,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        valid = False
    if not valid:
        publish(20, "正在创建虚拟环境…")
        if _VENV.exists():
            _VENV.rename(_VENV.with_name(".venv.bootstrap-backup-" + uuid4().hex))
        _checked(_base_python(), "-I", "-m", "venv", str(_VENV), timeout=180)

    if not _dependencies_ready(python, requirements) or not _MARKER.is_file() or (
        _MARKER.read_text(encoding="utf-8").strip() != fingerprint
    ):
        failure = None
        for index in _PIP_INDEXES:
            publish(50, f"正在安装依赖（{index.split('/')[2]}）…")
            try:
                _checked(python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                         "install", "--no-input", "--retries", "1", "--timeout", "15",
                         "--index-url", index, "-r", str(_REQUIREMENTS), timeout=600)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                failure = exc
            else:
                break
        else:
            raise RuntimeError(f"依赖安装失败。\n{failure}")
    if wizard_only:
        # A recovery package is disposable. Never make it the user's installation
        # or mark it installed before they even choose a target.
        return
    publish(80, "正在初始化 Jarvis 并创建快捷方式…")
    _checked(python, str(ROOT_DIR / JARVIS_CTL), "install", "--no-launch", timeout=120)
    pending = _MARKER.with_suffix(".tmp")
    pending.write_text(fingerprint + "\n", encoding="utf-8")
    pending.replace(_MARKER)


def _launch(python: Path, mode: str, *, first_run: bool = False) -> None:
    commands = _COMMANDS["all" if first_run and mode in {"all", "hud", "wake", "cockpit"} else mode]
    for args in commands:
        if mode in {"sentinel", "worker", "upgrade"}:
            from core.paths import find_pythonw

            jarvis_proc.popen([find_pythonw(), str(ROOT_DIR / JARVIS_CTL), *args], cwd=ROOT_DIR,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            _checked(python, str(ROOT_DIR / JARVIS_CTL), *args, timeout=30)


def _progress_window(action) -> int:
    import tkinter as tk
    from tkinter import ttk

    window = tk.Tk()
    window.title("Jarvis OS 安装")
    window.resizable(False, False)
    icon = ROOT_DIR / "app/jarvis.ico"
    if icon.is_file() and sys.platform == "win32":
        window.iconbitmap(str(icon))

    panel = ttk.Frame(window, padding=20)
    panel.grid()
    ttk.Label(panel, text="安装 Jarvis OS", font=("Segoe UI", 16)).grid(sticky="w")
    status = tk.StringVar(value="正在准备安装…")
    ttk.Label(panel, textvariable=status).grid(sticky="w", pady=(14, 8))
    bar = ttk.Progressbar(panel, maximum=100, length=440)
    bar.grid(sticky="ew")
    details = tk.Text(panel, width=56, height=8, state="disabled", wrap="word")
    details.grid(sticky="ew", pady=(12, 8))
    messages = queue.SimpleQueue()
    busy = False
    exit_code = 1

    def publish(percent, message):
        messages.put((percent, message))

    def run_install():
        try:
            action(publish)
        except Exception as exc:
            publish(-1, str(exc))
        else:
            publish(100, "安装完成，Jarvis 已启动。")

    def start():
        nonlocal busy
        busy = True
        retry.grid_remove()
        bar["value"] = 0
        threading.Thread(target=run_install, daemon=True).start()

    def poll():
        nonlocal busy, exit_code
        while not messages.empty():
            percent, message = messages.get()
            details.configure(state="normal")
            details.insert("end", message + "\n")
            details.see("end")
            details.configure(state="disabled")
            if percent < 0:
                busy = False
                status.set("安装未完成。可复制详情或重试。")
                retry.grid(sticky="e")
            else:
                status.set(message)
                bar["value"] = percent
                if percent == 100:
                    busy = False
                    exit_code = 0
                    window.after(700, window.destroy)
                    return
        window.after(100, poll)

    retry = ttk.Button(panel, text="重试", command=start)
    window.protocol("WM_DELETE_WINDOW", lambda: None if busy else window.destroy())
    window.after(0, start)
    window.after(100, poll)
    window.mainloop()
    return exit_code


def main(mode: str = "all") -> int:
    headless = os.environ.get("JARVIS_BOOTSTRAP_HEADLESS") == "1"
    try:
        with _launch_lock() as acquired:
            if not acquired:
                return 0
            requirements = _REQUIREMENTS.read_text(encoding="utf-8")
            fingerprint = hashlib.sha256(requirements.encode("utf-8")).hexdigest()
            python = _venv_python(_VENV)
            if _ready(python, requirements, fingerprint):
                _launch(python, mode)
                return 0

            def setup(publish):
                if not _ready(python, requirements, fingerprint):
                    _install(publish, python, requirements, fingerprint, wizard_only=mode == "upgrade")
                publish(90, "正在启动升级与恢复助手…" if mode == "upgrade" else "正在启动 Jarvis…")
                _launch(python, mode, first_run=True)

            if headless:
                setup(lambda _, message: print(message, flush=True))
                return 0
            return _progress_window(setup)
    except Exception as exc:
        if sys.platform == "win32" and not headless:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "Jarvis OS", 0x10)
        else:
            print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "all"))
