"""Compact, keyboard-accessible annotation and output actions for the frozen snip."""

from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageTk

# The two output actions never submit a chat message.
LABELS = {
    "rect": ("矩形", "Box", "R"),
    "arrow": ("箭头", "Arrow", "A"),
    "pen": ("画笔", "Pen", "P"),
    "undo": ("撤销", "Undo", "Ctrl+Z"),
    "save": ("另存为", "Save as", "Ctrl+S"),
    "cancel": ("取消", "Cancel", "Esc"),
    "attach": ("附到对话", "Attach", "Ctrl+Enter"),
    "copy": ("复制", "Copy", "Ctrl+C"),
}

FEEDBACK = {
    "attach": ("放入输入框，不会自动发送", "Add to chat without sending"),
    "copy": ("只复制到剪贴板", "Copy to clipboard only"),
    "copy_error": ("复制失败，请重试或另存为。", "Copy failed. Retry or save as a file."),
    "save_error": ("保存失败，选区已保留。", "Save failed. Your selection is still here."),
    "attach_error": ("添加附件失败，请重试或另存为。", "Could not attach. Retry or save as a file."),
}


def _glyph(key, size, color, master):
    """Small monochrome strokes, independent of emoji/symbol font availability."""
    with Image.new("RGBA", (60, 60)) as source:
        draw = ImageDraw.Draw(source)

        def line(*points):
            draw.line(points, fill=color, width=5, joint="curve")

        if key == "rect":
            draw.rounded_rectangle((6, 10, 54, 50), radius=5, outline=color, width=5)
        elif key == "arrow":
            line(8, 52, 50, 10)
            line(21, 10, 50, 10, 50, 39)
        elif key == "pen":
            line(7, 53, 10, 39, 42, 7, 53, 18, 21, 50, 7, 53)
            line(35, 14, 46, 25)
        elif key == "undo":
            line(24, 6, 7, 22, 24, 38)
            line(8, 22, 38, 22)
            draw.arc((22, 20, 54, 53), -90, 90, fill=color, width=5)
            line(38, 51, 15, 51)
        elif key == "save":
            line(30, 5, 30, 37)
            line(15, 23, 30, 38, 45, 23)
            line(7, 39, 7, 52, 53, 52, 53, 39)
        elif key == "cancel":
            line(12, 12, 48, 48)
            line(48, 12, 12, 48)
        elif key == "attach":
            line(8, 9, 52, 9, 52, 42, 28, 42, 14, 53, 14, 42, 8, 42, 8, 9)
            line(20, 25, 40, 25)
            line(30, 15, 30, 35)
        elif key == "copy":
            draw.rounded_rectangle((19, 19, 53, 53), radius=5, outline=color, width=5)
            line(10, 39, 7, 39, 7, 7, 39, 7, 39, 10)
        with source.resize((size, size), Image.Resampling.LANCZOS) as icon:
            return ImageTk.PhotoImage(icon, master=master)


