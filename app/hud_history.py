"""Keep the HUD transcript stable while progress, replies and the viewport change."""
from __future__ import annotations

from dataclasses import dataclass
import tkinter as tk


@dataclass
class BubbleRow:
    bubble: object
    snapshot: tuple
    top: int
    height: int
    widgets: list[tk.Widget]
    # Extremely tall native Text windows can be clipped on Windows. The Text
    # still holds the complete formatted reply, but only a strip is displayed.
    strip: tuple[int, int, int, int] | None = None
    strip_position: tuple[int, int] | None = None

    @property
    def tag(self) -> str:
        return f"row-{id(self.bubble)}"

    def show_strip(self, canvas, viewport_top):
        item, x, padding, pixels = self.strip
        origin = self.top + padding
        height = max(1024, canvas.winfo_height() + 256)
        offset = min(max(0, viewport_top - origin - 128), max(0, pixels + 8 - height))
        if self.strip_position == (offset, height):
            return
        if not self.strip_position or self.strip_position[1] != height:
            canvas.itemconfigure(item, height=height)
        self.strip_position = (offset, height)
        canvas.coords(item, x, origin + offset)
        self.widgets[0].yview_moveto(offset / pixels)


def reading_anchor(rows, active, top):
    """An item-relative offset survives trimming the oldest turn or editing an earlier one."""
    for key, row in rows.items():
        if key in active and row.top + row.height + 12 > top:
            return key, top - row.top
    return None


def fit_last_line(widget: tk.Text, width: int, limit: int) -> int:
    """Allow a few extra pixels for a stray wrapped ending, preserving explicit breaks."""
    if width >= limit:
        return width
    start = widget.index("end-1c display linestart")
    if start.endswith(".0"):
        return width
    tail = widget.get(start, "end-1c")
    if not 1 <= len(tail) <= 3:
        return width
    needed = int(widget.tk.call("font", "measure", widget.cget("font"), tail))
    return min(limit, width + needed + 4)


