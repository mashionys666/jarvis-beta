"""Host-only action previews on the existing task journal. Never exposed as model tools."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
import json
import math
from pathlib import Path
from threading import Lock
import time

from app import desktop_actions, tools
from app.task_assist import Desk, todo_evidence
from core.task_context import compact, digest, identifier, require, text, unique
from core.task_continuity import Changed, Store, View
from core.todo_receipts import checksum, todo_body


@dataclass(frozen=True)
class Settings:
    """Two concrete adapters. The host, never a proposal, supplies the target and kind."""
    value: str | int
    title: str = ""
    tier: str = ""

    def __post_init__(self):
        if self.title:
            require(text(self.title, 100).isprintable() and self.title == self.title.strip())
            require(self.tier in ("soft", "hard") and type(self.value) is str)
            require(date.fromisoformat(self.value).isoformat() == self.value)
            todo_body(self.title, self.value, self.tier)
        else:
            require(self.title == self.tier == "" and type(self.value) is int and 1 <= self.value <= 366)

    @property
    def tool(self):
        return "todo_manage" if self.title else "special_dates"

    def arguments(self):
        if self.title:
            return dict(action="add", content=self.title, date=self.value, tier=self.tier)
        return dict(action="upcoming", days=self.value)

    def changed(self, op, value, tier=""):
        """Untrusted relative edit. Operands, original title and old values stay local."""
        require(tier in (("", "keep", "soft", "hard") if self.title else ("",)))
        if op == "keep" and value is None:
            new = self.value
        elif op == "shift" and type(value) is int and abs(value) <= 36600:
            if self.title:
                try:
                    new = (date.fromisoformat(self.value) + timedelta(days=value)).isoformat()
                except OverflowError as exc:
                    raise ValueError("Outside calendar") from exc
            else:
                new = self.value + value
        elif op == "scale" and not self.title and type(value) is int and 1 <= value <= 366:
            new = self.value * value
        elif op == "set":
            new = value
        else:
            raise ValueError("Unsupported edit")
        return replace(self, value=new, tier=tier if tier not in ("", "keep") else self.tier)

    def relative_to(self, base):
        require(self.title == base.title)
        days = ((date.fromisoformat(self.value)-date.fromisoformat(base.value)).days if self.title
                else self.value-base.value)
        return ("shift", days, self.tier if self.tier != base.tier else "")


@dataclass(frozen=True)
class Plan:
    family: str
    base: Settings
    edits: tuple = ()

    @property
    def key(self):
        return digest([identifier(self.family), self.base.tool, self.base.title])

    def rule_key(self, scope):
        require(scope in ("exact", "family"))
        return self.key if scope == "exact" else digest(["family", identifier(self.family), self.base.tool, 1])

    @property
    def current(self):
        require(len(self.edits) <= 32)
        item = self.base
        for op, value, tier in self.edits:
            item = item.changed(op, value, tier)
        return item

    def propose(self, fields, *, slot):
        """Decode one scoped proposal against the host-selected menu slot. Never dispatch."""
        require(type(fields) is dict and set(fields) == {"id", "op", "value", "tier"})
        require(type(slot) is int and 1 <= slot <= 24 and type(fields["id"]) is int)
        if fields == {"id": 0, "op": "hold", "value": None, "tier": ""}:
            return None
        require(fields["id"] == slot)
        return self.change(fields["op"], fields["value"], fields["tier"])

    def change(self, op, value, tier=""):
        self.current.changed(op, value, tier)
        require(len(self.edits) < 32)
        return replace(self, edits=self.edits+((op, value, tier),))

    def undo(self, index):
        """Replay later edits on the amended base. No external effects are reversed."""
        require(type(index) is int and 0 <= index < len(self.edits))
        plan = replace(self, edits=self.edits[:index]+self.edits[index+1:])
        plan.current  # invalid replay must not replace the old draft
        return plan

    def encode(self):
        identifier(self.family)
        self.current
        return compact(asdict(self))

    @classmethod
    def decode(cls, payload):
        row = json.loads(text(payload, 4096), object_pairs_hook=unique)
        plan = cls(row["family"], Settings(**row["base"]), tuple(tuple(e) for e in row["edits"]))
        require(plan.encode() == payload)
        return plan


@dataclass(frozen=True)
class Review:
    view: View
    node: str
    plan: Plan
    expires: float

    @property
    def key(self):
        return digest([self.view.scope, self.view.revision, self.view.verified, self.node,
                       self.plan.encode(), self.expires])


@dataclass(frozen=True)
class CalendarRead:
    """Shared by ordinary desktop tool chains and explicitly reviewed task steps."""
    days: int
    fingerprint: str

    @classmethod
    def capture(cls, days, result):
        from datetime import date
        data = result.get("data")
        valid = result.get("ok") and isinstance(data, dict) and data.get("ok") and not result.get("tainted")
        return cls(days, digest([date.today().isoformat(), data]) if valid else "")

    def current(self, root):
        from core.special_dates import manage_special_dates
        try:
            if not self.fingerprint or "special_dates" not in tools._api_tool_names(root):
                return False
            data = manage_special_dates("upcoming", data_dir=root, days=self.days)
            return self == self.capture(self.days, {"ok": True, "data": data})
        except (ValueError, OSError, RuntimeError, TypeError):
            return False


class Actions:
    """One per host task. Only call after the host selected a trusted owner, root and step.

    Keep this object and its approval callback outside model control. A restart recovers
    the draft, never the approval. Authorization covers exactly the displayed operation.
    """

    def __init__(self, root, owner, task_id, observe=lambda w: None, clock=time.time):
        self.root = Path(root)
        self.rules = Store(root, owner, "adjustments")
        self._lock = Lock()
        self._shown = None

        def verify(work):
            if not work.binding:
                return observe(work)
            item = Plan.decode(work.binding).current
            if item.title:
                body = todo_body(item.title, item.value, item.tier)
                return todo_evidence(self.root, work, checksum(body))
            if work.value and CalendarRead(item.value, work.value).current(self.root):
                return work.value
            return None

        self.desk = Desk(root, owner, task_id, verify, clock)

    def suggest(self, family, base):
        """Local template selection. No automatic save, approval or execution."""
        plan = Plan(family, base)
        rev, rules = self.rules.read()
        delta = rules.get(plan.key, rules.get(plan.rule_key("family")))
        return rev, plan.change(*delta) if delta else plan

    def save(self, view, node, plan):
        return self.desk.task.bind(view, node, plan.encode() if plan is not None else None)

    def load(self, view, node):
        return Plan.decode(self.desk.task.binding(view, node))

    def learn(self, view, node, shown_delta, rule_revision, *, scope="exact"):
        """Only after a separate explicit user decision and a still-valid write receipt."""
        plan = self.load(view, node)
        item = plan.current
        require(item.title and node in dict(view.verified))
        require(shown_delta == item.relative_to(plan.base) and item != plan.base)
        rev, rules = self.rules.read()
        if rev != rule_revision or self.desk.status() != view:
            raise Changed("Evidence or settings changed")
        rules[plan.rule_key(scope)] = shown_delta
        require(len(rules) <= 128)
        return self.rules.put(rev, rules)

    def forget(self, plan, revision, *, scope="exact"):
        rev, rules = self.rules.read()
        if rev != revision:
            raise Changed("Newer preference")
        rules.pop(plan.rule_key(scope), None)
        return self.rules.put(rev, rules)

    def preview(self, node):
        with self._lock:
            self._shown = None
            view = self.desk.status()
            require(node in view.ready)
            plan = self.load(view, node)
            item = plan.current
            require(item.tool in tools._api_tool_names(self.root))
            tools._call_arguments(item.tool, item.arguments())
            self._shown = Review(view, node, plan, time.monotonic()+180)
            return self._shown

    def execute(self, shown, approved, *, lang="zh"):
        """Consume a live host review once. Any ambiguous write stays claimed for readback."""
        with self._lock:
            if self._shown is not shown or shown is None:
                raise Changed("Missing, consumed or replaced review")
            self._shown = None
        item = shown.plan.current
        node = shown.node
        desk = self.desk
        work = None

        def live():
            if not (math.isfinite(shown.expires) and time.monotonic() < shown.expires
                    and item.tool in tools._api_tool_names(self.root) and approved(shown.key) is True):
                return False
            view = desk.status()
            if work is None:
                return view == shown.view and time.monotonic() < shown.expires
            return (view.revision == shown.view.revision + 1 and not view.paused and node in view.pending
                    and view.verified == shown.view.verified and desk.task.outstanding(view.revision, node) == work
                    and time.monotonic() < shown.expires)

        if not live():
            raise Changed("Review no longer authorized")
        if not item.title:
            from app.api_tool_loop import _date_readback
            result = tools.execute_structured_tool(item.tool, item.arguments(), data_dir=self.root)
            if result.get("ok") and live():
                card = _date_readback(self.root, item.value, result["data"], lang, interrupted=False)
                if card and live():
                    read = CalendarRead.capture(item.value, result)
                    desk.task.record_read(shown.view, node, read.fingerprint, desk.clock(), desk.observe)
                    return card
            raise Changed("Calendar changed or inaccessible")

        work = desk.task.claim(shown.view, node, desk.clock(), desk.observe)
        turn = desktop_actions.DesktopTurn(self.root)
        turn.key = work.request
        turn.bound_add = True

        def run(name, args, **options):
            active = options["still_active"]
            options["still_active"] = lambda: active() and live()
            return tools.execute_structured_tool(name, args, **options)

        if not live():
            # No handoff took place, so a fresh authorization may safely retry.
            desk.task.reconcile(shown.view.revision+1, work, not_sent=True)
        else:
            result = turn.invoke(run, "preview", item.tool, item.arguments(), data_dir=self.root)
            if result.get("status") == "blocked" and turn.rows and turn.rows[-1]["status"] == "blocked":
                desk.task.reconcile(shown.view.revision+1, work, not_sent=True)
            else:
                desk.task.confirm(work, desk.observe)
        # Never infer success from a model, a tool return string or a matching title.
        return desk.local_status(lang=lang)
