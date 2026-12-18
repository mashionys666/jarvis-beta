"""Real local drawer, fake provider frames, synthetic money only."""
import asyncio
from datetime import date, datetime
import http.client
import json
import os
import threading
from types import SimpleNamespace
from unittest import mock

from app import backends, ledger_chat as chat, personal_ledger as ledger, plan_scheduler
from app import test_action_integration as integration, test_desktop_recovery as desktop, tools
from app.memory_tree import money_cents
from app import test_v110_vault_cockpit as cockpit_fixture
from core.bg_tasks import drain_bg_notifications
from core.triage_guard import _normalize

TODAY = date(2026, 12, 18)


class Chat(integration.Isolated):
    def setUp(self):
        self.desktop = desktop.Recovery()
        self.addCleanup(self.desktop.doCleanups)
        self.desktop.setUp()
        self.base = self.desktop.base
        self.desktop.orch._memory_tree_ref_date = TODAY.isoformat()
        self.enterContext(mock.patch.dict(os.environ, JARVIS_LANG="zh-CN"))

    def test_no_provider_for_shorthand_and_receipts(self):
        send = self.desktop.submit
        self.assertIn("15.00", send("微信支出15块"))
        self.assertIn("15.00", send("-15块"))
        self.assertIn("25.00", send("雪糕25块"))
        self.assertIn("重复", send("雪糕25.00元"))
        self.assertIn("19.80", send("上一笔改成19.8元"))
        self.assertIn("49.80", send("本月开销"))
        self.assertIn("撤销", send("撤销上一笔"))
        self.assertIn("30.00", send("本月账单"))
        self.assertIn("近期快记", send("撤销上一笔"))
        backends.decide_route.assert_not_called()
        self.desktop.send.assert_not_called()
        with ledger.book(self.base) as engine:
            self.assertEqual(ledger.report(engine, "2026")["count"], 2)
            self.assertEqual(engine._conn.execute("SELECT COUNT(*) FROM drawer_entries_fts").fetchone()[0], 2)
            self.assertEqual(engine._conn.execute("SELECT COUNT(*) FROM ledger_revisions").fetchone()[0], 2)

    def test_mobile_orchestrator_isolated_receipt(self):
        reply = []
        done = threading.Event()
        self.desktop.orch.submit("【来源：远程移动入口（测试）】\n微信支出15块",
                                 lambda value: (reply.append(value), done.set()), lambda err: done.set(),
                                 channel="mobile")
        self.assertTrue(done.wait(5))
        self.assertIn("15.00", reply[0])
        self.assertIn("近期快记", self.desktop.submit("撤销上一笔"))
        self.assertIn("15.00", self.desktop.submit("本月账单"))
        self.desktop.send.assert_not_called()

    def test_ambiguous_dialogue_reaches_normal_route(self):
        self.desktop.send.side_effect = ["Clarify the split", "Price comparison"]
        self.assertIn("Clarify", self.desktop.submit("聚餐我垫付150元，三个人，分摊还没定，怎么记账？"))
        self.assertIn("Price", self.desktop.submit("雪糕25块贵不贵"))
        self.assertEqual(self.desktop.send.call_count, 2)
        self.assertEqual(ledger.cockpit(self.base, {"period": "2026"})[1]["count"], 0)

    def test_model_tool_records_only_resolved_personal_share(self):
        args = {"action":"record", "drawer":"ledger", "text":"聚餐个人实付", "amount":"50.00",
                "date":"2026-12-18", "direction":"expense", "currency":"CNY", "category":"餐饮"}
        self.assertFalse(tools.execute_structured_tool("memory_drawer", args, data_dir=self.base, tainted=True)["ok"])
        frame = {"choices":[{"message":{"tool_calls":[{"type":"function", "id":"one", "function":{
            "name":"memory_drawer", "arguments":json.dumps(args)}}]}}]}
        self.desktop.send.side_effect = [frame, "Share recorded"]
        self.assertIn("Share", self.desktop.submit("记账，聚餐三人平摊150元，已结清，只记我自己那份"))
        res = tools.execute_structured_tool("memory_drawer", {"action":"report", "period":"2026-12"}, data_dir=self.base)
        self.assertTrue(res["ok"], res)
        self.assertIn("50.00", res["output"])
        self.assertEqual(ledger.cockpit(self.base, {"period":"2026"})[1]["currencies"][0]["expense"], 5000)


