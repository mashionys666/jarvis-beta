"""Offline portable upgrade UI. Run only with the bundled interpreter and signed source."""
from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Queue
import sys
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from core.paths import ROOT_DIR, require_plain_path
from core.release_integrity import MANIFEST_FILENAME, verify_release_manifest
from core.windows_install import _find_portable_roots
from jarvis_ctl import _hud_instance_exists
from launchers.update_wizard import transition


def candidates() -> list[Path]:
    here = Path(os.environ.get("JARVIS_UPGRADE_LOCATION", ROOT_DIR))
    if (here / "jarvis_ctl.py").is_file() and here != ROOT_DIR:
        return [here]
    return _find_portable_roots(Path.home(), ROOT_DIR)


def connection_tip(target: Path) -> str:
    """Local indicators only. Do not pair, initiate a connection or change trust."""
    from core.peer_settings import get_relay_settings
    from core import secure_relay
    try:
        data = require_plain_path(target / "instance")
        relay, enabled = get_relay_settings(data, env_path=data / ".env")
        if relay and not secure_relay.trusted_bootstrap(relay) and not secure_relay.pinned_key(relay, data):
            return "旧中继还未验证。请在「身份与互联」核对公钥，再检查微信接收设置。"
        if relay and not enabled:
            return "管家组配对与个人微信分开设置。需要微信转发时，请在「身份与互联」开启微信桥接。"
    except (OSError, RuntimeError, ValueError):
        return "无法核对互联配置。请打开总览检查微信渠道。"
    return ""


def show(version: str) -> None:
    window = tk.Tk()
    window.title("Jarvis  ·  升级与恢复")
    window.resizable(False, False)
    window.iconbitmap(str(ROOT_DIR / "app/jarvis.ico"))
    box = ttk.Frame(window, padding=26)
    box.grid()
    ttk.Label(box, text=f"将原来的 Jarvis 升级到 {version}", font=("Microsoft YaHei UI", 15, "bold")
              ).grid(row=0, columnspan=3, sticky="w")
    ttk.Label(box, text="先退出托盘里的 Jarvis 并关闭总览。升级前自动备份程序，保留个人资料和设置。"
              ).grid(row=1, columnspan=3, pady=(8, 22), sticky="w")
    roots = candidates()
    target = tk.StringVar(value=str(roots[0]) if len(roots) == 1 else "")
    path = ttk.Combobox(box, textvariable=target, width=52, values=[str(p) for p in roots], state="readonly")
    path.grid(row=2, columnspan=2, sticky="ew", padx=(0, 10))
    status = tk.StringVar(value="请确认这是平时使用的目录。" if target.get() else "请选择包含 jarvis_ctl.py 的旧版文件夹。")
    ttk.Label(box, textvariable=status, wraplength=485).grid(row=3, columnspan=3, pady=18, sticky="w")
    bar = ttk.Progressbar(box, mode="indeterminate")
    bar.grid(row=4, columnspan=3, sticky="ew", pady=(0, 18))
    results = Queue()

    def browse():
        folder = filedialog.askdirectory(parent=window, title="选择原 Jarvis 文件夹", mustexist=True)
        if folder:
            target.set(str(Path(folder)))

    def run(folder, rollback):
        try:
            result = transition(ROOT_DIR, folder, rollback=rollback, hud_running=_hud_instance_exists)
        except (OSError, RuntimeError, ValueError) as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception:
            result = {"ok": False, "error": "操作未正常结束，请保留原目录和备份，检查后再试。"}
        results.put(result)

    def poll(folder, rollback):
        if results.empty():
            window.after(100, poll, folder, rollback)
            return
        result = results.get()
        bar.stop()
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        for control in controls:
            control.state(["!disabled"])
        if not result["ok"]:
            status.set(result.get("error") or "操作未完成，请保留原目录。")
            return
        text = "已回退。请从原目录启动。" if rollback else "升级完成。请用原来的快捷方式启动。"
        tip = "" if rollback else connection_tip(folder)
        messagebox.showinfo("Jarvis", text + ("\n\n" + tip if tip else ""), parent=window)
        window.destroy()

    def start(rollback):
        if not target.get():
            browse()
        if not target.get():
            return
        folder = Path(target.get())
        if rollback and not messagebox.askokcancel("恢复程序", f"确认回退上次更新？\n{folder}", parent=window):
            return
        for control in controls:
            control.state(["disabled"])
        window.protocol("WM_DELETE_WINDOW", lambda: None)
        status.set("正在核对备份并恢复…" if rollback else "正在验证签名、检查定制并升级…")
        bar.start(15)
        Thread(target=run, args=(folder, rollback), daemon=True).start()
        window.after(100, poll, folder, rollback)

    choose = ttk.Button(box, text="选择目录", command=browse)
    choose.grid(row=2, column=2)
    restore = ttk.Button(box, text="回退上次更新", command=lambda: start(True))
    restore.grid(row=5, column=0, sticky="w")
    update = ttk.Button(box, text="一键升级", command=lambda: start(False))
    update.grid(row=5, column=2, sticky="e")
    controls = (path, choose, restore, update)
    window.mainloop()


def main():
    if not verify_release_manifest(ROOT_DIR)["intact"]:
        return 2
    version = json.loads((ROOT_DIR / MANIFEST_FILENAME).read_bytes())["version"]
    if sys.argv[1:] == ["--self-test"]:
        root = tk.Tk()
        root.withdraw()
        root.iconbitmap(str(ROOT_DIR / "app/jarvis.ico"))
        root.destroy()
    else:
        show(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
