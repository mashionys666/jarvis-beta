"""Local task graph. Host evidence is authoritative. A model cannot claim work or grant access."""
from __future__ import annotations

from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from pathlib import Path
import math
from uuid import uuid4

from core.file_store import file_lock, read_json, write_json
from core.task_context import Brief, dependencies, digest, identifier, require, text
from core.todo_receipts import safe


class Changed(RuntimeError):
    """The request was prepared against an older revision."""


class Store:
    """Small per-profile records, with the same lock/replace protocol as desktop receipts."""

    def __init__(self, root, owner, name):
        self.scope = digest([text(owner, 128), text(name, 64)])
        self.path = Path(root) / "task_journal" / "continuity" / (self.scope + ".json")

    def _read(self):
        record = read_json(safe(self.path), {"schema": 1, "scope": self.scope, "rev": 0, "body": {}})
        require(record.get("schema") == 1 and record.get("scope") == self.scope)
        require(type(record.get("rev")) is int and record["rev"] >= 0 and type(record.get("body")) is dict)
        return record["rev"], record["body"]

    def read(self):
        with file_lock(safe(self.path.with_suffix(".lock"))):
            return self._read()

    def put(self, rev, body):
        with file_lock(safe(self.path.with_suffix(".lock"))):
            if self._read()[0] != rev:
                raise Changed("Concurrent edit")
            write_json(safe(self.path), {"schema": 1, "scope": self.scope, "rev": rev + 1, "body": body})
            return rev + 1


class Corrections:
    """Confirmed user excerpts only. Role tags are supplied by trusted capability adapters."""

    def __init__(self, root, owner):
        self.store = Store(root, owner, "preferences")

    def edit(self, revision, slot, roles, *, user="", quote=None):
        # Host-only call, after approval of this exact quote and its scope. None removes it.
        identifier(slot)
        keys = sorted({identifier(k) for k in roles})
        require(0 < len(keys) <= 8)
        rev, records = self.store.read()
        if rev != revision:
            raise Changed("Preference changed")
        key = digest([slot, keys])
        if quote is None:
            records.pop(key, None)
        else:
            require(text(user, 8192).count(text(quote, 300)) == 1)
            records[key] = dict(slot=slot, roles=keys, quote=quote)
        require(len(records) <= 128)
        return self.store.put(rev, records)

    def select(self, roles, *, override=()):
        rev, records = self.store.read()
        applicable = {}
        roles = set(roles)
        for item in records.values():
            slot, rule = item["slot"], set(item["roles"])
            if slot not in override and rule <= roles:
                applicable.setdefault(slot, []).append((rule, item["quote"]))
        selected, conflicts = [], []
        for slot, matches in sorted(applicable.items()):
            # Only strictly more specific scopes override. Unrelated dimensions may disagree.
            values = {value for scope, value in matches if not any(scope < s for s, _ in matches)}
            if len(values) == 1:
                selected.append(values.pop())
            else:
                conflicts.append(slot)
        return rev, tuple(selected), tuple(conflicts)


@dataclass(frozen=True)
class Work:
    scope: str
    step: str
    stamp: str
    request: str
    value: str | None = None
    binding: str = field(default="", repr=False)


@dataclass(frozen=True)
class Inputs:
    """Inputs available to one pure processor, matching exactly its declared dependencies."""
    goal: str
    label: str
    facts: tuple
    results: tuple


@dataclass(frozen=True)
class View:
    revision: int
    scope: str
    goal: str
    steps: tuple
    facts: tuple
    needs: tuple
    verified: tuple
    ready: tuple
    waiting: tuple
    pending: tuple
    results: tuple
    paused: bool
    private: bool
    wake_at: float | None
    recorded: tuple = ()  # historically verified writes, independent of today's live state

    @property
    def complete(self):
        return len(self.steps) == len(self.verified) and not self.pending

    def brief(self, preferences=()):
        return Brief(self.goal, self.steps, self.facts, tuple(k for k, _ in self.verified), tuple(preferences))