class Book(integration.Isolated):
    def test_safe_fast_path(self):
        for q in ("-15", "25块", "雪糕25", "我有15块", "比昨天多15块", "微信余额15元", "雪糕25块贵不贵",
                  "明天提醒我付15块", "微信转账15元", "付了15块退了3块", "退款到账19元", "外卖-2元",
                  "一共消费50元", "明天付了15块", "雪糕25块，打车16块", "收入-50元", "他微信支出15块",
                  "微信支出$15元", "还没付了15块", "今天如果支出15块", "垫付了50元", "微信支出15块？"):
            self.assertIsNone(chat.parse(q, TODAY), q)
        for q in ("昨天咖啡１８．５元", "−15块", "微信支出15块", "雪糕25块", "记一笔修鞋9块", "工资到账1234元"):
            self.assertEqual(chat.parse(q, TODAY)[0], "record", q)

    def test_mobile_boundaries_and_disable(self):
        ch = SimpleNamespace(name="mobile")
        t = "雪糕25块"
        def reply(wrapper, source=t):
            return asyncio.run(chat.local_reply(ch, self.base, wrapper+t, source, _normalize(t), wrapper, None, TODAY.isoformat()))
        self.assertIsNone(reply("quoted\n"))
        self.assertIsNone(reply("", "other"))
        with mock.patch.dict(os.environ, JARVIS_DISABLED_TOOLS="memory_drawer"):
            self.assertIn("disabled", reply(""))
            self.assertEqual(ledger.cockpit(self.base, {"period":"2026"})[0], 403)
        self.assertFalse(ledger.ledger_path(self.base).exists())
        with mock.patch.object(tools, "_available_tools", side_effect=AssertionError):
            self.assertIn("25.00", reply("【来源：远程移动入口】\n"))

    def test_invalid_amounts_and_multi_payment(self):
        for bad in ("-2", "0", "NaN", "1e2", "3.014", "Infinity", "10000000000"):
            with self.assertRaises(ValueError):
                money_cents(bad)
        with ledger.book(self.base) as engine:
            for text in ("花了1.005元", "收入32块退还1块", "支出", "买咖啡10块打车35块"):
                with self.assertRaises(ValueError, msg=text):
                    engine.record_entry("ledger", text)
            self.assertEqual(ledger.report(engine, "2026")["count"], 0)

    def test_full_period_separate_currencies_and_prior(self):
        with ledger.book(self.base) as engine:
            def add(day, text, **kw):
                engine.record_entry("ledger", text, event_date=day, **kw)
            add("2024-02-29","午饭18元")
            add("2025-12-31","晚饭10元")
            add("2026-01-01","咖啡0.1元", category="餐饮")
            add("2026-01-01","咖啡0.2元", category="餐饮")
            add("2026-01-31","工资 +9")
            add("2026-01-31","coffee $5")
            add("2026-02-01","地铁5元")
            add("2027-01-01","退房5元")
            self.assertEqual(ledger.report(engine, "2024-02")["count"], 1)
            jan, usd = ledger.report(engine, "2026-01")["currencies"]
            self.assertEqual((jan["expense"], jan["prior_expense"], jan["net"]), (30, 1000, 870))
            self.assertEqual((usd["currency"], usd["expense"]), ("USD", 500))
            self.assertEqual(jan["categories"], [{"name":"餐饮", "cents":30}])
            annual = ledger.report(engine, "2026")["currencies"][0]
            self.assertEqual((len(annual["months"]), annual["expense"], annual["prior_expense"]), (2, 530, 1000))
            for _ in range(41):
                add("2026-06-01","咖啡1元")
            result = ledger.report(engine, "2026", details=True)
            self.assertEqual((result["count"], len(result["entries"])), (46, 40))

    def test_cockpit_stale_receipt_and_undo(self):
        def api(**kw):
            return ledger.cockpit(self.base, {"period":"2026", **kw})
        self.assertEqual(api(period="../")[0], 400)
        self.assertEqual(api()[1]["count"], 0)
        self.assertFalse(ledger.ledger_path(self.base).exists())
        with ledger.book(self.base) as engine:
            uid = engine.record_entry("ledger", "公交", amount="3", reference_date=TODAY)["uid"]
            engine.record_entry("notes", "private note", reference_date=TODAY)
        self.assertNotIn("private note", str(api()))
        req = dict(withdraw=uid, date=TODAY.isoformat(), cents=300)
        self.assertEqual(api(**req, period="2025")[0], 400)
        self.assertEqual(api(**dict(req,cents=500))[0], 409)
        self.assertEqual(api(**req)[1]["count"], 0)
        self.assertEqual(api(**req)[0], 409)
        self.assertNotIn("公交", "".join(p.read_text(encoding="utf-8") for p in self.base.rglob("*.md")))

    def test_cockpit_locked_by_default(self):
        from scripts.cockpit_inbox_api import read_memory_tree_overview
        with ledger.book(self.base) as engine, mock.patch("app.memory_tree.has_active_default_engine", return_value=True), \
                mock.patch("app.memory_tree.get_default_engine", return_value=engine):
            engine.record_entry("ledger", "sensitive", amount=77.30, reference_date=TODAY)
            snapshot = read_memory_tree_overview()
            self.assertEqual(snapshot["total_entries"], 1)
            self.assertEqual(set(snapshot["drawers"][0]), {"drawer","label","entry_count"})
        web = cockpit_fixture.CockpitVaultAPITests()
        self.addCleanup(web.doCleanups)
        web.setUp()
        with ledger.book(web.data) as engine:
            engine.record_entry("ledger", "sensitive", amount=19, reference_date=TODAY)
        def post():
            conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=5)
            try:
                conn.request("POST", "/api/config/ledger", json.dumps({"period":"2026"}), web.headers)
                with conn.getresponse() as response:
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    return response.status, response.read()
            finally:
                conn.close()
        status, body = post()
        self.assertEqual(status, 401)
        self.assertNotIn(b"sensitive", body)
        web.unlock()
        status, body = post()
        self.assertEqual(status, 200)
        self.assertIn(b"sensitive", body)
        web.remote.assert_not_called()

    def test_scheduler_privacy_and_recovery(self):
        with ledger.book(self.base) as engine:
            uid = engine.record_entry("ledger", "sensitive", amount=37, reference_date=TODAY)["uid"]
        def tick(dt):
            plan_scheduler._ledger_tick(self.base, dt)
            return drain_bg_notifications(data_dir=self.base)
        self.assertFalse(tick(datetime(2027,1,1,8)))
        with mock.patch("core.bg_tasks.enqueue_bg_notification", side_effect=OSError):
            self.assertFalse(tick(datetime(2027,1,3,12)))
        items = tick(datetime(2027,1,3,12))
        self.assertEqual([r["id"] for r in items], ["ledger-report-2026-12", "ledger-report-2026"])
        self.assertNotIn("37", str(items))
        self.assertNotIn("sensitive", str(items))
        self.assertFalse(tick(datetime(2027,1,4,12)))
        with ledger.book(self.base) as engine:
            ledger.revise(engine, uid, cents=3130, reference_date=TODAY)
        self.assertIn("31.30", ledger.notice_text(items[0]["id"], self.base))
        self.assertFalse(tick(datetime(2027,2,1,9)))
