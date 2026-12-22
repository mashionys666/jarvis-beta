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
        # Windows ignores CREATE_NO_WINDOW if either allocation mode is present.
        # Interactive sign-in deliberately goes through visible=True instead.
        incompatible = 0x00000010 | 0x00000008  # CREATE_NEW_CONSOLE | DETACHED_PROCESS
        flags = kwargs.get("creationflags", 0) & ~incompatible
        kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
    return kwargs


def win_subprocess_kwargs(*, below_normal=False):
    """Use the same no-console policy for asyncio and synchronous background tools."""
    if sys.platform != "win32":
        return {}
    return hidden_kwargs(creationflags=0x00004000 if below_normal else 0)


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
