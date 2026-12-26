"""Session-only draft recovery and keyboard/mouse editing for the desktop composer."""
from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from pathlib import Path

from app.hud_widgets import _Tooltip, _draw_rounded_rect, hud_text


@dataclass(frozen=True)
class Draft:
    text: str
    files: tuple[tuple[Path, Path | None], ...]
    captions: tuple[tuple[Path, str], ...]

    @classmethod
    def capture(cls, hud, text, attachments):
        paths = tuple((p, hud._attachments.get(p)) for p in attachments)
        captions = tuple((p, hud._snap_ctx_map[p]) for p in attachments if p in hud._snap_ctx_map)
        return cls(text, paths, captions)


def restore(hud):
    """Only return the last turn for editing. Do not send or change a newer draft."""
    draft = getattr(hud, "_last_draft", None)
    entry = hud.input_text
    if not draft or hud._voice_ui.preview.active or hud._attachments:
        return
    if not hud._placeholder_active and entry.get("1.0", "end-1c"):
        entry.focus_set()
        return
    if any(not p.is_file() or (folder and not folder.is_dir()) for p, folder in draft.files):
        hud._add_bubble("error", hud_text("draft_missing", hud._ui_lang), hud._now_hm())
        return "break"
    hud._clear_placeholder()
    entry.edit_separator()
    entry.insert("1.0", draft.text)
    entry.mark_set("insert", "end-1c")
    entry.edit_separator()
    hud._attachments.update(draft.files)
    hud._snap_ctx_map.update(draft.captions)
    hud._render_attachments()
    hud._dismiss_startup_actions()
    entry.focus_set()
    return "break"


def _menu(hud):
    theme = hud.THEME
    return tk.Menu(hud.input_text, tearoff=False, bg=hud.INPUT_BG, fg=hud.FG,
                   activebackground=theme["pill_active"], activeforeground=theme["bright"],
                   font=("Microsoft YaHei UI", 10))


def _popup(menu, x, y):
    # tk_popup may return before a choice on some window systems.
    menu.bind("<Unmap>", lambda _event: menu.after_idle(menu.destroy))
    try:
        menu.tk_popup(x, y)
    except tk.TclError:
        menu.destroy()
        raise


def bind_editor(hud):
    entry = hud.input_text

    def edit_menu(event):
        if hud._voice_ui.preview.active:
            return "break"
        entry.focus_set()
        menu = _menu(hud)
        selected = bool(entry.tag_ranges("sel"))
        for key, action, shortcut in (
            ("undo", "Undo", "Ctrl+Z"), ("redo", "Redo", "Ctrl+Y"),
            ("cut", "Cut", "Ctrl+X"), ("copy", "Copy", "Ctrl+C"),
            ("paste", "Paste", "Ctrl+V"), ("select_all", "SelectAll", "Ctrl+A"),
        ):
            if key in ("cut", "select_all"):
                menu.add_separator()
            menu.add_command(label=hud_text("edit_" + key, hud._ui_lang), accelerator=shortcut,
                             state="disabled" if not selected and key in ("cut", "copy") else "normal",
                             command=lambda a=action: select_all(None) if a == "SelectAll" else
                             entry.event_generate("<<" + a + ">>"))
        menu.add_command(label=hud_text("restore_draft", hud._ui_lang), accelerator="↑",
                         state="normal" if getattr(hud, "_last_draft", None) and not hud._attachments and
                         (hud._placeholder_active or not entry.get("1.0", "end-1c")) else "disabled",
                         command=lambda: restore(hud))
        _popup(menu, event.x_root, event.y_root)
        return "break"

    def select_all(_event):
        entry.tag_add("sel", "1.0", "end-1c")
        entry.mark_set("insert", "end-1c")
        return "break"

    entry.bind("<Button-3>", edit_menu)
    entry.bind("<Control-a>", select_all)
    entry.bind("<Control-A>", select_all)
    entry.bind("<Control-y>", lambda _e: entry.event_generate("<<Redo>>") or "break")
    entry.bind("<Control-o>", lambda _e: hud.pick_files() or "break")
    entry.bind("<Up>", lambda event: restore(hud) if not (event.state & 0xD) else None)
    entry.bind("<Control-Return>", hud._on_return_key)
    entry.bind("<Alt-Return>", lambda _e: supplement(hud))
    entry.bind("<KP_Enter>", hud._on_return_key)
    entry.bind("<Shift-KP_Enter>", hud._on_shift_return)


def supplement(hud):
    target = getattr(hud, "_reply_stream", None)
    if target is not None:
        hud._submit_from_input(supplement=target)
    return "break"