class Task:
    """One host-issued task ID. External actions are outside the automatic work loop."""

    def __init__(self, root, owner, task):
        self.store = Store(root, owner, "t_" + identifier(task))

    def revise(self, revision, brief, graph, *, uses=None, after=None, private=None):
        """Apply a host-approved plan. A brief's declared completions are never imported."""
        brief.render("validate")
        rev, old = self.store.read()
        if rev != revision:
            raise Changed("Task changed")
        steps, facts = dict(brief.steps), dict(brief.facts)
        graph = dependencies(steps, graph)
        if uses is None:
            # A declared dependency survives unrelated revisions. Automatic nodes
            # include all facts, except sealed actions whose arguments are in the binding.
            kept = set(old.get("explicit", ())) & steps.keys()
            uses = {k: old["uses"][k] if k in kept else list(facts) for k in steps}
        else:
            kept = set(steps)
        require(uses.keys() == steps.keys())
        for keys in uses.values():
            require(type(keys) is list and len(set(keys)) == len(keys) and set(keys) <= facts.keys())
        if after is None:
            after = {k: v for k, v in old.get("after", {}).items() if k in steps}
        require(after.keys() <= steps.keys())
        require(all(type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in after.values()))
        if private is None:
            private = old.get("private", False)
        require(type(private) is bool)
        claims = old.get("claims", {})
        require(claims.keys() <= steps.keys())  # reconcile outstanding requests before dropping a node
        memo = {k: v for k, v in old.get("memo", {}).items() if k in steps}
        # Preserve edits on stable host step IDs. Never silently retarget or discard a draft.
        bindings = old.get("bindings", {})
        for node in bindings.keys() - claims.keys():
            if old["goal"] != brief.goal or steps.get(node) != old["steps"][node]:
                raise Changed("Resolve the bound draft before replacing this step")
        body = dict(private=private, bindings=bindings, explicit=sorted(kept), memo=memo, goal=brief.goal, steps=steps,
                    facts=facts, needs=graph, uses=uses, after=after, claims=claims, frozen=old.get("frozen", False))
        return self.store.put(rev, body)

    def binding(self, view, node):
        """Host-only local draft, excluded from View, model context and pure processors."""
        rev, data = self.store.read()
        if rev != view.revision or view.scope != self.store.scope:
            raise Changed("Stale local draft")
        require(node in data["steps"])
        return data.get("bindings", {}).get(node, "")

    def bind(self, view, node, payload):
        rev, data = self.store.read()
        if rev != view.revision or view.scope != self.store.scope:
            raise Changed("Stale local edit")
        require(not data["frozen"] and node in data["steps"] and node not in data["claims"])
        bindings = data.setdefault("bindings", {})
        if node in data["memo"]:
            require(node in bindings and data["memo"][node].get("read") is True)
            del data["memo"][node]
        if payload is None:
            bindings.pop(node, None)
        else:
            bindings[node] = text(payload, 4096)
        return self.store.put(rev, data)

    def pause(self, revision, enabled=True):
        rev, data = self.store.read()
        if rev != revision or not data:
            raise Changed("No matching task")
        require(type(enabled) is bool)
        data["frozen"] = enabled
        return self.store.put(rev, data)

    def _inspect(self, now, observe):
        require(type(now) in (int, float) and math.isfinite(now))
        rev, data = self.store.read()
        require(rev > 0 and bool(data))
        require(type(data["frozen"]) is bool and type(data["private"]) is bool)
        steps, facts = data["steps"], data["facts"]
        graph = dependencies(steps, data["needs"])
        require(data["claims"].keys() <= steps.keys())
        require(not (data["claims"].keys() & data["memo"].keys()))
        ready, done, waiting, pending, results = {}, {}, [], [], []
        alarms = []
        for node in TopologicalSorter(graph).static_order():
            parents = graph[node]
            claim = data["claims"].get(node)
            due = data["after"].get(node, 0)
            if not set(parents) <= done.keys() or now < due:
                if now < due and not data["frozen"] and set(parents) <= done.keys():
                    alarms.append(due)
                (pending if claim else waiting).append(node)
                continue
            binding = data.get("bindings", {}).get(node, "")
            keys = data["uses"][node] if not binding or node in data.get("explicit", ()) else ()
            inputs = {key: facts[key] for key in keys}
            stamp = digest([self.store.scope, node, data["goal"], steps[node], inputs,
                            data["after"].get(node, 0), [(p, done[p]) for p in parents]])
            if binding:
                stamp = digest([stamp, binding])
            cached = data["memo"].get(node)
            if not claim and cached and cached["stamp"] == stamp:
                local = Work(self.store.scope, node, stamp, cached["request"], text(cached["value"], 4096), binding)
                proof = observe(local)
                if proof is not None:
                    done[node] = digest([stamp, local.request, local.value, text(proof, 256)])
                    results.append((node, local.value))
                    continue
            if claim:
                work = Work(self.store.scope, node, claim["stamp"], claim["request"], binding=binding)
                proof = observe(work) if work.stamp == stamp else None
                if proof is not None:
                    done[node] = digest([stamp, work.request, text(proof, 256)])
                else:
                    pending.append(node)
            elif data["frozen"]:
                waiting.append(node)
            else:
                ready[node] = stamp
        if self.store.read()[0] != rev:
            raise Changed("Snapshot invalidated")
        view = View(rev, self.store.scope, data["goal"], tuple(steps.items()), tuple(facts.items()),
                    tuple((k, tuple(v)) for k, v in graph.items()), tuple(sorted(done.items())),
                    tuple(sorted(ready)), tuple(sorted(waiting)), tuple(sorted(pending)),
                    tuple(sorted(results)), data["frozen"], data["private"], min(alarms, default=None),
                    tuple(sorted(k for k, claim in data["claims"].items() if claim.get("confirmed"))))
        return view, ready, data

    def view(self, now, observe):
        return self._inspect(now, observe)[0]

    def claim(self, view, step, now, observe):
        """Persist before dispatch. The caller must check the exact authorization again at use."""
        current, ready, data = self._inspect(now, observe)
        if current != view:
            raise Changed("Stale dispatch")
        require(step in ready)
        work = Work(view.scope, step, ready[step], uuid4().hex, binding=data.get("bindings", {}).get(step, ""))
        data["memo"].pop(step, None)
        data["claims"][step] = dict(stamp=work.stamp, request=work.request)
        self.store.put(view.revision, data)
        return work

    def outstanding(self, revision, node):
        rev, data = self.store.read()
        if rev != revision:
            raise Changed("Stale lookup")
        claim = data["claims"][node]
        return Work(self.store.scope, node, claim["stamp"], claim["request"],
                    binding=data.get("bindings", {}).get(node, ""))

    def record_read(self, view, step, value, now, observe):
        """Only store the fingerprint of a host-verified read. Expiry makes it readable again."""
        current, ready, data = self._inspect(now, observe)
        if current != view or step not in ready:
            raise Changed("Read superseded")
        binding = data["bindings"][step]
        work = Work(view.scope, step, ready[step], uuid4().hex, text(value, 128), binding)
        if not observe(work):
            raise Changed("Read no longer valid")
        data["memo"][step] = dict(read=True, stamp=work.stamp, request=work.request, value=value)
        self.store.put(view.revision, data)

    def confirm(self, work, observe):
        """Pin the first verified write so its history outlives the desktop display cache."""
        rev, data = self.store.read()
        claim = data["claims"].get(work.step)
        if not claim or self.outstanding(rev, work.step) != work:
            raise Changed("Mismatched operation")
        if not claim.get("confirmed") and (proof := observe(work)):
            claim["confirmed"] = digest([work.request, proof])
            self.store.put(rev, data)

    def reconcile(self, revision, work, *, not_sent=False):
        """Host only, after settling the old operation. Never called on a provider's advice."""
        rev, data = self.store.read()
        if rev != revision or work.scope != self.store.scope:
            raise Changed("Stale reconciliation")
        # Verified operations must never become dispatchable again via this method.
        require(data["claims"].get(work.step) == dict(stamp=work.stamp, request=work.request))
        require(work == self.outstanding(revision, work.step))
        require(not work.binding or not_sent is True)
        del data["claims"][work.step]
        return self.store.put(rev, data)

    def advance(self, clock, observe, processors, permitted, *, limit=32):
        """One bounded host event. Only pure computation may run here, never external tools.

        Callbacks can race, so duplicate computation is possible but only one result can commit.
        Unavailable, unverified and failed nodes leave independent branches runnable.
        """
        require(type(limit) is int and 0 < limit <= 32)
        tried = set()
        rejected = []
        for _ in range(limit):
            view, ready, data = self._inspect(clock(), observe)
            candidates = [n for n in view.ready if n in processors and n not in tried
                          and n not in data.get("bindings", {}) and permitted(view, n) is True]
            if not candidates:
                break
            node = candidates[0]
            tried.add(node)
            try:
                inputs = Inputs(view.goal, data["steps"][node],
                                tuple(sorted((k, data["facts"][k]) for k in data["uses"][node])),
                                tuple((k, v) for k, v in view.results if k in data["needs"][node]))
                value = text(processors[node](inputs), 4096)
                result = Work(view.scope, node, ready[node], uuid4().hex, value)
                proof = observe(result)
                if proof is None:
                    rejected.append(node)
                    continue
                text(proof, 256)
            except (ArithmeticError, ValueError, OSError):
                rejected.append(node)
                continue
            if self.view(clock(), observe) != view or permitted(view, node) is not True:
                raise Changed("Revoked or superseded work")
            data["memo"][node] = dict(stamp=result.stamp, request=result.request, value=result.value)
            self.store.put(view.revision, data)
        return self.view(clock(), observe), tuple(rejected)
