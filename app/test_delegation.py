import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from core.delegation import Delegation


def job(name="a", *, mode="read", refs=None):
    return {"id": name, "mode": mode, "goal": "核对事实", "refs": refs or []}


async def reply(prompt, limit):
    return "结果", 50, 2


class DelegationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.live = True

    def create(self, task="task", revision="v1", **limits):
        engine = Delegation(self.root, task, revision, live=lambda: self.live, **limits)
        self.addCleanup(engine.close)
        return engine

    async def test_batch_validation_precedes_any_call(self):
        engine = self.create()
        invalid = [dict(job(), id=value) for value in ("", "中文", "../a", "a:b", "x" * 33)]
        invalid += [dict(job(), path="test"), dict(job(), mode="write"), dict(job(), goal=" "),
                    dict(job(), refs="a"), dict(job(), refs=["missing"]), dict(job(), refs=["x", "x"])]
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(ValueError):
                await engine.run([job("b"), item], {"x": "source"}, reply)
        for batch in ([], [job(), job()], [job(str(i)) for i in range(5)]):
            with self.assertRaises(ValueError):
                await engine.run(batch, {}, reply)
        self.assertEqual(engine.progress, {})
        with self.assertRaises(ValueError):
            self.create(revision="../v1")

    async def test_isolated_parallel_batches_and_idempotence(self):
        engine = self.create()
        jobs = [job(name, refs=[name]) for name in "abcd"]
        sources = {name: f"source-{name}" for name in "abcde"}
        active = set()
        peak = 0

        async def infer(prompt, limit):
            nonlocal peak
            data = json.loads(prompt.split("\n", 1)[1])
            name = data["id"]
            self.assertEqual(data["evidence"], {name: sources[name]})
            self.assertIn("v1", prompt)
            self.assertNotIn("source-e", prompt)
            self.assertLessEqual(limit, 1024)
            active.add(name)
            peak = max(peak, len(active))
            await asyncio.sleep(0)
            active.remove(name)
            return name, 50, 1

        first, second = await asyncio.gather(engine.run(jobs, sources, infer), engine.run(jobs, sources, infer))
        self.assertEqual(peak, 2)
        self.assertTrue(first["ok"])
        self.assertEqual([r["text"] for r in first["results"]], list("abcd"))
        self.assertEqual(first["usage"], dict(calls=4, input_tokens=200, output_tokens=4,
                                             charged_tokens=204, unknown_calls=0))
        self.assertTrue(all(r["reused"] for r in second["results"]))
        self.assertEqual(second["usage"], first["usage"])
        json.dumps(second, allow_nan=False)

    async def test_timeout_late_result_and_failure_leave_sibling_available(self):
        engine = self.create(timeout=0.04)
        stopped = asyncio.Event()

        async def infer(prompt, limit):
            name = json.loads(prompt.split("\n", 1)[1])["id"]
            if name == "slow":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    stopped.set()
                    return "迟到草稿", 1, 1
            if name == "bad":
                raise ValueError("internal details")
            return "正常", 1, 1

        result = await engine.run([job("slow", mode="draft"), job("good"), job("bad")], {}, infer)
        await asyncio.wait_for(stopped.wait(), 1)
        self.assertFalse(result["ok"])
        self.assertEqual([r["status"] for r in result["results"]], ["timeout", "ok", "error"])
        self.assertEqual(result["results"][1]["text"], "正常")
        self.assertNotIn("internal details", str(result))
        self.assertEqual(result["usage"]["unknown_calls"], 2)
        with self.assertRaises(KeyError):
            engine.read_draft("slow")

    async def test_late_inference_cannot_open_extra_slots(self):
        engine = self.create(timeout=0.04)
        release = asyncio.Event()

        async def infer(prompt, limit):
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return "迟到", 1, 1

        try:
            result = await asyncio.wait_for(engine.run([job(name) for name in "abcd"], {}, infer), 1)
            self.assertEqual(result["usage"]["calls"], 2)
            self.assertTrue(all(not r["text"] for r in result["results"]))
        finally:
            release.set()

    async def test_cancellation_discards_completed_and_inflight_outputs(self):
        for explicit in (True, False):
            self.live = True
            engine = self.create()
            entered = asyncio.Event()
            stopped = asyncio.Event()

            async def infer(prompt, limit):
                if '"id":"a"' in prompt:
                    return "草稿", 1, 1
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    stopped.set()
                    return "迟到", 1, 1

            batch = [job(mode="draft"), job("b"), job("c")]
            running = asyncio.create_task(engine.run(batch, {}, infer))
            await asyncio.wait_for(entered.wait(), 1)
            while engine.progress["a"] == "running":
                await asyncio.sleep(0)
            self.assertEqual(engine.read_draft("a"), "草稿")
            if explicit:
                await asyncio.to_thread(engine.cancel)
            else:
                self.live = False
            result = await asyncio.wait_for(running, 1)
            await asyncio.wait_for(stopped.wait(), 1)
            self.assertEqual(result["usage"]["calls"], 2)
            self.assertTrue(all(r["status"] == "cancelled" and not r["text"] for r in result["results"]))
            self.live = True
            with self.assertRaises(PermissionError):
                engine.read_draft("a")

    async def test_draft_scope_and_cleanup(self):
        sentinel = self.root / "business.txt"
        sentinel.write_text("原文", encoding="utf-8")
        a = self.create()
        b = self.create(task="other")
        draft = "草稿\r\n" + "正文" * 300

        async def infer(prompt, limit):
            return draft, 20, 602

        result = await a.run([job(mode="draft")], {}, infer)
        self.assertEqual(result["results"][0]["text"], draft[:240])
        self.assertEqual(a.read_draft("a"), draft)
        with self.assertRaises(KeyError):
            b.read_draft("a")
        with self.assertRaises(ValueError):
            a.read_draft("../business.txt")
        await b.run([job(mode="draft")], {}, reply)
        a.close()
        self.assertEqual(b.read_draft("a"), "结果")
        b.close()
        self.assertEqual(list(self.root.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "原文")

    async def test_revision_reuse_requires_confirmation_and_matching_evidence(self):
        old = self.create()
        jobs = [job(mode="draft", refs=["x"]), job("b", refs=["y"]), job("c")]
        await old.run(jobs, {"x": "1", "y": "2"}, reply)
        new = self.create(revision="v2")
        with self.assertRaises(ValueError):
            self.create(task="other", revision="v2").confirm_reuse(old, ["a"])
        new.confirm_reuse(old, ["a", "b"])
        old.close()
        with self.assertRaises(PermissionError):
            self.create(revision="v3").confirm_reuse(old, ["a"])
        result = await new.run(jobs, {"x": "1", "y": "3"}, reply)
        self.assertEqual([r["reused"] for r in result["results"]], [True, False, False])
        self.assertEqual(result["usage"]["calls"], 2)
        self.assertEqual(new.read_draft("a"), "结果")
        self.live = False
        with self.assertRaises(PermissionError):
            new.read_draft("a")

    async def test_unknown_usage_reserves_budget_and_limits_calls(self):
        engine = self.create(max_tokens=1000)

        async def unknown(prompt, limit):
            return "结果", 1, None

        result = await engine.run([job(), job("b")], {}, unknown)
        self.assertEqual(result["usage"]["charged_tokens"], 1000)
        self.assertEqual(result["usage"]["unknown_calls"], 2)
        blocked = await engine.run([job("c")], {}, reply)
        self.assertEqual(blocked["results"][0]["status"], "budget")
        self.assertEqual(blocked["usage"]["calls"], 2)
        capped = self.create(max_calls=1)
        result = await capped.run([job(), job("b")], {}, reply)
        self.assertEqual([r["status"] for r in result["results"]], ["ok", "budget"])
        oversized = await self.create(max_tokens=500).run([job(refs=["x"])], {"x": "x" * 500}, reply)
        self.assertEqual(oversized["usage"]["calls"], 0)

    async def test_recursive_and_invalid_inference_denied(self):
        engine = self.create()
        child = self.create(task="other")

        async def infer(prompt, limit):
            if '"id":"a"' in prompt:
                await child.run([job()], {}, reply)
            return "结果", 1, limit + 1

        result = await engine.run([job(), job("b")], {}, infer)
        self.assertEqual([r["status"] for r in result["results"]], ["error", "budget"])
        self.assertEqual(child.progress, {})


if __name__ == "__main__":
    unittest.main()