def _changes_scope(target, draft):
    from app.orchestrator_helpers import ProjectSelectionError, project_scope_for_turn
    from app.router import access_reference, parse_new_topic_intent, switch_clauses
    from core.triage_guard import extract_trusted_header

    header = extract_trusted_header(draft.text)
    if any(project for _, project in draft.files) or parse_new_topic_intent(header)[0] or access_reference(switch_clauses(header)[0]):
        return True
    roots = getattr(getattr(target.updates, "channel", None), "active_project_dirs", None)
    current = list(roots) if isinstance(roots, (tuple, list)) else []
    try:
        return project_scope_for_turn(draft.text, (), current) != current
    except ProjectSelectionError:
        return True


def offer_input(hud, target, draft):
    from app.turn_updates import Addition

    en = hud._ui_lang == "en"
    message = ""
    if _changes_scope(target, draft):
        message = "Send workspace, model or topic changes separately." if en else "切换工作目录、模型或话题请单独发送。"
    else:
        files = tuple(p for p, _ in draft.files)
        text = "\n".join([*(hint for _, hint in draft.captions), draft.text]).strip()
        label = "\n".join(filter(None, (draft.text, " ".join(f"[{p.name}]" for p in files))))
        if target is hud._reply_stream and target.updates.offer(Addition(text, files, label)):
            for p in files:
                hud._snap_ctx_map.pop(p, None)
            hud._last_draft = draft
            streams = hud._pending_streams
            before = streams[1].question if len(streams) > 1 else None
            note = "Added to current task" if en else "补充到当前任务"
            hud._add_bubble("user", label, f"{hud._now_hm()} · {note}", before=before)
            return True
        message = ("Can't add to that task. Your input is still here." if en
                   else "这次没能追加，输入和附件已保留。")
    hud._add_bubble("error", message, hud._now_hm())
    return False


def render_attachments(hud):
    """Keep all attachments visible or reachable, including on a narrow dock."""
    bar = hud.attach_bar
    for child in bar.winfo_children():
        child.destroy()
    if not hud._attachments:
        bar.pack_forget()
        return
    bar.pack(fill="x", before=hud.dock_canvas, pady=(0, 6), padx=8)
    theme = hud.THEME
    files = list(hud._attachments)
    opts = dict(bg=theme["pill_active"], fg=theme["bright"], activebackground=theme["pill_hover"],
                activeforeground=theme["bright"], bd=0, relief="flat", font=("Microsoft YaHei UI", 9),
                padx=8, pady=5, cursor="hand2")
    def manage():
        menu = _menu(hud)
        menu.add_command(label=hud_text("remove_attachment", hud._ui_lang), state="disabled")
        menu.add_separator()
        for path in files:
            menu.add_command(label=path.name, command=lambda p=path: hud._remove_attachment(p))
        menu.update_idletasks()
        _popup(menu, overflow.winfo_rootx(), overflow.winfo_rooty() - menu.winfo_reqheight())

    overflow_text = hud_text("all_attachments", hud._ui_lang, count=len(files))
    font = opts["font"]
    def measure(text):
        return int(bar.tk.call("font", "measure", font, text))

    reserve = measure(overflow_text) + 38
    height = max(34, int(bar.tk.call("font", "metrics", font, "-linespace")) + 12)
    close_w = max(28, height - 4)
    available = hud._dock_width - 16
    for i, path in enumerate(files):
        name = path.name if len(path.name) <= 19 else path.name[:10] + "…" + path.name[-7:]
        width = measure(name) + close_w + 22
        if width + (reserve if i + 1 < len(files) else 0) > available:
            overflow = tk.Button(bar, text=overflow_text, command=manage, **opts)
            overflow.pack(side="left")
            break
        chip = tk.Canvas(bar, width=width, height=height, bg=bar.cget("bg"), highlightthickness=0, bd=0)
        chip.pack(side="left", padx=(0, 6))
        _draw_rounded_rect(chip, 1, 1, width - 1, height - 1, r=height // 2, fill=theme["pill_active"],
                           outline=theme["mid"], width=1)
        chip.create_text(12, height // 2, anchor="w", text=name, fill=theme["bright"], font=font)
        close = tk.Button(chip, text="×", command=lambda p=path: hud._remove_attachment(p), **opts)
        chip.create_window(width - close_w // 2 - 7, height // 2, window=close, width=close_w, height=height - 8)
        _Tooltip(chip, path.name, theme=lambda: hud.THEME)
        _Tooltip(close, hud_text("remove_file", hud._ui_lang, name=path.name), theme=lambda: hud.THEME)
        available -= width + 6
