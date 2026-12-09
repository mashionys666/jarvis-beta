"""Private annual reminders and built-in Chinese holidays."""

from __future__ import annotations

import argparse
import calendar as gregorian
import json
import sys
from datetime import date, timedelta
from itertools import accumulate
from pathlib import Path
from uuid import uuid4

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.file_store import file_lock, read_json, write_json
from core.i18n import get_lang, t
from core.paths import get_data_dir, require_plain_path

KINDS = ("birthday", "anniversary", "memorial", "custom")
RELATIONS = ("self", "partner", "mother", "father", "family", "friend", "work", "other")
CALENDARS = ("solar", "lunar")
COUPLE_MODES = ("auto", "on", "off")
STORE_PATH = Path("memory/special_dates.json")

_LUNAR_INFO = (
    0x04bd8, 0x04ae0, 0x0a570, 0x054d5, 0x0d260, 0x0d950, 0x16554, 0x056a0, 0x09ad0, 0x055d2,
    0x04ae0, 0x0a5b6, 0x0a4d0, 0x0d250, 0x1d255, 0x0b540, 0x0d6a0, 0x0ada2, 0x095b0, 0x14977,
    0x04970, 0x0a4b0, 0x0b4b5, 0x06a50, 0x06d40, 0x1ab54, 0x02b60, 0x09570, 0x052f2, 0x04970,
    0x06566, 0x0d4a0, 0x0ea50, 0x06e95, 0x05ad0, 0x02b60, 0x186e3, 0x092e0, 0x1c8d7, 0x0c950,
    0x0d4a0, 0x1d8a6, 0x0b550, 0x056a0, 0x1a5b4, 0x025d0, 0x092d0, 0x0d2b2, 0x0a950, 0x0b557,
    0x06ca0, 0x0b550, 0x15355, 0x04da0, 0x0a5b0, 0x14573, 0x052b0, 0x0a9a8, 0x0e950, 0x06aa0,
    0x0aea6, 0x0ab50, 0x04b60, 0x0aae4, 0x0a570, 0x05260, 0x0f263, 0x0d950, 0x05b57, 0x056a0,
    0x096d0, 0x04dd5, 0x04ad0, 0x0a4d0, 0x0d4d4, 0x0d250, 0x0d558, 0x0b540, 0x0b6a0, 0x195a6,
    0x095b0, 0x049b0, 0x0a974, 0x0a4b0, 0x0b27a, 0x06a50, 0x06d40, 0x0af46, 0x0ab60, 0x09570,
    0x04af5, 0x04970, 0x064b0, 0x074a3, 0x0ea50, 0x06b58, 0x05ac0, 0x0ab60, 0x096d5, 0x092e0,
    0x0c960, 0x0d954, 0x0d4a0, 0x0da50, 0x07552, 0x056a0, 0x0abb7, 0x025d0, 0x092d0, 0x0cab5,
    0x0a950, 0x0b4a0, 0x0baa4, 0x0ad50, 0x055d9, 0x04ba0, 0x0a5b0, 0x15176, 0x052b0, 0x0a930,
    0x07954, 0x06aa0, 0x0ad50, 0x05b52, 0x04b60, 0x0a6e6, 0x0a4e0, 0x0d260, 0x0ea65, 0x0d530,
    0x05aa0, 0x076a3, 0x096d0, 0x04afb, 0x04ad0, 0x0a4d0, 0x1d0b6, 0x0d250, 0x0d520, 0x0dd45,
    0x0b5a0, 0x056d0, 0x055b2, 0x049b0, 0x0a577, 0x0a4b0, 0x0aa50, 0x1b255, 0x06d20, 0x0ada0,
    0x14b63, 0x09370, 0x049f8, 0x04970, 0x064b0, 0x168a6, 0x0ea50, 0x06aa0, 0x1a6c4, 0x0aae0,
    0x092e0, 0x0d2e3, 0x0c960, 0x0d557, 0x0d4a0, 0x0da50, 0x05d55, 0x056a0, 0x0a6d0, 0x055d4,
    0x052d0, 0x0a9b8, 0x0a950, 0x0b4a0, 0x0b6a6, 0x0ad50, 0x055a0, 0x0aba4, 0x0a5b0, 0x052b0,
    0x0b273, 0x06930, 0x07337, 0x06aa0, 0x0ad50, 0x14b55, 0x04b60, 0x0a570, 0x054e4, 0x0d160,
    0x0e968, 0x0d520, 0x0daa0, 0x16aa6, 0x056d0, 0x04ae0, 0x0a9d4, 0x0a2d0, 0x0d150, 0x0f252,
    0x0d520,
)
_LUNAR_EPOCH = date(1900, 1, 31)
_YEAR_OFFSETS = tuple(accumulate(
    (348 + (mask & 0xFFF0).bit_count() + (29 + (mask >> 16) if mask & 15 else 0)
     for mask in _LUNAR_INFO), initial=0,
))


