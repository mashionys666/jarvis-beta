"""Local dictation controls for the Tk input dock."""

from __future__ import annotations

import math
import threading
import time
import tkinter as tk
from collections import deque
from os.path import commonprefix
from tkinter import font as tkfont, messagebox

from app.hud_widgets import _Tooltip, hud_text
from app.voice import VoiceController


F9_REPEAT_SECONDS = 0.040
_BAR_WEIGHTS = (0.38, 0.62, 0.82, 1.0, 0.82, 0.62, 0.38)
_METER_PERIOD = 1 / 30


def f9_press_action(held: bool, released_at: float | None, now: float) -> str:
    if not held:
        return "start"
    if released_at is not None and now - released_at > F9_REPEAT_SECONDS:
        return "restart"
    return "repeat"


def spaced_transcript(before: str, text: str, after: str) -> str:
    """Compute an insertion without moving, trimming or replacing the existing draft."""
    import unicodedata

    text = text.strip()
    if not text:
        return ""

    def word_edge(edge: str) -> bool:
        return bool(edge) and (edge.isdecimal() or "LATIN" in unicodedata.name(edge, ""))

    left = " " if word_edge(before[-1:]) and word_edge(text[0]) else ""
    right = " " if word_edge(text[-1]) and word_edge(after[:1]) else ""
    return left + text + right


class DraftPreview:
    """Own a marked insertion, its Tk bindings and its single final undo step."""

    def __init__(self, entry):
        self.entry = entry
        self.active = False
        self.guard = f"VoiceInput-{entry}"
        entry.bind_class(self.guard, "<KeyPress>", self._key)
        for event in ("<<Paste>>", "<<PasteSelection>>", "<<Cut>>", "<<Undo>>", "<<Redo>>"):
            entry.bind_class(self.guard, event, lambda _e: "break")
        self.italic = tkfont.Font(root=entry, font=entry.cget("font"))
        self.italic.configure(slant="italic")
        self.fade_jobs = []

    @staticmethod
    def _key(event):
        return None if event.keysym in ("Escape", "F9") else "break"

    def style(self, theme):
        self.theme = theme
        self.entry.tag_configure("voice_committed", foreground=theme["FG"], underline=True,
                                 underlinefg=theme["accent"])
        self.entry.tag_configure("voice_stable", foreground=theme["FG_SOFT"])
        self.entry.tag_configure("voice_partial", foreground=theme["MUTED"], font=self.italic)

    def begin(self, theme):
        entry = self.entry
        self.style(theme)
        self.committed = self.partial = self.displayed = ""
        self.original_cursor = entry.index("insert")
        self.before = entry.get("insert-1c", "insert")
        self.after = entry.get("insert", "insert+1c")
        self.old_state, self.undo = entry.cget("state"), entry.cget("undo")
        entry.mark_set("voice_start", "insert")
        entry.mark_set("voice_end", "insert")
        entry.mark_gravity("voice_start", "left")
        entry.mark_gravity("voice_end", "right")
        entry.bindtags((self.guard, *entry.bindtags()))
        entry.configure(undo=False, state="disabled")
        self.active = True

    def render(self, committed, partial):
        from app.voice_stt import join_transcripts, stable_partial

        if not self.active:
            return
        previous = self.partial if self.committed == committed else ""
        stable, changed = stable_partial(previous, partial) if partial else ("", "")
        self.committed, self.partial = committed, stable + changed
        body = join_transcripts([committed, self.partial])
        output = spaced_transcript(self.before, body, self.after)
        prefix = len(commonprefix([self.displayed, output]))
        entry = self.entry
        if self.displayed != output:
            entry.configure(state="normal")
            entry.delete(f"voice_start+{prefix}c", "voice_end")
            entry.insert("voice_end", output[prefix:], ())
            entry.configure(state="disabled")
            self.displayed = output

        left = len(output) - len(output.lstrip())
        committed_end = f"voice_start+{left + len(committed)}c"
        stable_end = f"voice_start+{left + len(body) - len(changed)}c"
        for tag, start, end in (("voice_committed", "voice_start", committed_end),
                                ("voice_stable", committed_end, stable_end),
                                ("voice_partial", stable_end, "voice_end")):
            entry.tag_remove(tag, "voice_start", start)
            entry.tag_remove(tag, end, "voice_end")
            entry.tag_add(tag, start, end)
        entry.mark_set("insert", "voice_end")
        entry.see("voice_end")

    def finish(self, text):
        self._resolve(spaced_transcript(self.before, text, self.after))

    def cancel(self):
        if self.active:
            self._resolve("")

    def _resolve(self, insertion):
        entry = self.entry
        entry.configure(state="normal")
        entry.delete("voice_start", "voice_end")
        entry.configure(undo=self.undo)
        if insertion:
            entry.edit_separator()
            entry.insert("voice_end", insertion, ())
            entry.edit_separator()
            entry.mark_set("insert", "voice_end")
            self._flash()
        else:
            entry.mark_set("insert", self.original_cursor)
        entry.see("insert")
        entry.mark_unset("voice_start", "voice_end")
        entry.bindtags(tuple(tag for tag in entry.bindtags() if tag != self.guard))
        entry.configure(state=self.old_state)
        self.active = False

    def _flash(self):
        entry = self.entry
        self.clear_flash()
        entry.tag_add("voice_flash", "voice_start", "voice_end")
        entry.tag_configure("voice_flash", background=self.theme["mid"])
        self.fade_jobs = [
            entry.after(85, lambda: entry.tag_configure("voice_flash", background=self.theme["pill_active"])),
            entry.after(170, lambda: entry.tag_configure("voice_flash", background=self.theme["halo"])),
            entry.after(250, lambda: entry.tag_remove("voice_flash", "1.0", "end")),
        ]

    def clear_flash(self):
        for job in self.fade_jobs:
            self.entry.after_cancel(job)
        self.fade_jobs.clear()
        self.entry.tag_remove("voice_flash", "1.0", "end")


