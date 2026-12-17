"""Start the installed application in its bundled interpreter."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_COMMANDS = {
    "": ["hud"],
    "--migrate-from": ["hud"],
    "--hud": ["hud", "--skip-onboarding"],
    "--hidden": ["hud", "--hidden"],
    "--overview": ["cockpit"],
}


def _self_test() -> int:
    """Check the real interpreter, GUI libraries and routing without creating an instance."""
    import tkinter

    import numpy
    from PIL import Image, ImageTk

    import jarvis_ctl
    from core.paths import ROOT_DIR, find_python_cli, find_pythonw, get_data_dir
    from core.windows_install import maybe_migrate_portable

    runtime = ROOT_DIR.parent / "runtime"
    data = Path(os.environ["LOCALAPPDATA"]) / "JarvisOS"
    checks = (
        Path.cwd() == ROOT_DIR,
        Path(sys.executable) == Path(find_pythonw()) == runtime / "pythonw.exe",
        Path(find_python_cli()) == runtime / "python.exe",
        get_data_dir(auto_bootstrap=False) == data.resolve(),
        Path(os.environ["JARVIS_ENV_FILE"]) == data / ".env",
        os.environ.get("JARVIS_AUTO_BOOTSTRAP") == "1",
        callable(jarvis_ctl.main) and callable(maybe_migrate_portable),
        callable(ImageTk.PhotoImage) and Image.fromarray(numpy.zeros((1, 1), "uint8")).size == (1, 1),
        bool(tkinter.Tcl().call("info", "patchlevel")),
    )
    return 0 if all(checks) else 7


def main(mode: str = "") -> int:
    if os.environ.get("JARVIS_INSTALLED") != "1":
        return 2
    if mode == "--self-test":
        return _self_test()
    if mode not in _COMMANDS:
        return 2
    from core.paths import get_data_dir, is_instance_initialized

    if mode == "--hidden":
        # Do not claim an empty profile at Windows sign-in before a possible import.
        from core.windows_install import migration_pending

        data = get_data_dir(auto_bootstrap=False)
        if migration_pending(data) or not is_instance_initialized(data):
            return 0
    else:
        from core.windows_install import maybe_migrate_portable

        source = os.environ.pop("JARVIS_MIGRATION_SOURCE", "") if mode == "--migrate-from" else None
        try:
            if not maybe_migrate_portable(source):
                return 0
        except (ValueError, OSError):
            return 10

    get_data_dir()  # Only now may auto-bootstrap populate an empty data directory.
    import jarvis_ctl

    return jarvis_ctl.main(_COMMANDS[mode])


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
