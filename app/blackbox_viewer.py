"""Local-only event browser shared by the HUD, tray and authenticated cockpit."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import font
from pathlib import Path
from tkinter import ttk

from app.blackbox_reader import Event, Snapshot, read_snapshot
from app.hud_controls import light_rail

FONT = "Microsoft YaHei UI"
PAGE = 8_192


def _load(folder: Path, out: queue.SimpleQueue) -> None:
    # This thread must never hold a reference to the Tk interpreter.
    try:
        out.put(read_snapshot(folder))
    except (OSError, ValueError, RuntimeError):
        out.put(Snapshot(skipped=1))


def show_blackbox(root: tk.Tk, folder: Path, theme: dict, language: str):
    win = root.children.get("blackbox")
    if win and (win.theme, win.folder, win.language) != (theme, folder, language):
        win.destroy()
        win = None
    if not win:
        win = BlackboxViewer(root, folder, theme, language)
    win.deiconify()
    win.lift()
    win.find()
    win.refresh()
    return win


class BlackboxViewer(tk.Toplevel):
    """One independent, modeless window. Keep no cached content after closing."""

    def __init__(self, root, folder: Path, theme: dict, language: str):
        super().__init__(root, name="blackbox", bg=theme["DOCK"])
        self.withdraw()
        self.theme, self.language, self.folder = theme.copy(), language, folder
        self.snapshot = Snapshot()
        self.current: Event | None = None
        self.matches: list[Event] = []
        self.day = ""
        self.query = tk.StringVar(self)
        self._poll = self._filter = None
        self.title(self.tr("黑匣子", "Blackbox") + "   ·   Jarvis")
        scale = self.winfo_fpixels("1i") / 96
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(round(1020 * scale), sw - 32), min(round(650 * scale), sh - 96)
        self.minsize(min(w, round(700 * scale)), min(h, round(380 * scale)))
        self.geometry(f"{w}x{h}+{(sw-w)//2}+{(sh-h)//2}")
        self._build()
        self._trace = self.query.trace_add("write", self._debounce)
        self.bind("<Control-f>", self.find)
        self.bind("<Control-F>", self.find)
        self.bind("<F5>", self.refresh)
        self.bind("<Escape>", lambda _: self.destroy())
        # Stay above the always-on-top HUD only while actively reading.
        self.bind("<FocusIn>", lambda e: e.widget is self and self.attributes("-topmost", True))
        self.bind("<FocusOut>", lambda e: e.widget is self and self.attributes("-topmost", False))

    def tr(self, zh, en):
        return en if self.language == "en" else zh

    def _build(self):
        t = self.theme
        bar = tk.Frame(self, bg=t["DOCK"])
        bar.pack(fill="x", padx=20, pady=16)
        tk.Label(bar, text=self.tr("黑匣子", "Blackbox"), fg=t["FG"], bg=t["DOCK"],
                 font=(FONT, 16, "bold")).pack(side="left", padx=(0, 10))
        tk.Label(bar, text=self.tr("本机只读", "Local · Read only"), fg=t["primary"],
                 bg=t["DOCK"], font=(FONT, 9)).pack(side="left", padx=(0, 20))
        opts = dict(font=(FONT, 10), fg=t["FG_SOFT"], bg=t["BTN"], activebackground=t["pill_hover"],
                    activeforeground=t["FG"], relief="flat", bd=0, padx=11, pady=6, cursor="hand2")
        self.reload = tk.Button(bar, text=self.tr("刷新  F5", "Refresh  F5"), command=self.refresh, **opts)
        self.reload.pack(side="right", padx=(14, 0))
        field = tk.Frame(bar, bg=t["INPUT"], highlightthickness=1,
                         highlightbackground=t["dim"], highlightcolor=t["primary"])
        field.pack(fill="x", expand=True)
        tk.Label(field, text=self.tr("搜索  Ctrl+F", "Find  Ctrl+F"), fg=t["MUTED"], bg=t["INPUT"],
                 font=(FONT, 9)).pack(side="left", padx=10)
        tk.Button(field, text="×", command=lambda: self.query.set(""),
                  **{**opts, "bg": t["INPUT"], "pady": 4}).pack(side="right")
        self.entry = tk.Entry(field, textvariable=self.query, font=(FONT, 11), width=4,
                              fg=t["FG"], bg=t["INPUT"], insertbackground=t["primary"], relief="flat")
        self.entry.pack(fill="x", expand=True, pady=6)
        self.entry.bind("<Return>", self._jump_to_list)
        line = tk.Canvas(self, height=2, bg=t["DOCK"], highlightthickness=0)
        line.pack(fill="x")

        def redraw(event):
            line.delete("rail")
            light_rail(line, t, event.width, 0, 0, "rail", active=True)

        line.bind("<Configure>", redraw)
        area = tk.Frame(self, bg=t["dim"])
        area.pack(fill="both", expand=True)
        area.columnconfigure(0, weight=35, uniform="pane")
        area.columnconfigure(1, weight=65, uniform="pane")
        area.rowconfigure(0, weight=1)
        left = tk.Frame(area, bg=t["DOCK"])
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        right = tk.Frame(area, bg=t["bubble_bg"])
        right.grid(row=0, column=1, sticky="nsew")
        self.dates = tk.Menubutton(left, anchor="w", indicatoron=True, direction="below", **opts)
        self.menu = tk.Menu(self.dates, tearoff=False, font=(FONT, 10), bg=t["INPUT"], fg=t["FG"],
                            activebackground=t["SELECT"], activeforeground=t["FG"])
        self.dates.configure(menu=self.menu)
        self.dates.pack(fill="x", padx=14, pady=14)
        self.count = tk.Label(left, text=self.tr("读取中…", "Loading…"), fg=t["MUTED"],
                              bg=t["DOCK"], anchor="w", font=(FONT, 9))
        self.count.pack(side="bottom", fill="x", padx=14, pady=10)
        list_frame = tk.Frame(left, bg=t["DOCK"])
        list_frame.pack(fill="both", expand=True, padx=(12, 4))
        self.row_font = font.Font(self, family=FONT, size=10)
        self.rows = tk.Listbox(list_frame, font=self.row_font, fg=t["FG_SOFT"], bg=t["DOCK"], width=1, height=1,
                               selectbackground=t["SELECT"], selectforeground=t["FG"], selectborderwidth=5,
                               exportselection=False, relief="flat", bd=0, activestyle="none",
                               highlightthickness=1, highlightbackground=t["DOCK"], highlightcolor=t["dim"])
        self._scroll(list_frame, self.rows)
        self.rows.bind("<<ListboxSelect>>", self._select)
        self.rows.bind("<Configure>", self._fit_rows)
        footer = tk.Frame(right, bg=t["bubble_bg"])
        footer.pack(side="bottom", fill="x", padx=16, pady=12)
        self.copy_btn = tk.Button(footer, command=self.copy, state="disabled", **opts)
        self.copy_btn.pack(side="right")
        self.technical = tk.Button(footer, command=self._toggle_technical, **opts)
        self.prev = tk.Button(footer, text="‹", command=lambda: self._render(self.page - 1), **opts)
        self.page_tag = tk.Label(footer, fg=t["MUTED"], bg=t["bubble_bg"], font=(FONT, 9))
        self.next = tk.Button(footer, text="›", command=lambda: self._render(self.page + 1), **opts)
        self.note = tk.Label(footer, fg=t["danger"], bg=t["bubble_bg"], font=(FONT, 9))
        self.note.pack(side="right", padx=8)
        self.detail = tk.Text(right, font=(FONT, 11), wrap="char", bg=t["bubble_bg"], fg=t["FG"],
                              padx=22, pady=18, spacing2=4, spacing3=4, width=1, height=1, relief="flat",
                              bd=0, selectbackground=t["SELECT"], selectforeground=t["FG"], state="disabled")
        self._scroll(right, self.detail)
        self.detail.tag_configure("title", font=(FONT, 14, "bold"), foreground=t["FG"], spacing3=12)
        self.detail.tag_configure("meta", font=(FONT, 9), foreground=t["MUTED"])
        self.detail.tag_configure("caption", font=(FONT, 10, "bold"), foreground=t["primary"], spacing1=10)
        self.detail.tag_configure("hit", background=t["send_bg"], foreground=t["send_text"])
        self.detail.tag_raise("sel")
        self.copy_btn.configure(text=self.tr("复制记录", "Copy event"))
        self.dates.configure(text=self.tr("全部日期", "All dates"))

    @staticmethod
    def _scroll(frame, widget):
        bar = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
        def update(start, end):
            if float(start) <= 0 and float(end) >= 1:
                bar.pack_forget()
            elif not bar.winfo_manager():
                bar.pack(side="right", fill="y", before=widget)
            bar.set(start, end)
        widget.configure(yscrollcommand=update)
        widget.pack(fill="both", expand=True)

    def find(self, _event=None):
        self.entry.focus_set()
        self.entry.selection_range(0, "end")
        return "break"

    def _jump_to_list(self, _event):
        self._apply()
        self.rows.focus_set()

    def refresh(self, _event=None):
        if self._poll:
            return
        self.reload.configure(state="disabled")
        ready = queue.SimpleQueue()
        threading.Thread(target=_load, args=(self.folder, ready), daemon=True, name="BlackboxRead").start()

        def poll():
            try:
                self.snapshot = ready.get_nowait()
            except queue.Empty:
                self._poll = self.after(35, poll)
                return
            self._poll = None
            self.reload.configure(state="normal")
            self.menu.delete(0, "end")
            for day in ("", *self.snapshot.days):
                self.menu.add_command(label=day or self.tr("全部日期", "All dates"),
                                      command=lambda selected=day: self._choose(selected))
            self._choose(self.day if self.day in self.snapshot.days else "")

        self._poll = self.after(15, poll)

    def _choose(self, day):
        self.day = day
        self.dates.configure(text=day or self.tr("全部日期", "All dates"))
        self._apply()

    def _debounce(self, *_):
        if self._filter:
            self.after_cancel(self._filter)
        self._filter = self.after(130, self._apply)

    def _apply(self):
        if self._filter:
            self.after_cancel(self._filter)
            self._filter = None
        self.matches = self.snapshot.search(self.day, self.query.get())
        self._fit_rows()
        n, size = len(self.matches), self.snapshot.size / 1024
        self.count.configure(text=self.tr(f"{n} 条记录   ·   日志总计", f"{n} events   ·   Total") + f" {size:,.1f} KB")
        self.note.configure(text=self.tr("部分日志无法读取", "Some logs unavailable") if self.snapshot.skipped else "")
        self._select()

    def _fit_rows(self, event=None):
        # Approximate glyph widths once per character to avoid a Tcl roundtrip per row.
        if event and self.rows.size() != len(self.matches):
            return
        index = (self.rows.curselection() or (0,))[0] if event else 0
        top = self.rows.nearest(0) if event and self.rows.size() else 0
        width = max(100, self.rows.winfo_width() - 16)
        sizes = {}
        ellipsis = self.row_font.measure("…")
        def label(record):
            line = record.label(not self.day)
            if len(line) <= 30 and len(self.matches) < 64 and self.row_font.measure(line) <= width:
                return line
            left = width - ellipsis
            for i, ch in enumerate(line):
                if ch not in sizes:
                    sizes[ch] = self.row_font.measure(ch)
                left -= sizes[ch]
                if left < 0:
                    return line[:i] + "…"
            return line
        self.rows.delete(0, "end")
        if self.matches:
            self.rows.insert("end", *(label(record) for record in self.matches))
            self.rows.selection_set(index)
            self.rows.activate(index)
            self.rows.yview(top)

    def _select(self, _event=None):
        picks = self.rows.curselection()
        self.current = self.matches[picks[0]] if picks else None
        self.show_details = bool(self.query.get().strip())
        self._render()

    def _toggle_technical(self):
        self.show_details = not self.show_details
        self._render()

    def _render(self, page: int | None = None):
        view, event = self.detail, self.current
        self.copy_btn.configure(text=self.tr("复制记录", "Copy event"), state="normal" if event else "disabled")
        view.configure(state="normal")
        view.delete("1.0", "end")
        for widget in (self.prev, self.page_tag, self.next, self.technical):
            widget.pack_forget()
        if not event:
            msg = (self.tr("没有匹配记录，试试其他日期或关键词。", "No results. Try another date or keyword.")
                   if self.snapshot.events else self.tr("暂时没有可查看的记录。", "No events to display yet."))
            view.insert("end", msg, "meta")
        elif len(event.title) + len(event.body) > PAGE:
            raw = event.plain_text()
            pages = (len(raw) + PAGE - 1) // PAGE
            if page is None:
                page = raw.casefold().find(self.query.get().strip().casefold()) // PAGE
            self.page = max(0, min(page, pages - 1))
            self.page_tag.configure(text=f"{self.page + 1} / {pages}")
            self.prev.configure(state="normal" if self.page else "disabled")
            self.next.configure(state="normal" if self.page < pages - 1 else "disabled")
            for widget in (self.prev, self.page_tag, self.next):
                widget.pack(side="left")
            view.insert("end", raw[self.page * PAGE:(self.page + 1) * PAGE])
        else:
            view.insert("end", f"{event.day}    {event.stamp}\n", "meta")
            view.insert("end", (event.title or self.tr("文件说明", "File notes")) + "\n", "title")
            if turn := event.transcript():
                if timing := event.timing(self.language == "en"):
                    view.insert("end", timing + "\n", "meta")
                if turn[2]:
                    self.technical.configure(text=self.tr("收起详情", "Hide details") if self.show_details
                                             else self.tr("技术详情", "Details"))
                    self.technical.pack(side="left")
                for label, body, style in [(self.tr("你", "You"), turn[0], ""),
                                           (self.tr("回复", "Response"), turn[1], ""),
                                           (self.tr("处理记录", "Execution"), turn[2] if self.show_details else "", "meta")]:
                    if body:
                        view.insert("end", label + "\n", "caption")
                        view.insert("end", body + "\n", style)
            else:
                view.insert("end", event.body)
        view.configure(state="disabled")
        view.yview_moveto(0)
        if event and (needle := self.query.get().strip()):
            start = "1.0"
            chars = tk.IntVar(self)
            for _ in range(100):
                pos = view.search(needle, start, stopindex="end", nocase=True, exact=True, count=chars)
                if not pos or not chars.get():
                    break
                start = f"{pos}+{chars.get()}c"
                view.tag_add("hit", pos, start)
            if view.tag_ranges("hit") and not view.bbox("hit.first"):
                # Avoid Tcl's full-width scroll calculation on a long unbroken log line.
                view.yview("hit.first")

    def copy(self):
        if self.current:
            try:
                self.clipboard_clear()
                self.clipboard_append(self.current.plain_text())
                self.copy_btn.configure(text=self.tr("已复制", "Copied"))
            except tk.TclError:
                self.copy_btn.configure(text=self.tr("复制失败，重试", "Retry copy"))

    def destroy(self):
        for job in (self._filter, self._poll):
            if job:
                self.after_cancel(job)
        self.query.trace_remove("write", self._trace)
        self.query.set("")
        self.matches.clear()
        self.snapshot, self.current = Snapshot(), None
        super().destroy()
