"""Transient desktop output, cancellation, focus and reduced motion."""
import os
import sys
import threading
import unittest
from unittest.mock import patch

from app.hud_stream import ReplyStream


class SlotTests(unittest.TestCase):
    def test_worker_retains_only_the_latest_bounded_snapshot(self):
        slot = ReplyStream()
        for i in range(500):
            slot.publish(str(i) * 2500)
        self.assertEqual(slot._pending, "…" + ("499" * 2500)[-slot.LIMIT:])
        self.assertIsNone(slot.preview)
        slot.publish("")
        self.assertEqual(slot._pending, "")

    def test_particle_pool_respects_config_and_restores_environment(self):
        from app.hud_orb import _load_particle_math

        for setting in (None, "3"):
            with patch.dict(os.environ):
                if setting is None:
                    os.environ.pop("OPENBLAS_NUM_THREADS", None)
                else:
                    os.environ["OPENBLAS_NUM_THREADS"] = setting
                _load_particle_math()
                self.assertEqual(os.environ.get("OPENBLAS_NUM_THREADS"), setting)


@unittest.skipUnless(sys.platform == "win32", "Windows HUD")
class StreamTests(unittest.TestCase):
    def setUp(self):
        from app.test_product_ux_v03 import Win32HudTests

        fixture = Win32HudTests()
        self.addCleanup(fixture.doCleanups)
        self.hud = h = fixture._make_hud()
        self.enterContext(patch("app.hud_stage.motion_allowed", return_value=False))
        h.show_window()
        h.root.update()
        self.panel = h._conversation
        self.kwargs = self.ask()

    def tearDown(self):
        # Let the fixture collect the Tcl interpreter on the owning thread.
        self.kwargs = self.hud = self.panel = None

    def ask(self):
        h = self.hud
        h._submit_text("Explain the sky.", [])
        h._set_busy(True)
        h.root.update()
        return h.orchestrator.submit.call_args.kwargs

    def step(self):
        self.hud.root.after(130, self.hud.root.quit)
        self.hud.root.mainloop()

    def test_one_preview_no_history_churn_or_extra_calls(self):
        h, cb = self.hud, self.kwargs
        h._clear_placeholder()
        h.input_text.insert("end", "next question")
        h.input_text.focus_force()
        self.step()
        before = [b.text for b in h._bubbles]
        self.assertIn("Waiting", self.panel.label.cget("text"))
        thread = threading.Thread(target=lambda: [cb["on_partial"](f"Line {i}.") for i in range(120)])
        thread.start()
        thread.join()
        self.step()
        draft = h._thinking_widget
        self.assertEqual(draft.get("1.0", "end-1c"), "Line 119.")
        self.assertIn("Writing", self.panel.label.cget("text"))
        self.assertFalse(self.panel.motion)
        self.assertEqual(before, [b.text for b in h._bubbles])
        cb["on_partial"]("Line 119. More.")
        self.step()
        self.assertIs(draft, h._thinking_widget)
        self.assertEqual(draft.get("1.0", "end-1c"), "Line 119. More.")
        cb["on_partial"]("Revised.")
        self.step()
        self.assertEqual(draft.get("1.0", "end-1c"), "Revised.")
        cb["on_done"]("Final.")
        self.step()
        cb["on_partial"]("Late.")
        self.step()
        self.assertEqual([b.text for b in h._bubbles], [*before, "Final."])
        self.assertIsNone(h._thinking_widget)
        self.assertIsNone(h._reply_stream)
        self.assertEqual(h.input_text.get("1.0", "end-1c"), "next question")
        self.assertEqual(h.orchestrator.submit.call_count, 1)

    def test_retry_fold_then_failure(self):
        h, cb = self.hud, self.kwargs
        cb["on_partial"]("Very long preview.\n" * 500)
        self.step()
        self.assertIsNotNone(h._thinking_widget)
        cb["on_partial"]("")
        self.step()
        self.assertIsNone(h._thinking_widget)
        self.panel.toggle()
        cb["on_partial"]("Now hidden.")
        self.step()
        self.assertFalse(self.panel.unread)
        self.assertIsNone(h._thinking_widget)
        self.panel.toggle()
        self.step()
        self.assertEqual(h._thinking_widget.get("1.0", "end-1c"), "Now hidden.")
        cb["on_error"]("offline")
        self.step()
        self.assertIsNone(h._thinking_widget)
        self.assertEqual(h._bubbles[-1].role, "error")
        self.assertIsNone(h._reply_stream)

    def test_old_topic_cannot_appear_or_close_a_newer_preview(self):
        h, first = self.hud, self.kwargs
        first["on_partial"]("Stale.")
        self.step()
        h.trigger_reset()
        second = self.ask()
        second["on_partial"]("New.")
        first["on_done"]("Final but superseded.")
        self.step()
        self.assertEqual(h._thinking_widget.get("1.0", "end-1c"), "New.")
        second["on_done"]("Current.")
        self.step()
        self.assertFalse(h._orb_mode._request_names)
        self.assertEqual(h._bubbles[-1].text, "Current.")
        self.assertNotIn("Final but superseded.", [b.text for b in h._bubbles])

    def test_queue_keeps_preview_answer_and_stop_bound_to_the_right_question(self):
        from app.api_tool_loop import TurnHandle

        h, p, first = self.hud, self.panel, self.kwargs
        h._reply_stream.handle = one = TurnHandle()
        first["on_partial"]("Answer 1 in progress")
        self.step()
        h.orchestrator.submit.return_value = two = TurnHandle()
        h._submit_text("Second question", [])
        second = h.orchestrator.submit.call_args.kwargs
        second["on_partial"]("Answer 2 in progress")
        self.step()
        self.assertIn("+1", p.label.cget("text"))
        self.assertEqual(h._thinking_widget.get("1.0", "end-1c"), "Answer 1 in progress")
        self.assertTrue(p.stop.winfo_ismapped())
        p._arm_stop(None)
        first["on_done"]("First complete")
        self.step()
        p.stop.invoke()  # Release after the second request has become active.
        p._clear_press()
        self.assertFalse(one.stopped or two.stopped)
        self.assertEqual(h._thinking_widget.get("1.0", "end-1c"), "Answer 2 in progress")
        second["on_done"]("Second complete")
        self.step()
        self.assertEqual([b.text for b in h._bubbles][-3:],
                         ["First complete", "Second question", "Second complete"])
        self.assertFalse(p.stop.winfo_ismapped())
        self.assertFalse(h._pending_streams)

    def test_progress_belongs_to_its_question_and_never_evicts_history(self):
        from core.turn_feedback import Phase, TurnFeedback

        h, first = self.hud, self.kwargs
        active = h._reply_stream
        clock = [0]
        active.feedback = TurnFeedback(clock=lambda: clock[0])
        active.feedback.observe(Phase.SEARCH)
        h._submit_text("Queued question", [])
        second = h._pending_streams[1]
        history = list(h._bubbles)
        clock[0] = 9
        self.assertTrue(h._refresh_busy_hint())
        self.step()
        self.assertIn("Searching", h._thinking_widget.get("1.0", "end-1c"))
        rows = list(h._chat_rows)
        self.assertEqual(rows[-3:], [id(active.question), id(active.hint), id(second.question)])
        self.assertEqual(h._bubbles, history)
        active.feedback.observe(Phase.COMPOSE)
        clock[0] += 5
        self.assertTrue(h._refresh_busy_hint())
        self.step()
        self.assertEqual(h._bubbles, history)
        self.assertIn("Preparing reply", h._thinking_widget.get("1.0", "end-1c"))
        first["on_partial"]("Preview")
        self.step()
        self.assertIsNone(active.hint)
        self.assertEqual(list(h._chat_rows)[-2:], [id(active.preview), id(second.question)])
        first["on_done"]("Final")
        self.step()
        self.assertIsNone(h._thinking_widget)
        self.assertEqual([b.text for b in h._bubbles][-2:], ["Final", "Queued question"])

    def test_hidden_hint_does_not_redraw_or_survive_a_reset(self):
        h = self.hud
        self.panel.toggle()
        with patch.object(h, "_render_bubbles") as render:
            h._on_progress("First task only")
            render.assert_not_called()
        self.panel.toggle()
        self.step()
        self.assertEqual(h._thinking_widget.get("1.0", "end-1c"), "First task only")
        h.trigger_reset()
        self.step()
        self.assertIsNone(h._thinking_widget)
        self.assertNotIn("First task only", [b.text for b in h._bubbles])

    def test_stopped_turn_cannot_replace_draft_or_reappear(self):
        from app.api_tool_loop import TurnHandle

        h, p, first = self.hud, self.panel, self.kwargs
        h._reply_stream.handle = handle = TurnHandle()
        handle.admitted()
        self.step()
        self.assertFalse(p.stop.winfo_ismapped())
        handle._enter("waiting")
        first["on_partial"]("Partial")
        h._clear_placeholder()
        h.input_text.insert("end", "Unsent text")
        self.step()
        self.assertTrue(p.stop.winfo_ismapped())
        p.stop.invoke()
        self.assertTrue(handle.stopped)
        first["on_stopped"]()
        self.step()
        first["on_partial"]("Late")
        first["on_done"]("Stale answer")
        self.step()
        self.assertIsNone(h._thinking_widget)
        self.assertIsNone(h._reply_stream)
        self.assertFalse(h._orb_mode._request_names)
        self.assertEqual(h.input_text.get("1.0", "end-1c"), "Unsent text")
        self.assertIn("Stopped waiting", h._bubbles[-1].text)
        self.assertTrue(all(b.text not in ("Partial", "Late", "Stale answer") for b in h._bubbles))

    def test_narrow_header_keeps_stop_and_reply_status_legible(self):
        from app.api_tool_loop import TurnHandle

        h, p = self.hud, self.panel
        h._reply_stream.handle = handle = TurnHandle()
        handle._enter("waiting")
        h._reply_stream.started -= 101
        self.kwargs["on_partial"]("A preview")
        p.reflow(work=(0, 0, 752, 760))
        self.step()
        for button in (p.label, p.stop, p.fold):
            self.assertTrue(button.winfo_ismapped())
            self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
        self.assertIn("Writing", p.label.cget("text"))
        p.reflow(work=(0, 0, 1920, 1080))
        self.step()
        self.assertTrue(p.new.winfo_ismapped())
        self.assertTrue(p.stop.winfo_ismapped())
        self.assertLessEqual(p.label.winfo_x() + p.label.winfo_width(), p.stop.winfo_x())
