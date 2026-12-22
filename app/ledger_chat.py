"""Unambiguous personal cash shorthand. All other turns continue through normal intent routing."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import date, timedelta
import json
import re
import sqlite3
import time
import unicodedata

from app import personal_ledger as ledger
from app import ledger_habits as habits
from app.memory_tree import money_cents, parse_reference_date
from core.i18n import get_lang
from core.triage_guard import _normalize

# Full-message grammar only. A bare number, quantity, quoted example, question or plan is not a payment.
_MONEY = re.compile(
    r"(?P<date>今天|昨天|前天)?\s*(?P<explicit>记账|记一笔|记笔账|再记一笔|/ledger )?\s*"
    r"(?P<label>[\u4e00-\u9fffA-Za-z]{0,12}?)\s*(?P<direction>支出|消费|花了|付了|收入|进账|到账|收款)?\s*"
    r"(?P<sign>[-+−])?\s*(?P<prefix>[¥$£])?\s*(?P<value>[0-9]+(?:\.[0-9]+)?)\s*"
    r"(?P<suffix>元钱?|块钱?|美元|美金|英镑|人民币|CNY|USD|GBP)?[。!]?", re.I)
# Ambiguity in the *surrounding action* belongs to the model, never to a guessed transaction.
_AMBIGUOUS = re.compile(
    r"不|没|吗|呢|几|多少|怎么|什么|谁|哪|为什么|是否|请|说|假如|如果|可能|预计|大概|"
    r"打算|要|想|准备|预[算计付]|应该|能|需要|明天|后天|下[周月年]|计划|提醒|待办|备忘|"
    r"改|撤|删|查|统计|合计|共计|一共|总计|剩|余额|限额|上限|价格|标价|报价|原价|单价|"
    r"优惠|折扣|每|还款|借|欠|代付|垫|分摊|报销|退|返|转[账入出]|AA|充值|提现|"
    r"比|最多|至少|支出|收入|消费|花了|付了|到账|进账|收款|美元|英镑|日元|港币|欧元|USD|GBP", re.I)
_CURRENCY = {"¥":"CNY", "元":"CNY", "元钱":"CNY", "人民币":"CNY", "块":"CNY", "块钱":"CNY",
             "$":"USD", "美元":"USD", "美金":"USD", "£":"GBP", "英镑":"GBP"}
_CATEGORIES = {
    "餐饮": ("早餐", "早饭", "午餐", "午饭", "晚餐", "晚饭", "咖啡", "奶茶", "雪糕", "外卖", "水果"),
    "交通": ("地铁", "打车", "公交", "出租车", "停车", "加油"),
    "居家": ("房租", "水费", "电费", "燃气费", "物业费"),
    "日用": ("超市", "日用品", "快递", "理发"),
}
_PERIOD = re.compile(r"(?:查一下|看看|查看|查)?(本月|这个月|上月|上个月|今年|去年|上年|20[0-9]{2}(?:-[0-9]{2})?)"
                     r"(?:的)?(?:收支|账单|账本|开销|支出|花了多少(?:钱)?|收支报告|记账月报|记账年报)[?。!]?")
_REVISE = re.compile(r"(?:把)?(?:刚才那笔|上一笔(?:账)?|刚才的记账)改[成为]\s*([0-9]+(?:\.[0-9]+)?)\s*(元|块钱?)?[。!]?")
_UNDO = {"撤销上一笔", "撤销上一笔账", "撤销记账", "撤销刚才那笔", "撤销上一笔记账", "/ledger undo"}


def quick_entry(text, today, *, probe=False):
    match = _MONEY.fullmatch(text)
    if not match:
        return None
    label = match["label"]
    direction = match["direction"]
    if _AMBIGUOUS.search(label):
        return None
    explicit = match["explicit"]
    sign = match["sign"]
    income = direction in {"收入", "进账", "到账", "收款"}
    if direction and sign and (sign == "+") != income:
        return None
    # For implicit expenses require a known item. "比上次多15块" is not an expense.
    category = next((k for k, names in _CATEGORIES.items() if label in names), "")
    if not (direction or sign) and label in {"工资", "奖金", "兼职", "利息", "分红", "红包"}:
        return None
    if not (direction or sign or explicit or category or (probe and label)):
        return None
    if sign and label and not direction and not explicit:
        return None
    if not (explicit or direction or match["prefix"] or match["suffix"]):
        return None
    if label and direction and not (probe or explicit or category or label in {
            "我", "微信", "支付宝", "现金", "银行卡", "工资", "奖金", "兼职"}):
        return None
    prefix, suffix = match["prefix"], (match["suffix"] or "").upper()
    currency = _CURRENCY.get(suffix, suffix) or _CURRENCY.get(prefix, "CNY")
    if prefix and _CURRENCY[prefix] != currency:
        return None
    day = today - timedelta(days={"昨天":1, "前天":2}.get(match["date"], 0))
    kind = "income" if income or sign == "+" else "expense"
    if kind == "income":
        category = ""
    return dict(content=label or ("收入" if kind == "income" else "支出"), direction=kind,
                category=category, currency=currency, event_date=day.isoformat(), amount=match["value"])


def _item(entry):
    if entry["direction"] != "expense" or entry["content"] in {
            "微信", "我", "支出", "支付宝", "银行卡", "现金"}:
        return ""
    return habits.noun(entry["content"])


def bind_observation(args, user_text, env):
    """Only the trusted dispatcher can attest a matching, whole-turn short purchase."""
    if not user_text or not isinstance(user_text, str):
        args.pop("item", None)
        return
    text = unicodedata.normalize("NFKC", user_text.strip())
    if "item" in args and habits.noun(args["item"]) not in text.casefold():
        args.pop("item")
    if len(text) > 52 or "\n" in text or args.get("direction") != "expense" or not args.get("amount"):
        return
    entry = quick_entry(text, date.today(), probe=True)
    if not entry or not _item(entry) or entry["currency"] != args.get("currency", "CNY"):
        return
    if (_item(entry) == habits.noun(args.get("item")) and _item(entry) in args["text"].casefold()
            and money_cents(entry["amount"]) == money_cents(args["amount"])):
        env["JARVIS_LEDGER_SHORT_ITEM"] = _item(entry)


def capture_receipt(turn, output):
    """Bind only one successful structured write. A batch has no unambiguous 'last'."""
    try:
        row = json.loads(output)
        if not isinstance(row, dict) or row.get("drawer") != "ledger" or not row.get("ok"):
            return
        data = {key: row[key] for key in ("content", "direction", "currency", "event_date", "category")}
        data["structured"] = True
        cents = money_cents(row["amount"])
        data["amount"] = f"{cents // 100}.{cents % 100:02d}"
        turn.cash_receipt = None if hasattr(turn, "cash_receipt") else (row["uid"], time.monotonic(), data)
    except (KeyError, TypeError, ValueError):
        turn.cash_receipt = None


def parse(text, today):
    text = unicodedata.normalize("NFKC", text.strip())
    if edit := re.fullmatch(r"(?:把)?(?:上一笔|刚才那笔)(?:的)?(?:分类改成|归到|归为|算作)\s*([\w -]{1,32})[。!]?", text):
        if (category := habits.category_name(edit[1])) and not _AMBIGUOUS.search(category):
            return "category", category
    if text.rstrip("。!") in _UNDO:
        return "undo", None
    if adjust := _REVISE.fullmatch(text):
        return "revise", adjust.groups()
    aliases = {"账本": "本月", "记账月报": "本月", "记账年报": "今年", "/ledger": "本月"}
    period = _PERIOD.fullmatch(text)
    if period or text in aliases:
        label = period[1] if period else aliases[text]
        last_month, last_year = ledger.due_periods(today)
        return "report", {"本月":today.isoformat()[:7], "这个月":today.isoformat()[:7],
                          "上月":last_month, "上个月":last_month, "今年":str(today.year),
                          "去年":last_year, "上年":last_year}.get(label, label)
    if entry := quick_entry(text, today):
        return "record", entry
    return None


def _execute(command, base, engine, today, channel, text):
    action, data = command
    en = get_lang(base) == "en"
    if not ledger.enabled(base):
        if action == "probe":
            return None
        return "Ledger is disabled." if en else "记忆抽屉已停用，未读写账本。"
    last = getattr(channel, "cash_receipt", None)
    now = time.monotonic()
    if action in ("undo", "revise", "category") and (not last or now - last[1] > 600):
        return ("Select the entry in Overview → Ledger." if en else
                "没有可确认的近期快记。请在总览的「账本」里选择对应记录。")
    probing = action == "probe"
    with ledger.book(base, engine) as store, (store._lock if probing else nullcontext()), \
            (store._conn if probing else nullcontext()):
        if action == "report":
            result = ledger.report(store, data)
            return ledger.describe(result, en=en)
        if action in ("undo", "revise", "category"):
            uid, _, old = last
            if action == "revise" and old.get("structured") and re.search(r"\d", old["content"]):
                return ("Undo and record again to keep the original description consistent." if en else
                        "这笔描述里也有数字。请撤销后按正确金额重记，避免金额和原文不一致。")
            if action == "revise" and data[1] and old["currency"] != "CNY":
                return "Currency mismatch." if en else "币种和上一笔不一致，未改动。"
            cents = money_cents(data[0]) if action == "revise" else None
            try:
                row = ledger.revise(store, uid, cents=cents, reference_date=today,
                                    category=data if action == "category" else None,
                                    expected=(old["event_date"], money_cents(old["amount"])),
                                    old_category=old["category"])
            except LookupError:
                channel.cash_receipt = None
                return "Entry already changed." if en else "这笔已变化，请在账本核对。"
            if action == "category":
                channel.cash_receipt = (uid, now, dict(old, category=data))
                return f"{row['content']} · {row['category'] or '—'} → {data}"
            before = ledger.money(money_cents(row["amount"]), row["currency"])
            if cents is None:
                channel.cash_receipt = None
                return ("Undone" if en else "已撤销") + f" · {row['content']} {before}"
            channel.cash_receipt = (uid, now, dict(old, amount=f"{cents // 100}.{cents % 100:02d}"))
            return f"{row['content']} · {before} → {ledger.money(cents, row['currency'])}"
        item = _item(data)
        if action == "probe":
            # Check and insert under the same write lock. An undo may have just removed evidence.
            store._conn.execute("BEGIN IMMEDIATE")
            if not habits.familiar(store._conn, item, data["currency"]):
                channel.cash_receipt = None
                return None
        cents = money_cents(data["amount"])
        data["amount"] = f"{cents // 100}.{cents % 100:02d}"
        if (last and now - last[1] < 15 and all(data[k] == last[2][k] for k in data if k != "category")
                and "再记一笔" not in text):
            return ("Already recorded. Use a new entry to repeat." if en else
                    "刚记过相同的一笔，没有重复入账。确实是第二笔时，请在原话前加「再记一笔」。")
        features = habits.Features(item, shorthand=True, local=True) if item else None
        row = store.record_entry("ledger", reference_date=today, features=features, **data)
        data["category"] = row["category"]
        channel.cash_receipt = (row["uid"], now, data)
        sign = "+" if row["direction"] == "income" else "−"
        stamp = "" if row["event_date"] == today.isoformat() else row["event_date"] + " · "
        label = " · " + row["category"] if row["category"] else ""
        return (("Saved" if en else "已记") + f" · {stamp}{row['content']}  {sign}{ledger.money(cents, row['currency'])}{label}")


async def local_reply(channel, base, raw, original, header, wrapper, engine, ref):
    if channel.name not in ("desktop", "mobile") or len(raw) > 240:
        return None
    if wrapper and (channel.name != "mobile" or not wrapper.startswith("【来源：远程移动入口")
                    or wrapper.count("\n") != 1 or not wrapper.endswith("】\n")):
        return None
    text = raw.strip()[len(wrapper):]
    if not text or original.strip() != text or len(text) > 52 or "\n" in text or header.strip() != _normalize(text):
        return None
    today = parse_reference_date(ref)
    command = parse(text, today)
    if not command:
        entry = quick_entry(unicodedata.normalize("NFKC", text), today, probe=True)
        if not entry or not _item(entry) or (engine is None and not ledger.ledger_path(base).is_file()):
            channel.cash_receipt = None
            return None
        command = "probe", entry
    from app import task_path
    task_path.tool("memory_drawer", command[0])
    try:
        return await asyncio.to_thread(_execute, command, base, engine, today, channel, text)
    except ValueError:
        task_path.fault("blocked")
        return "未处理，请检查金额、币种或日期。金额须大于零且最多两位小数。"
    except (OSError, OverflowError, RuntimeError, sqlite3.Error):
        task_path.fault()
        return "暂时无法核对本机账本，请稍后在总览确认记录后再试。"
