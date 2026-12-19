"""Synthetic identities and payments, no external model or private profile."""
import json
import os
import time
from unittest import TestCase, mock

from app import ledger_habits as habits, personal_ledger as ledger, tools
from app import test_action_integration as integration, test_desktop_recovery as desktop
from core.experience import Example, Situation, Source, recommend


class Generalization(TestCase):
    def test_unseen_subject_non_finance(self):
        def image(subject, purpose="album", concept="portrait", scope="photo.export.finish"):
            return Situation(scope, subject, concept, purpose)
        def feedback(subject, day, value="matte", source=Source.CORRECTED):
            return Example(image(subject), value, day, source)
        history = [feedback("lake", "2026-01-11"), feedback("gym", "2026-01-05")]
        new = image("新年聚会")
        self.assertEqual(recommend(new, history).basis, "transfer")
        for deny in (image("lake", "passport"), image("lake", concept="landscape"),
                     image("lake", scope="print.paper"), image("new", purpose=""), image("")):
            self.assertIsNone(recommend(deny, history))
        self.assertIsNone(recommend(new, history, shorthand=True))
        self.assertIsNone(recommend(new, history[:1]*20))
        self.assertIsNone(recommend(new, history[:1]+[feedback("other", "2026-01-11")]))
        self.assertIsNone(recommend(new, history+[feedback("shop","2026-02-01","gloss")]))
        self.assertIsNone(recommend(new, [feedback("新年聚会",str(i),source=Source.PREDICTED) for i in range(8)]))


