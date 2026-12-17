"""Run from a separate, trusted portable release even if the old installation cannot start."""
from __future__ import annotations

import io
import queue
import threading
import zipfile
from pathlib import Path

from core import updater
from core.paths import JARVIS_CTL, ROOT_DIR, require_plain_path
from core.release_integrity import RELEASE_FILES, iter_managed_engine_files


def transition(source, target, *, rollback, hud_running):
    source, target = require_plain_path(source), require_plain_path(target)
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("请在旧目录之外单独解压新版，再选择旧版目录。")
    if updater.verify_release_manifest(source)["status"] != "official_intact":
        raise ValueError("升级助手所在包未通过官方签名和文件校验，请重新获取完整发行包。")
    if hud_running():
        raise ValueError("请先从托盘退出 Jarvis，关闭总览后再试。")
    if rollback:
        return updater.rollback_update(target)
    if not (target / JARVIS_CTL).is_file():
        raise ValueError("请选择含 jarvis_ctl.py 的旧版根目录。")
    # The operator selects only the target. No old executable or profile is packaged.
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for rel, file in iter_managed_engine_files(source):
            archive.write(file, rel)
        for rel in RELEASE_FILES:
            if (source / rel).is_file():
                archive.write(source / rel, rel)
    return updater.apply_update(target, archive_bytes=raw.getvalue(), restart_hud=False,
                                require_signed=True, protect_custom=True)


def show(hud_running) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("Jarvis · 升级与恢复")
    window.resizable(False, False)
    panel = ttk.Frame(window, padding=24)
    panel.pack()
    ttk.Label(panel, text="保留原来的 Jarvis", font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
    ttk.Label(panel, text="先从托盘退出 Jarvis 并关闭总览，再选择旧版目录。\n"
                          "只替换程序文件。回退会保留升级后新增的个人资料。").pack(anchor="w", pady=12)
    status = tk.StringVar(master=window, value="更新后仍从原来的快捷方式启动。请保留此发行包以便恢复。")
    ttk.Label(panel, textvariable=status, wraplength=430).pack(anchor="w", pady=(0, 14))
    buttons = ttk.Frame(panel)
    buttons.pack(fill="x")
    result = queue.Queue()

    def poll():
        try:
            outcome = result.get_nowait()
        except queue.Empty:
            window.after(120, poll)
            return
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        for button in buttons.winfo_children():
            button.state(["!disabled"])
        if outcome["ok"]:
            text = outcome.get("message") or "升级完成。请从旧版目录或原来的快捷方式启动 Jarvis。"
            status.set(text)
            messagebox.showinfo("Jarvis", text, parent=window)
            window.destroy()
        else:
            status.set("操作未完成，请检查提示。")
            messagebox.showerror("Jarvis", outcome["error"], parent=window)

    def start(rollback):
        folder = filedialog.askdirectory(parent=window, title="选择原来的 Jarvis 目录", mustexist=True)
        if not folder:
            return
        action = "恢复上次更新前的程序" if rollback else "用此发行包更新程序"
        if not messagebox.askokcancel("确认操作", f"{action}？\n\n{folder}\n\n个人数据保留在原处。",
                                     parent=window, default=messagebox.CANCEL):
            return
        for button in buttons.winfo_children():
            button.state(["disabled"])
        status.set("正在核对文件并恢复…" if rollback else "正在核对签名、检查本地修改并备份…")
        window.protocol("WM_DELETE_WINDOW", lambda: None)

        def run():
            try:
                result.put(transition(ROOT_DIR, Path(folder), rollback=rollback, hud_running=hud_running))
            except Exception as exc:
                result.put(dict(ok=False, error=str(exc)))

        threading.Thread(target=run, name="JarvisOfflineUpdate").start()
        window.after(120, poll)

    ttk.Button(buttons, text="选择旧版并升级", command=lambda: start(False)).pack(side="left")
    ttk.Button(buttons, text="回退上一次更新", command=lambda: start(True)).pack(side="right")
    # Another Tk interpreter may still own a tray window. Wait only for this wizard.
    window.wait_window(window)
    return 0