def _windows_voice_typing() -> None:
    import ctypes

    key = ctypes.windll.user32.keybd_event
    win, h, key_up = 0x5B, 0x48, 0x02
    key(win, 0, 0, 0)
    try:
        key(h, 0, 0, 0)
        key(h, 0, key_up, 0)
    finally:
        key(win, 0, key_up, 0)


class HudVoice:
    def __init__(self, hud, parent: tk.Frame) -> None:
        self.hud = hud
        self.root = hud.root
        self.status = ""
        self.source = None
        self.intent = None
        self.used = False
        self.probing = False
        self.want_prompt = False
        self.dialog_open = False
        self.held = False
        self.released_at = None
        self.release_job = None
        self.install_cancel = None
        self.percent = 0
        self.session = 0
        self.pending = set()
        self.preview = DraftPreview(hud.input_text)
        self.tick_job = None
        self.notice_key = None
        self.notice_job = None

        self.button = hud.btn_voice = tk.Button(
            parent, text=self.text("voice_label"), command=hud.trigger_voice, takefocus=True, relief="flat",
            bd=0, cursor="hand2", font=("Microsoft YaHei UI", 9), padx=8, pady=4,
        )
        self.button.pack(side="left", padx=(0, 6))
        self.tip = hud._tip_voice = _Tooltip(self.button, self.text("tip_voice"), theme=lambda: hud.THEME)
        self.button.bind("<Enter>", self.prepare, add="+")
        self.button.bind("<FocusIn>", self.prepare, add="+")
        self.button.bind("<Button-3>", self.repair, add="+")
        self.meter = tk.Canvas(parent, width=37, height=21, bd=0, highlightthickness=0)
        self.bars = []
        for i, weight in enumerate(_BAR_WEIGHTS):
            x = 3.5 + i * 5
            item = self.meter.create_line(x, 9.5, x, 11.5, width=3, capstyle="round",
                                          fill=hud.THEME["accent"], tags=("voice_bar",))
            self.bars.append((item, x, weight))
        orb = getattr(hud, "_orb_overlay", None)
        self.windows = (self.root, orb._top) if orb is not None else (self.root,)
        for window in self.windows:
            window.bind("<KeyPress-F9>", self.press, add="+")
            window.bind("<KeyRelease-F9>", self.release, add="+")
            window.bind("<FocusIn>", self._focus_in, add="+")
            window.bind("<FocusOut>", self._focus_out, add="+")

    def text(self, key, **values):
        return hud_text(key, self.hud._ui_lang, **values)

    def _focus_in(self, event):
        if event.widget in self.windows and self.used:
            self.prepare()

    def _focus_out(self, event):
        if event.widget in self.windows and self.held:
            self.root.after_idle(self._check_focus)

    def finish_on_hide(self):
        self.intent = None
        self.want_prompt = False
        self._forget_release()
        self.held = False
        if self.source:
            self._stop()

    def _check_focus(self):
        focus = self.root.focus_displayof()
        if focus is None or focus.winfo_toplevel() not in self.windows:
            self._end_hold()

    def _forget_release(self):
        if self.release_job is not None:
            self.root.after_cancel(self.release_job)
            self.release_job = None
        self.released_at = None

    def press(self, _event=None):
        action = f9_press_action(self.held, self.released_at, time.monotonic())
        self._forget_release()
        if action == "restart":
            self._end_hold()
        if action != "repeat" and not self.dialog_open and self.install_cancel is None:
            self.held = True
            if self.source is None:
                self._request("hold")
        return "break"

    def release(self, _event=None):
        if self.held and self.release_job is None:
            self.released_at = time.monotonic()
            self.release_job = self.root.after(round(1000 * F9_REPEAT_SECONDS), self._end_hold)
        return "break"

    def _end_hold(self):
        self._forget_release()
        self.held = False
        if self.intent == "hold":
            self.intent = None
            self.want_prompt = False
        if self.source == "hold":
            self._stop()

    def toggle(self):
        if self.install_cancel is not None:
            self._cancel_install()
        elif self.source:
            self._stop()
        elif self.pending:
            self.intent = "click"
        elif self.intent:
            self.intent = None
            self.want_prompt = False
        elif not self.dialog_open:
            self._request("click")

    def _request(self, source):
        self.intent = source
        if self.pending:
            return
        self.want_prompt = True
        self.prepare()

    def prepare(self, _event=None):
        if self.pending or self.dialog_open or self.install_cancel is not None or self.hud._quitting:
            return
        if self.hud.voice.is_ready:
            if self.intent:
                self._start()
            elif not self.source:
                self.hud.voice.warm_up()
            return
        if self.probing:
            return
        self.probing = True

        def probe():
            try:
                from core import voice_assets

                ready = voice_assets.status()["ready"]
                self.hud._post_ui(self._checked, ready, None)
            except Exception as exc:
                self.hud._post_ui(self._checked, False, exc)

        threading.Thread(target=probe, name="VoiceStatus", daemon=True).start()

    def _checked(self, ready, error):
        self.probing = False
        requested, self.want_prompt = self.want_prompt, False
        if ready:
            from app.voice_stt import LocalSTTProvider

            self.hud.voice = VoiceController(stt=LocalSTTProvider(persona_name=lambda: self.hud.agent_name))
            if self.intent:
                self._start()
            else:
                self.hud.voice.warm_up()
        elif requested:
            self.intent = None
            self._end_hold()
            if error is not None:
                self._fallback("voice_install_error", error)
                return
            self._offer_install("voice_enable")

    def repair(self, _event=None):
        if not (self.hud._quitting or self.dialog_open or self.install_cancel is not None
                or self.source or self.pending or self.intent or self.held):
            self._offer_install("voice_repair")
        return "break"

    def _offer_install(self, key):
        self.dialog_open = True
        try:
            if messagebox.askyesno(self.text("voice_title"), self.text(key), parent=self.root):
                self._install()
        finally:
            self.dialog_open = False

    def _install(self):
        from core import voice_assets

        cancel = self.install_cancel = threading.Event()
        self.percent = 0
        self.refresh()

        def install():
            try:
                result = voice_assets.install(progress=lambda p: self.hud._post_ui(self._progress, p), cancel=cancel)
            except voice_assets.InstallCancelled:
                self.hud._post_ui(self._installed, "voice_cancelled", None)
            except Exception as exc:
                self.hud._post_ui(self._installed, "voice_install_error", exc)
            else:
                key = "voice_ready" if result["codec"] else "voice_no_codec"
                self.hud._post_ui(self._installed, key, None)

        threading.Thread(target=install, name="VoiceInstall", daemon=True).start()

    def _progress(self, percent):
        if self.install_cancel is not None and percent != self.percent:
            self.percent = percent
            self.refresh()

    def _cancel_install(self):
        self.install_cancel.set()
        self.refresh()

    def _installed(self, key, error):
        self.install_cancel = None
        if error is None:
            self._notice(key)
            if key in ("voice_ready", "voice_no_codec"):
                self.prepare()
        else:
            self.refresh()
            self._fallback(key, error)

    def _start(self):
        self.session += 1
        session = self.session
        self.discarded = discarded = threading.Event()
        self.source, self.intent = self.intent, None
        self.want_prompt = False
        self.started = None
        self.was_mapped = bool(self.root.winfo_ismapped())
        self.hint_until = None
        self.last_render = 0.0
        previews = self.previews = deque(maxlen=1)
        self.level = 0.0
        self.last_meter_time = time.monotonic()
        self.meter_deadline = self.last_meter_time
        levels = self.levels = deque(maxlen=1)
        self._clear_notice()
        self.used = True
        self.was_placeholder = self.hud._placeholder_active
        if self.was_placeholder:
            self.placeholder_cursor = self.hud.input_text.index("insert")
        self.hud._clear_placeholder()
        self.preview.begin(self.hud.THEME)
        mode = getattr(self.hud, "_orb_mode", None)
        if mode is not None:
            mode.status_voice.silence()
        if not self.hud.voice.start(
            levels.append,
            lambda: self.hud._post_ui(self._ended, session),
            lambda exc: self.hud._post_ui(self._failed, session, exc, discarded),
            on_preview=lambda committed, partial: previews.append((committed, partial)),
        ):
            self.source = None
            self._restore_draft()
        self.refresh()

    def _ended(self, session):
        if session == self.session and self.source:
            self._stop()

    def _stop(self):
        session = self.session
        discarded = self.discarded
        self.source = None
        if self.hud.voice.stop(
            lambda text: self.hud._post_ui(self._result, session, text),
            lambda exc: self.hud._post_ui(self._failed, session, exc, discarded),
        ):
            self.pending.add(session)
        else:
            self._restore_draft()
        self.refresh()

    def cancel(self):
        if self.install_cancel is not None:
            self._cancel_install()
            return True
        if self.source or self.intent or self.preview.active:
            if self.preview.active:
                self.discarded.set()
            if self.source:
                self.hud.voice.cancel()
            self.intent = self.source = None
            self.want_prompt = False
            # Keep F9 latched until its physical release; repeat presses must not restart.
            self._restore_draft()
            self._notice("voice_cancelled")
            return True
        return False

    def _restore_draft(self):
        if self.preview.active:
            self.preview.cancel()
            if self.was_placeholder:
                self.hud._set_placeholder()
                self.hud.input_text.mark_set("insert", self.placeholder_cursor)

    def _resume(self):
        if self.intent:
            self._request(self.intent)
        else:
            self.refresh()

    def _result(self, session, text):
        if session not in self.pending:
            return
        self.pending.remove(session)
        if self.discarded.is_set():
            self._resume()
            return
        if text.strip():
            self.preview.finish(text)
            self.hud.input_text.focus_set()
        else:
            self._restore_draft()
            self._notice("voice_empty")
        self._resume()

    def _failed(self, session, exc, discarded):
        if session != self.session:
            return
        self.pending.discard(session)
        self.source = None
        self._restore_draft()
        if discarded.is_set():
            self._resume()
            return
        self.refresh()
        key = {"permission": "voice_permission", "device": "voice_device"}.get(getattr(exc, "code", ""), "voice_model")
        self._fallback(key, exc)
        self._resume()

    def _fallback(self, key, exc):
        detail = " ".join(str(exc).split())[:160]
        reason = self.text(key)
        if detail and key != "voice_permission":
            reason += f"\n{detail}"
        self.dialog_open = True
        try:
            accept = messagebox.askyesno(self.text("voice_title"), reason + "\n\n" + self.text("voice_fallback"),
                                         parent=self.root, icon="warning")
        finally:
            self.dialog_open = False
        if accept:
            self.hud._clear_placeholder()
            self.hud.input_text.focus_force()
            self.root.after_idle(self._system_typing)

    def _system_typing(self):
        if self.root.focus_get() is self.hud.input_text:
            try:
                _windows_voice_typing()
            except (OSError, AttributeError):
                self._notice("voice_system_error")

    def _notice(self, key):
        self._clear_notice()
        self.notice_key = key
        self.notice_job = self.root.after(2400, self._end_notice)
        self.refresh()

    def _end_notice(self):
        self.notice_job = self.notice_key = None
        self.refresh()

    def _clear_notice(self):
        if self.notice_job is not None:
            self.root.after_cancel(self.notice_job)
        self.notice_job = self.notice_key = None

    def refresh(self):
        t = self.hud.THEME
        if self.preview.active:
            self.preview.style(t)
        label, status = self.text("voice_label"), ""
        if self.install_cancel is not None:
            status = (self.text("voice_cancelling") if self.install_cancel.is_set()
                      else self.text("voice_progress", percent=self.percent))
            label = f"{self.percent}%"
        elif self.source and self.started is None:
            label = status = self.text("voice_opening")
        elif self.source:
            elapsed = int(time.monotonic() - self.started)
            label = f"● {elapsed // 60}:{elapsed % 60:02d}"
            status = self._listening_status()
        elif self.pending and self.preview.active:
            label = status = self.text("voice_decoding")
        elif self.notice_key:
            status = self.text(self.notice_key)
        self.tip.set_text(status or self.text("tip_voice"))
        self.button.configure(text=label, bg=t["pill_active"] if self.source else t["INPUT"],
                              fg=t["accent"] if self.source else t["primary"],
                              activebackground=t["pill_hover"], activeforeground=t["bright"])
        if self.source:
            if not self.meter.winfo_manager():
                self.meter.pack(side="left", before=self.button, padx=(0, 2))
            self.meter.configure(bg=t["INPUT"])
            self.meter.itemconfigure("voice_bar", fill=t["accent"])
            self._level_tick()
        else:
            self.meter.pack_forget()
            if self.tick_job:
                self.root.after_cancel(self.tick_job)
                self.tick_job = None
        self.status = status
        if hasattr(self.hud, "status_canvas"):
            self.hud._sync_orb_activity()
            self.hud._draw_status_badge()

    def _level_tick(self):
        if self.tick_job is not None or not self.source:
            return
        now = time.monotonic()
        elapsed = now - self.last_meter_time
        self.last_meter_time = now
        target = min(1.0, (self.levels[-1] if self.levels else 0.0) * 12)
        tau = 0.040 if target > self.level else 0.180
        self.level += (target - self.level) * -math.expm1(-elapsed / tau)
        idle = 1.0 + 0.55 * math.sin(now * 2.5)
        for i, (item, x, weight) in enumerate(self.bars):
            modulation = 0.92 + 0.08 * math.sin(now * 8.0 + i * 1.45)
            half_height = idle + 7.25 * self.level * weight * modulation
            self.meter.coords(item, x, 10.5 - half_height, x, 10.5 + half_height)
        # Windows may round a 33 ms timer up to three clock ticks. Carry the
        # deadline forward so normal wake-up jitter doesn't reduce the frame rate.
        self.meter_deadline += _METER_PERIOD
        if self.meter_deadline <= now:
            self.meter_deadline = now + _METER_PERIOD
        delay_ms = max(1, round((self.meter_deadline - now) * 1000))
        self.tick_job = self.root.after(delay_ms, self._next_tick)

    def _listening_status(self):
        if not self.hud.voice.model_ready:
            return self.text("voice_preparing")
        now = time.monotonic()
        if not self.hud.voice.speech_detected and now - self.started >= 3:
            if self.hint_until is None:
                self.hint_until = now + 2
            if now < self.hint_until:
                return self.text("voice_speak")
        return self.text("voice_recording")

    def _next_tick(self):
        self.tick_job = None
        if self.source:
            # Native taskbar commands can unmap Tk inside a Win32 window
            # procedure. Inspect visibility here on Tk's own event loop.
            mapped = self.root.winfo_ismapped()
            if self.was_mapped and not mapped:
                self.finish_on_hide()
                return
            self.was_mapped = bool(mapped)
            if self.started is None:
                if self.levels:
                    self.started = time.monotonic()
                    self.refresh()
                else:
                    self._level_tick()
                return
            now = time.monotonic()
            elapsed = int(now - self.started)
            if elapsed >= 60:
                self._stop()
            else:
                if self.previews and now - self.last_render >= 0.1:
                    self.preview.render(*self.previews.pop())
                    self.last_render = now
                if self._listening_status() != self.status:
                    self.refresh()
                else:
                    label = f"● {elapsed // 60}:{elapsed % 60:02d}"
                    if label != self.button.cget("text"):
                        self.button.configure(text=label)
                    self._level_tick()

    def close(self):
        self.preview.clear_flash()
        if self.install_cancel is not None:
            self.install_cancel.set()
        self._clear_notice()
        self._forget_release()
        if self.tick_job:
            self.root.after_cancel(self.tick_job)
        self.hud.voice.close()