class Ledger(integration.Isolated):
    def setUp(self):
        super().setUp()
        self.store = self.enterContext(ledger.book(self.base))

    def record(self, label, days, *, purpose="", concept="coffee_shop", suggested="餐饮", **extra):
        with mock.patch("app.ledger_habits.time.time", return_value=time.time()-days*86400):
            return self.store.record_entry("ledger", label, amount="25.50",
                features=habits.Features(label, concept, purpose, shorthand=True, suggested=suggested), **extra)

    def correct(self, row, category):
        ledger.revise(self.store, row["uid"], category=category, old_category=row["category"])

    def test_novel_brand_context_and_withdrawal(self):
        for label, days in [("纸鹤", 9),("Kite", 4)]:
            row = self.record(label, days, purpose="client_visit")
            with mock.patch("app.ledger_habits.time.time",return_value=time.time()-days*86400):
                self.correct(row, "招待")
        self.assertEqual(self.record("Nori", 0, purpose="client_visit")["category"], "招待")
        self.assertEqual(self.record("Nori", 0, purpose="client_visit",category="礼物")["category"], "礼物")
        self.assertEqual(self.record("Kite", 0, purpose="gift")["category"], "餐饮")
        self.assertEqual(self.record("另一家", 0, purpose="client_visit",concept="bakery")["category"], "餐饮")
        self.assertEqual(self.record("Nori", 0)["category"], "餐饮")
        self.assertIsNone(habits.familiar(self.store._conn, "Nori","CNY"))
        ledger.revise(self.store, row["uid"])
        self.assertEqual(self.record("Again", 0, purpose="client_visit")["category"], "餐饮")

    def test_repeat_not_duplicates_or_conflicting_context(self):
        conn = self.store._conn
        def learned():
            return habits.familiar(conn,"纸鹤","CNY")
        self.record("纸鹤", 2)
        self.record("纸鹤", 2)
        self.assertIsNone(learned())
        self.record("纸鹤", 1)
        self.assertEqual(learned().value, "餐饮")
        self.assertIsNone(habits.familiar(conn,"纸鹤","USD"))
        conflict = self.record("纸鹤", 0, purpose="meeting", category="业务")
        self.assertIsNone(learned())
        ledger.revise(self.store, conflict["uid"])
        self.assertEqual(learned().value,"餐饮")
        with mock.patch("app.ledger_habits.time.time", return_value=time.time()+181*86400):
            self.assertIsNone(learned())

    def test_atomic_correction_and_fts(self):
        row = self.record("触点",0)
        req = dict(period=row["year_month"],edit=row["uid"],previous="餐饮",category="咖啡豆",
                   date=row["event_date"],cents=2550)
        with mock.patch.object(self.store, "_render_month_markdown",side_effect=OSError):
            with self.assertRaises(OSError):
                self.correct(row, "无效")
        self.assertIsNone(habits.familiar(self.store._conn, "触点","CNY"))
        self.assertEqual(ledger.cockpit(self.base,dict(req,category=None))[0],400)
        self.assertEqual(ledger.cockpit(self.base,req)[0],200)
        self.assertEqual(ledger.cockpit(self.base,req)[0],409)
        self.assertEqual(habits.familiar(self.store._conn,"触点","CNY").value,"咖啡豆")
        self.assertTrue(self.store._conn.execute("SELECT 1 FROM drawer_entries_fts WHERE tokens LIKE '%咖啡%'").fetchone())
        ledger.revise(self.store,row["uid"])
        self.assertIsNone(habits.familiar(self.store._conn,"触点","CNY"))

    def test_prediction_not_independent_evidence(self):
        row = self.record("甲店", 4)
        self.correct(row, "点心")
        for _ in range(4):
            self.assertEqual(self.record("甲店",0)["category"],"点心")
        ledger.revise(self.store,row["uid"])
        self.assertIsNone(habits.familiar(self.store._conn,"甲店","CNY"))

    def test_provider_vocabulary_drift_requires_independent_shared_examples(self):
        # The second provider uses a different language. No common words in the labels.
        for i, name in enumerate(["纸鹤", "Birch"]):
            row = self.record(name, 8-i)
            with mock.patch("app.ledger_habits.time.time",return_value=time.time()-(8-i)*86400):
                self.correct(row, "饮品")
        self.record("纸鹤", 3, concept="饮料店", suggested="饮品")
        self.assertEqual(self.record("Unknown", 2, concept="饮料店",suggested="餐饮")["category"],"餐饮")
        self.record("Birch", 1, concept="饮料店",suggested="饮品")
        # Conflicting prior classification anywhere in the aligned group rules it out.
        self.assertEqual(self.record("Other", 0, concept="饮料店",suggested="餐饮")["category"],"餐饮")

    def test_cross_language_transfer_with_consistent_anchors(self):
        for i, name in enumerate(["纸鹤", "Birch"]):
            row = self.record(name, 8-i)
            with mock.patch("app.ledger_habits.time.time",return_value=time.time()-(8-i)*86400):
                self.correct(row, "饮品")
            self.record(name, 3-i, concept="饮料店",suggested="饮品")
        self.assertEqual(self.record("New", 0, concept="饮料店")["category"],"饮品")
        self.assertEqual(self.record("New", 0, concept="饮料店",purpose="gift")["category"],"餐饮")


