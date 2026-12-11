"""Diagnostics that work in the windowed Python executable."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import sys
from threading import Lock

from core.paths import ROOT_DIR, get_data_dir, get_logs_dir

_LOG = logging.getLogger(__name__)
_LOCK = Lock()


def ensure_console_streams() -> None:
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def tray_logger() -> logging.Logger:
    with _LOCK:
        if not _LOG.handlers:
            base = get_data_dir(auto_bootstrap=False)
            path = get_logs_dir(base if base != ROOT_DIR else base / "instance") / "hud_tray.log"
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(path, maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
            except OSError:
                handler = logging.NullHandler()
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))
            _LOG.addHandler(handler)
            _LOG.setLevel(logging.INFO)
            _LOG.propagate = False
    return _LOG