def _integer(name: str, value: int, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}.")
    return value


def _lunar_mask(year: int) -> int:
    return _LUNAR_INFO[_integer("lunar year", year, 1900, 2100) - 1900]


def leap_month_of_year(year: int) -> int:
    return _lunar_mask(year) & 15


def leap_days(year: int) -> int:
    return 29 + (_lunar_mask(year) >> 16) if leap_month_of_year(year) else 0


def lunar_to_solar(lunar_year: int, month: int, day: int, *, leap_month: bool = False) -> date:
    """Resolve a lunar date, using the regular month when its leap month is absent."""
    mask = _lunar_mask(lunar_year)
    _integer("month", month, 1, 12)
    _integer("day", day, 1, 30)
    actual_leap = leap_month_of_year(lunar_year)
    month_lengths = [29 + bool(mask & (0x10000 >> m)) for m in range(1, 13)]
    offset = _YEAR_OFFSETS[lunar_year - 1900] + sum(month_lengths[:month - 1])
    days = month_lengths[month - 1]
    if 0 < actual_leap < month:
        offset += leap_days(lunar_year)
    elif leap_month and actual_leap == month:
        offset += days
        days = leap_days(lunar_year)
    return _LUNAR_EPOCH + timedelta(days=offset + min(day, days) - 1)