class Pipeline(TestCase):
    def setUp(self):
        self.d = desktop.Recovery()
        self.addCleanup(self.d.doCleanups)
        self.d.setUp()
        self.enterContext(mock.patch.dict(os.environ, JARVIS_LANG="zh-CN"))
        self.d.orch._memory_tree_ref_date="2026-12-18"

    def test_model_write_then_chat_correction_then_local(self):
        args = {"action":"record","drawer":"ledger","text":"纸鹤","amount":"18","item":"纸鹤",
                "concept":"coffee_shop","direction":"expense","suggested_category":"餐饮","date":"2026-12-18"}
        frame = {"choices":[{"message":{"tool_calls":[{"type":"function","id":"one","function":{
            "name":"memory_drawer","arguments":json.dumps(args)}}]}}]}
        self.d.send.side_effect = [frame, "Saved", "Unexpected"]
        self.assertIn("Saved", self.d.submit("纸鹤18块"))
        self.assertIn("餐饮 → 饮品", self.d.submit("上一笔归到饮品"))
        self.assertIn("饮品",self.d.submit("昨天纸鹤21.5元"))
        self.assertEqual(self.d.send.call_count,2)
        self.assertIn("撤销",self.d.submit("撤销上一笔"))
        self.assertIn("Unexpected",self.d.submit("纸鹤21.5元贵吗"))
        self.assertEqual(ledger.cockpit(self.d.base,{"period":"2026"})[1]["count"],1)

    def test_correction_supersedes_builtin_and_can_be_undone(self):
        self.assertIn("餐饮", self.d.submit("雪糕18块"))
        self.assertIn("甜食", self.d.submit("上一笔分类改成甜食"))
        self.assertIn("甜食", self.d.submit("雪糕15块"))
        self.assertIn("零食", self.d.submit("上一笔归为零食"))
        self.d.submit("撤销上一笔")
        self.assertIn("甜食", self.d.submit("雪糕26块"))
        self.d.send.assert_not_called()

    def test_no_invented_shortcut_from_tool_data(self):
        args = dict(action="record", drawer="ledger", amount="15", text="Invented",item="Invented",
                    direction="expense", suggested_category="餐饮", concept="drink")
        result = tools.execute_structured_tool("memory_drawer",args,user_text="提交餐费15元",data_dir=self.d.base)
        self.assertTrue(result["ok"],result)
        with ledger.book(self.d.base) as engine:
            self.assertFalse(habits.familiar(engine._conn,"Invented","CNY"))
            self.assertFalse(engine._conn.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_habits'").fetchone())

    def test_two_days_of_structured_calls_then_local_without_model(self):
        for idx, price in enumerate(("14", "16")):
            args = dict(action="record", drawer="ledger", amount=price, text="溪木",
                        item="溪木", direction="expense", suggested_category="茶饮", concept="tea_house")
            result = tools.execute_structured_tool("memory_drawer", args, user_text=f"溪木{price}块",
                                                   data_dir=self.d.base)
            self.assertTrue(result["ok"], result)
            if not idx:
                with ledger.book(self.d.base) as engine, engine._conn as conn:
                    self.assertIsNone(habits.familiar(conn, "溪木","CNY"))
                    conn.execute("UPDATE ledger_habits SET marked=marked-86400")
        self.assertIn("茶饮", self.d.submit("昨天溪木19.80元"))
        self.d.send.assert_not_called()
        self.d.send.side_effect = ["ask", "compare", "refund"]
        for text in ("明天提醒我去溪木付15块","溪木比昨天贵15块","溪木退款15元"):
            self.d.submit(text)
        self.assertEqual(self.d.send.call_count, 3)

    def test_cli_correction_can_transfer_but_cannot_change_amount(self):
        from core import proc as jarvis_proc
        import sys
        def enter(name, fallback):
            data = jarvis_proc.check_output([sys.executable,"-B","-X","utf8","-m","app.memory_tree",
                "--db-path",str(ledger.ledger_path(self.d.base)), "record", "-d","ledger",name,
                "--item",name,"--concept","coffee_shop","--suggested-category",fallback,
                "--amount","39.17","--json"],env=dict(os.environ,PYTHONUTF8="1"))
            return json.loads(data)
        for i, name in enumerate(("蓝鸟", "星湾")):
            row = enter(name,"餐饮")
            with ledger.book(self.d.base) as engine, mock.patch("app.ledger_habits.time.time",
                                                               return_value=time.time()-86400*(2-i)):
                ledger.revise(engine,row["uid"],category="饮品",old_category="餐饮")
        row = enter("Rook","餐饮")
        self.assertEqual((row["category"], row["direction"], row["amount"]), ("饮品","expense",39.17))
        self.assertIn("饮品",self.d.submit("蓝鸟16元"))
        self.d.send.assert_not_called()