class ChatScrolling:
    def _chat_following(self) -> bool:
        if getattr(self, "_scroll_drag_offset", None) is not None:
            return False
        return self.chat_canvas.yview()[1] >= 1.0

    def _scroll_to_latest(self, _event=None):
        self._scroll_drag_offset = None
        self.chat_canvas.yview_moveto(1.0)
        return "break"

    def _bind_history_keys(self, widget):
        widget.bind("<Control-End>", self._scroll_to_latest)
        widget.bind("<Control-Home>", lambda _e: self.chat_canvas.yview_moveto(0.0) or "break")
        for key, units in (("Prior", -1), ("Next", 1)):
            widget.bind(f"<{key}>", lambda _e, n=units: self.chat_canvas.yview_scroll(n, "pages") or "break")

    def _bind_chat_scrollbar(self) -> None:
        scrollbar = self.chat_scroll_canvas
        self._scroll_drag_offset = None
        scrollbar.bind("<ButtonPress-1>", self._press_chat_scrollbar)
        scrollbar.bind("<B1-Motion>", self._drag_chat_scrollbar)
        scrollbar.bind("<ButtonRelease-1>", self._release_chat_scrollbar)
        scrollbar.bind("<MouseWheel>", self._on_chat_wheel)
        scrollbar.bind("<Configure>", lambda _event: self._on_chat_yscroll(*self.chat_canvas.yview()))

    def _press_chat_scrollbar(self, event: tk.Event) -> None:
        metrics = getattr(self, "_chat_scroll_metrics", None)
        if metrics is None:
            return
        _, _, y0, y1, _ = metrics
        on_thumb = y0 - 4 <= event.y <= y1 + 4
        self._scroll_drag_offset = event.y - y0 if on_thumb else (y1 - y0) / 2
        if not on_thumb:
            self._drag_chat_scrollbar(event)

    def _drag_chat_scrollbar(self, event: tk.Event) -> None:
        metrics = getattr(self, "_chat_scroll_metrics", None)
        if metrics is None or self._scroll_drag_offset is None:
            return
        first, last, y0, y1, track_h = metrics
        travel = track_h - (y1 - y0)
        if travel > 0:
            progress = (event.y - self._scroll_drag_offset - 8) / travel
            self.chat_canvas.yview_moveto(max(0.0, min(1.0, progress)) * (1.0 - (last - first)))

    def _release_chat_scrollbar(self, _event: tk.Event) -> None:
        self._scroll_drag_offset = None

    def _update_latest_button(self, visible):
        button = getattr(self, "_latest_button", None)
        if visible:
            if button is None:
                button = self._latest_button = tk.Button(
                    self.chat_canvas, text="↓", font=("Segoe UI", 12, "bold"), bd=0,
                    relief="flat", cursor="hand2", padx=6, pady=1, command=self._scroll_to_latest,
                )
                if panel := getattr(self, "_conversation", None):
                    button.configure(takefocus=panel.opened)
                button.bind("<MouseWheel>", self._on_chat_wheel)
                self._bind_history_keys(button)
            if not button.winfo_manager():
                button.place(relx=1, rely=1, anchor="se", x=-6, y=-8)
            if getattr(button, "_palette", None) != self.THEME:
                button._palette = self.THEME.copy()
                button.configure(bg=self.THEME["user_bg"], fg=self.THEME["primary"],
                                 activebackground=self.THEME["bubble_bg"], activeforeground=self.THEME["FG"])
            button.lift()
        elif button is not None and button.winfo_manager():
            button.place_forget()

    def _on_chat_yscroll(self, first: str, last: str) -> None:
        # Tk can deliver the last yscroll callback while its sibling is being destroyed.
        if getattr(self, "_quitting", False):
            return
        sc = self.chat_scroll_canvas
        if isinstance(sc, tk.Canvas) and not sc.winfo_exists():
            return
        f0, f1 = float(first), float(last)
        visible = f1 - f0
        if isinstance(self.chat_canvas, tk.Canvas):
            self._update_latest_button(f1 < 1.0)
            if strips := getattr(self, "_chat_strips", ()):
                top = int(self.chat_canvas.canvasy(0))
                for row in strips:
                    row.show_strip(self.chat_canvas, top)
        if visible >= 1.0:
            self._chat_scroll_metrics = None
            self._chat_track = None
            sc.delete("all")
            sc.configure(cursor="")
            return
        track_h = max(40, sc.winfo_height()) - 16
        thumb_h = min(track_h, max(24, visible * track_h))
        y0 = 8 + f0 / (1 - visible) * (track_h - thumb_h)
        y1 = y0 + thumb_h
        self._chat_scroll_metrics = f0, f1, y0, y1, track_h
        track = (sc, track_h, self.THEME["orb_bg"], self.THEME["halo"], self.THEME["scroll_thumb"])
        if getattr(self, "_chat_track", None) != track:
            self._chat_track = track
            sc.delete("all")
            sc.configure(cursor="hand2")
            sc.create_rectangle(0, 0, 12, sc.winfo_height(), outline="", fill=self.THEME["orb_bg"])
            sc.create_line(6, 8, 6, 8 + track_h, fill=self.THEME["halo"], width=2, capstyle="round")
            self._chat_thumb = sc.create_line(6, y0, 6, y1, fill=self.THEME["scroll_thumb"], width=4, capstyle="round")
        else:
            sc.coords(self._chat_thumb, 6, y0, 6, y1)

    def _on_chat_wheel(self, event: tk.Event) -> str:
        # Windows precision wheels can emit several events well below 120.
        # Consume the event here to prevent the embedded Text scrolling too.
        if self._chat_overflow:
            movement = getattr(self, "_wheel_units", 0) - event.delta * 48
            pixels = int(movement / 120)
            self._wheel_units = movement - pixels * 120
            if pixels:
                self.chat_canvas.yview_scroll(pixels, "units")
        return "break"
