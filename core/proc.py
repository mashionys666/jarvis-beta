"""Subprocess entry points with a console-free Windows default."""

from __future__ import annotations

import subprocess
import sys


def hidden_kwargs(*, show_gui=False, **kwargs):
    """Keep caller flags and startup handles while hiding the Windows console."""
    if sys.platform == "win32":
        startup = kwargs.get("startupinfo")
        startup = startup.copy() if startup is not None else subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 1 if show_gui else subprocess.SW_HIDE  # SW_SHOWNORMAL for GUI apps
        kwargs["startupinfo"] = startup
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
    return kwargs


def run(*args, visible=False, **kwargs):
    return subprocess.run(*args, **(kwargs if visible else hidden_kwargs(**kwargs)))


def popen(*args, visible=False, show_gui=False, **kwargs):
    return subprocess.Popen(*args, **(kwargs if visible else hidden_kwargs(show_gui=show_gui, **kwargs)))


def check_output(*args, visible=False, **kwargs):
    return subprocess.check_output(*args, **(kwargs if visible else hidden_kwargs(**kwargs)))


def check_call(*args, visible=False, **kwargs):
    return subprocess.check_call(*args, **(kwargs if visible else hidden_kwargs(**kwargs)))


def call(*args, visible=False, **kwargs):
    return subprocess.call(*args, **(kwargs if visible else hidden_kwargs(**kwargs)))