class SnipToolbar:
    def __init__(self, canvas, hud, default, commands):
        from app.hud_theme import HUD_THEMES

        self.canvas = canvas
        self.lang = int(getattr(hud, "_ui_lang", "") == "en")
        self.theme = t = {**HUD_THEMES["standard"], **getattr(hud, "THEME", {})}
        self.frame = tk.Frame(canvas, bg=t["DOCK"], highlightthickness=1, highlightbackground=t["bubble_bd"])
        self.default = default
        self.buttons = {}
        self._icons = {}
        self._geometry = None
        self._selected = self._hover = None
        self._hint_job = None
        self._hint = None
        for key, labels in LABELS.items():
            button = self.buttons[key] = tk.Button(
                self.frame, text=labels[self.lang], compound="left", anchor="center", command=commands[key],
                bd=0, relief="flat", overrelief="flat", takefocus=True, cursor="hand2",
                highlightcolor=t["primary"], highlightthickness=1, disabledforeground=t["MUTED"],
            )
            button.bind("<Enter>", lambda e, k=key: self._enter(k))
            button.bind("<Leave>", lambda e: self._leave())
            button.bind("<FocusIn>", lambda e, k=key: self._enter(k))
            button.bind("<FocusOut>", lambda e: self._leave())
            button.bind("<Return>", lambda e, b=button: self._invoke(b))
            button.bind("<Control-Return>", lambda e: self._invoke(self.buttons["attach"]))

    @staticmethod
    def _invoke(button):
        button.invoke()
        return "break"

    def _enter(self, key):
        self._hover = key
        self._paint()
        label = FEEDBACK.get(key, LABELS[key])[self.lang]
        shortcut = LABELS[key][2] + ("  /  Enter" if key == self.default else "")
        self.show_hint(f"{label}    {shortcut}", delay=330)

    def _leave(self):
        self._hover = None
        self._paint()
        self.clear_hint()

    def clear_hint(self):
        if self._hint_job:
            self.canvas.after_cancel(self._hint_job)
            self._hint_job = None
        if self._hint:
            self.canvas.delete(self._hint)
            self._hint = None

    def show_hint(self, message, *, delay=0):
        self.clear_hint()
        if delay:
            self._hint_job = self.canvas.after(delay, lambda: self.show_hint(message))
            return
        x, y, w, h, monitor = self._placement
        mx, my, right, bottom = monitor
        t = self.theme
        # A single reusable label avoids creating extra top-level windows.
        if not hasattr(self, "_caption"):
            self._caption = tk.Label(self.canvas, bg=t["tooltip_bg"], fg=t["tooltip_fg"],
                                     highlightthickness=1, highlightbackground=t["tooltip_border"])
        self._caption.configure(text=message, font=self.font, padx=8, pady=4, wraplength=max(60, right - mx - 36))
        width, height = self._caption.winfo_reqwidth(), self._caption.winfo_reqheight()
        center = x + w // 2
        if self._hover:
            button = self.buttons[self._hover]
            center = x + button.winfo_x() + button.winfo_width() // 2
        left = max(mx + 6, min(center - width // 2, right - width - 6))
        top = y + h + 5 if y + h + height + 10 <= bottom else max(my + 4, y - height - 5)
        self._hint = self.canvas.create_window(left, top, window=self._caption, anchor="nw")
        self._hint_job = self.canvas.after(3200, self.clear_hint)

    def report(self, error):
        self.show_hint(FEEDBACK[error][self.lang])

    def _paint(self):
        t = self.theme
        for key, button in self.buttons.items():
            primary = key == self.default
            normal = t["send_bg"] if primary else t["SELECT"] if key == self._selected else t["DOCK"]
            hover = t["send_hover"] if primary else t["pill_hover"]
            fg = t["send_text"] if primary else t["FG"]
            bg = hover if self._hover == key and button["state"] != "disabled" else normal
            button.configure(bg=bg, fg=fg, activebackground=hover, activeforeground=fg, highlightbackground=bg)

    def refresh(self, tool, can_undo):
        self._selected = tool
        # Tk dithers a disabled PhotoImage on Windows; keep the label only.
        self.buttons["undo"].configure(state="normal" if can_undo else "disabled", takefocus=can_undo,
                                       image=self._icons.get("undo", "") if can_undo else "")
        self._paint()

    def layout(self, monitor, dpi):
        """Use physical pixels on the active monitor; fold tools into rows before shrinking."""
        width = monitor[2] - monitor[0] - 12
        height = monitor[3] - monitor[1] - 12
        if self._geometry == (width, height, dpi):
            return self._size
        self._geometry = width, height, dpi
        scale = min(3.0, max(1.0, dpi / 96))
        self.font = tkfont.Font(root=self.frame, family="Segoe UI" if self.lang else "Microsoft YaHei UI",
                                size=-round(14 * scale))
        margin, gap, icon = round(5 * scale), round(2 * scale), round(17 * scale)
        hit = round(40 * scale)
        keys = list(self.buttons)
        text = {k: self.font.measure(v[self.lang]) for k, v in LABELS.items()}
        for columns, icons in ((8, True), (4, True), (4, False), (2, False), (1, False)):
            pad = icon + round(23 * scale) if icons else round(15 * scale)
            size = {k: max(hit, length + pad) for k, length in text.items()}
            rows = [keys[i:i + columns] for i in range(0, len(keys), columns)]
            widest = max(sum(size[k] for k in row) + gap * (len(row) - 1) for row in rows)
            if widest + 2 * margin <= width:
                break
        content = min(width - margin * 2, widest)
        row_height = min(hit, (height - 2 * margin + gap) // len(rows) - gap)
        for r, row in enumerate(rows):
            spare = content - sum(size[k] for k in row) - gap * (len(row) - 1)
            x = margin
            for c, key in enumerate(row):
                color = self.theme["send_text" if key == self.default else "FG_SOFT"]
                self._icons[key] = _glyph(key, icon, color, self.frame) if icons else ""
                button = self.buttons[key]
                visible_icon = self._icons[key] if str(button["state"]) != "disabled" else ""
                button.configure(image=visible_icon, font=self.font, padx=round(5 * scale) if icons else 0, pady=0)
                w = size[key] + spare // len(row) + (c < spare % len(row))
                button.place(x=x, y=margin + r * (row_height + gap), width=w, height=row_height,
                             bordermode="outside")
                x += w + gap
        self._size = content + 2 * margin, (row_height + gap) * len(rows) - gap + 2 * margin
        self.frame.configure(width=self._size[0], height=self._size[1])
        return self._size

    def place(self, x, y, monitor):
        self._placement = x, y, *self._size, monitor