def qingming_date(year: int) -> date:
    _integer("year", year, 1900, 2100)
    y = year % 100
    day = int(y * 0.2422 + (4.81 if year >= 2000 else 5.59))
    return date(year, 4, day - ((y - 1) // 4 if year < 2000 and y else y // 4))


def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    _integer("weekday", weekday, 0, 6)
    _integer("n", n, 1, 5)
    first = date(year, month, 1)
    return first.replace(day=1 + (weekday - first.weekday()) % 7 + 7 * (n - 1))


# Calendar rules and relationship policies are shared by both locales.
_HOLIDAYS = {
    "new_year": ("solar", 1, 1, "other"),
    "lunar_new_year_eve": ("lunar", 1, 1, "other"),
    "spring_festival": ("lunar", 1, 1, "other"),
    "lantern_festival": ("lunar", 1, 15, "other"),
    "qingming": ("solar", 4, 1, "other"),
    "dragon_boat": ("lunar", 5, 5, "other"),
    "mid_autumn": ("lunar", 8, 15, "other"),
    "double_ninth": ("lunar", 9, 9, "other"),
    "national_day": ("solar", 10, 1, "other"),
    "mothers_day": ("solar", 5, 1, "mother"),
    "fathers_day": ("solar", 6, 1, "father"),
    "valentine": ("solar", 2, 14, "partner"),
    "day_520": ("solar", 5, 20, "partner"),
    "qixi": ("lunar", 7, 7, "partner"),
}


def _load(path: Path) -> dict:
    data = read_json(path, {"schema_version": 1, "prefs": {}, "items": []})
    if data.get("schema_version") != 1 or not isinstance(data.get("items"), list) or not isinstance(data.get("prefs"), dict):
        raise ValueError("Invalid special dates store.")
    data["prefs"] = {"builtins_enabled": True, "couple_holidays": "auto", "muted_holidays": [], **data["prefs"]}
    return data


def _builtin_entries(prefs: dict, items: list[dict], lang: str):
    if not prefs["builtins_enabled"]:
        return
    enabled = [item for item in items if item["enabled"]]
    memorials = {item["relation"] for item in enabled if item["kind"] == "memorial"}
    couple = prefs["couple_holidays"]
    romantic = couple == "on" or (couple == "auto" and any(
        item["relation"] == "partner" and item["kind"] != "memorial" for item in enabled
    ))
    for key, (calendar, month, day, relation) in _HOLIDAYS.items():
        if (key in prefs["muted_holidays"] or (relation == "partner" and not romantic)
                or (relation in {"mother", "father"} and relation in memorials)):
            continue
        yield dict(id=key, title=t(f"special_dates.{key}", lang), calendar=calendar, month=month, day=day, year=0,
                   kind="holiday", relation=relation, leap_month=False, enabled=True,
                   lead_days=[7, 3, 0] if relation == "partner" else [3, 0],
                   ack_occurrence=prefs.get("holiday_acks", {}).get(key, ""))


def _next_occurrence(item: dict, today: date) -> date | None:
    lunar = item["calendar"] == "lunar"
    key = item["id"] if item["kind"] == "holiday" else ""
    month, day = item["month"], item["day"]
    first = max(today.year - lunar, item["year"], 1900 if lunar else 1)
    last = min(max(today.year + 1, item["year"]), 2100 if lunar else 9999)
    for year in range(first, last + 1):
        if lunar:
            occurrence = lunar_to_solar(year, month, day, leap_month=item["leap_month"])
            if key == "lunar_new_year_eve":
                occurrence -= timedelta(days=1)
        elif key == "qingming":
            if not 1900 <= year <= 2100:
                continue
            occurrence = qingming_date(year)
        elif key in {"mothers_day", "fathers_day"}:
            occurrence = nth_weekday_of_month(year, month, 6, 2 if key == "mothers_day" else 3)
        else:
            occurrence = date(year, month, min(day, gregorian.monthrange(year, month)[1]))
        if occurrence >= today:
            return occurrence
    return None


def _resolved(item: dict, today: date, base: Path, lang: str) -> dict:
    occurrence = _next_occurrence(item, today)
    delta = (occurrence - today).days if occurrence else None
    builtin = item["kind"] == "holiday"
    result = {**item, "event_key": f"{'holiday' if builtin else 'item'}:{item['id']}",
              "occurrence_date": occurrence.isoformat() if occurrence else None, "days_until": delta,
              "delta": delta, "builtin": builtin}
    if "note" in item:
        from scripts.memory_index import redact_secrets

        result["note"] = redact_secrets(item["note"])
    if delta is not None:
        kind, relation = item["kind"], item["relation"]
        if kind == "memorial":
            style = "memorial"
        elif relation == "partner" and kind in {"birthday", "anniversary", "holiday"}:
            style = "partner"
        elif relation in {"mother", "father"}:
            style = "parent"
        elif relation == "self" and kind == "birthday":
            style = "self"
        elif builtin:
            style = "reunion" if item["id"] in {"lunar_new_year_eve", "spring_festival", "dragon_boat", "mid_autumn"} else "holiday"
        else:
            style = "general"
        timing = "today" if delta == 0 else "ahead"
        if style in {"partner", "parent"} and delta >= 5:
            timing = "early"
        result["butler_hint"] = t(f"special_dates.{style}_{timing}", lang, data_dir=base,
                                  title=item["title"], delta=delta)
    return result


def _upcoming(data: dict, today: date, base: Path, lang: str, horizon: int) -> list[dict]:
    entries = [item for item in data["items"] if item["enabled"]]
    entries.extend(_builtin_entries(data["prefs"], data["items"], lang))
    results = [_resolved(item, today, base, lang) for item in entries]
    return sorted((item for item in results if item["delta"] is not None and item["delta"] <= horizon),
                  key=lambda item: (item["delta"], item["title"].casefold(), item["event_key"]))


def collect_due_special_dates(today: date | None = None, *, data_dir: Path | None = None,
                              horizon_days: int = 30) -> list[dict]:
    """Return the next occurrence per enabled date within the inclusive horizon."""
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    data = _load(require_plain_path(base / STORE_PATH))
    return _upcoming(data, today or date.today(), base, get_lang(base), horizon_days)


def _is_due(item: dict) -> bool:
    return item["delta"] in item["lead_days"] and item["ack_occurrence"] != item["occurrence_date"]


def collect_due_alerts(today: date | None = None, *, data_dir: Path | None = None) -> list[dict]:
    return [item for item in collect_due_special_dates(today, data_dir=data_dir) if _is_due(item)]


def _choice(name: str, value: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ValueError(f"{name} must be one of {', '.join(choices)}.")
    return value


def _bool(name: str, value: bool) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a boolean.")
    return value


def _lead_days(value, kind: str, relation: str) -> list[int]:
    if value is None:
        return [7, 3, 0] if kind == "anniversary" or relation in {"partner", "mother", "father"} else [3, 0]
    if isinstance(value, str):
        try:
            value = [int(day.strip()) for day in value.split(",")] if value.strip() else []
        except ValueError:
            raise ValueError("lead_days must contain integers.") from None
    if not isinstance(value, list):
        raise ValueError("lead_days must be a list or comma-separated integers.")
    stages = sorted({_integer("lead_days", day, 0, 30) for day in value}, reverse=True)
    if len(stages) > 5:
        raise ValueError("lead_days supports at most five stages.")
    return stages


def _upsert(items: list[dict], *, title: str, month: int, day: int, calendar: str = "solar",
            kind: str = "custom", relation: str = "other", year: int = 0, leap_month: bool = False,
            lead_days=None, note: str = "") -> dict:
    title = title.strip() if isinstance(title, str) else ""
    if not title or len(title) > 200 or not title.isprintable():
        raise ValueError("title must be a single line of 1..200 characters.")
    _choice("calendar", calendar, CALENDARS)
    _choice("kind", kind, KINDS)
    _choice("relation", relation, RELATIONS)
    _integer("month", month, 1, 12)
    _integer("day", day, 1, 30 if calendar == "lunar" else gregorian.monthrange(2000, month)[1])
    if type(year) is not int or year != 0:
        _integer("year", year, 1900, 2100)
    _bool("leap_month", leap_month)
    if not isinstance(note, str) or len(note) > 2000:
        raise ValueError("note must be text up to 2000 characters.")
    existing = next((item for item in items if (item["title"].casefold(), item["calendar"], item["month"], item["day"])
                     == (title.casefold(), calendar, month, day)), None)
    record = dict(title=title, kind=kind, relation=relation, calendar=calendar, month=month, day=day, year=year,
                  leap_month=leap_month, lead_days=_lead_days(lead_days, kind, relation), note=note, enabled=True)
    if existing is not None:
        existing.update(record)
        return existing
    record.update(id=uuid4().hex[:8], ack_occurrence="")
    items.append(record)
    return record


def _match(target: str, entries: list[dict]) -> dict:
    query = target.strip().casefold() if isinstance(target, str) else ""
    if not query:
        raise ValueError("A special date or holiday target is required.")
    for item in entries:
        if query in {item["id"], item.get("event_key")}:
            return item
    exact, partial = [], []
    for item in entries:
        names = [item["title"].casefold()]
        if item["kind"] == "holiday":
            names.extend(t(f"special_dates.{item['id']}", lang).casefold() for lang in ("zh-CN", "en"))
        if query in names:
            exact.append(item)
        elif any(query in name for name in names):
            partial.append(item)
    matches = exact or partial
    if len(matches) != 1:
        raise ValueError("Special date target is ambiguous." if matches else "No matching special date.")
    return matches[0]


def _mutate(action: str, data: dict, today: date, base: Path, lang: str, args: dict) -> dict:
    items, prefs = data["items"], data["prefs"]
    if action == "add":
        item = _resolved(_upsert(items, **args), today, base, lang)
        return {"item": item, "occurrence_date": item["occurrence_date"], "days_until": item["days_until"]}
    if action == "remove":
        item = _match(args.get("target"), items)
        items.remove(item)
        return {"id": item["id"], "title": item["title"]}
    if action == "ack":
        entries = _upcoming(data, today, base, lang, 35)
        if args.get("due_only"):
            entries = [item for item in entries if _is_due(item)]
        item = _match(args.get("target"), entries)
        occurrence = item["occurrence_date"]
        if item["builtin"]:
            prefs.setdefault("holiday_acks", {})[item["id"]] = occurrence
        else:
            next(saved for saved in items if saved["id"] == item["id"])["ack_occurrence"] = occurrence
        return {"id": item["id"], "title": item["title"], "ack_occurrence": occurrence}
    if action == "mute_holiday":
        candidates = [dict(id=key, title=t(f"special_dates.{key}", lang), kind="holiday") for key in _HOLIDAYS]
        key = _match(args.get("holiday"), candidates)["id"]
        muted = set(prefs["muted_holidays"])
        (muted.add if _bool("muted", args.get("muted", True)) else muted.discard)(key)
        prefs["muted_holidays"] = sorted(muted)
    elif action == "set_prefs":
        if args.get("builtins_enabled") is not None:
            prefs["builtins_enabled"] = _bool("builtins_enabled", args["builtins_enabled"])
        if args.get("couple_holidays") is not None:
            prefs["couple_holidays"] = _choice("couple_holidays", args["couple_holidays"], COUPLE_MODES)
    else:
        raise ValueError("Unknown special dates action.")
    return {"prefs": prefs}


def manage_special_dates(action: str, *, data_dir: Path | None = None, **kwargs) -> dict:
    """Read or atomically update the private store, returning redacted results."""
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    path = require_plain_path(base / STORE_PATH)
    today, lang = kwargs.pop("today", None) or date.today(), get_lang(base)
    action = action.replace("-", "_")
    if action in {"list", "upcoming"}:
        data = _load(path)
        if action == "upcoming":
            days = _integer("days", kwargs.get("days", 45), 1, 366)
            return {"ok": True, "items": _upcoming(data, today, base, lang, days)}
        return {"ok": True, "prefs": data["prefs"],
                "items": [_resolved(item, today, base, lang) for item in data["items"]]}

    with file_lock(require_plain_path(path.with_suffix(".lock"))):
        data = _load(path)
        before = json.dumps(data, sort_keys=True)
        result = _mutate(action, data, today, base, lang, kwargs)
        if json.dumps(data, sort_keys=True) != before:
            write_json(path, data)
            from core.schedule.outbox_sync import cancel_special_dates_outbox

            cancel_special_dates_outbox(base)
    return {"ok": True, **result}


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage special dates and holiday reminders.")
    actions = parser.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add")
    add.add_argument("--title", required=True)
    for field in ("month", "day"):
        add.add_argument(f"--{field}", type=int, required=True)
    for field, choices in (("calendar", CALENDARS), ("kind", KINDS), ("relation", RELATIONS)):
        add.add_argument(f"--{field}", choices=choices, default=argparse.SUPPRESS)
    add.add_argument("--year", type=int, default=0)
    add.add_argument("--leap-month", action="store_true")
    add.add_argument("--lead-days")
    add.add_argument("--note", default="")
    actions.add_parser("list")
    actions.add_parser("upcoming").add_argument("--days", type=int, default=45)
    for action in ("ack", "remove"):
        actions.add_parser(action).add_argument("--target", required=True)
    mute = actions.add_parser("mute-holiday")
    mute.add_argument("--holiday", required=True)
    mute.add_argument("--unmute", dest="muted", action="store_false")
    prefs = actions.add_parser("set-prefs")
    prefs.add_argument("--couple-holidays", choices=COUPLE_MODES)
    prefs.add_argument("--builtins", choices=("on", "off"))
    args = vars(parser.parse_args())
    if (builtins := args.pop("builtins", None)) is not None:
        args["builtins_enabled"] = builtins == "on"
    try:
        print(json.dumps(manage_special_dates(**args), ensure_ascii=False))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
