"""Opt-in, host-driven task sessions. Untrusted provider output is a draft, never a tool call."""
from __future__ import annotations

from dataclasses import dataclass
import math
from threading import Lock
import time

from core.task_context import digest, suggestion, text
from core.task_continuity import Changed, Corrections, Task


@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    account: str  # opaque profile-local alias

    def __post_init__(self):
        for value in (self.provider, self.model, self.account):
            text(value, 128)


@dataclass(frozen=True)
class Preview:
    route: Route
    scope: str
    revision: int
    preference_revision: int
    state: str
    wire: str

    @property
    def key(self):
        return digest([self.route.provider, self.route.model, self.route.account,
                       self.scope, self.revision, self.preference_revision, self.state, self.wire])


@dataclass(frozen=True)
class Permission:
    key: str
    epoch: str
    until: float
    included: bool = False
    tools_disabled: bool = False
    history: str = ""  # explicitly approve the retained context, including prior answers


@dataclass(frozen=True)
class Draft:
    answer: str
    step: str | None
    dependencies: tuple
    same_plan: bool


def todo_evidence(root, work, expected):
    """Observe one approved add via its host request ID and expected todo body checksum.

    A new DesktopTurn must have been bound to work.request before its first dispatch.
    The host never dispatches again from an outstanding claim, even after cache eviction.
    """
    from pathlib import Path
    from app import desktop_actions
    from core.todo_receipts import present

    base = Path(root)
    path = desktop_actions._path(base)
    with desktop_actions._lock(path):
        rows = desktop_actions._load(path)["turns"].get(work.request, [])
        # Bound single operations use their durable task request as their on-disk nonce.
        if not rows and work.binding and work.value is None and expected and present(base, work.request, expected):
            return digest([work.request, work.request, expected])
        if len(rows) == 1 and work.value is None and expected:
            row = rows[0]
            if ((row["name"], row["action"]) == ("todo_manage", "add")
                    and row["status"] in {"pending", "verified"} and expected == row["expected"]
                    and present(base, row["token"], expected)):
                return digest([work.request, row["token"], expected])
    return None


class Desk:
    """Host supplies current permissions, receipt checks and a tools-disabled transport.

    Session handles are deliberately volatile. A restarted desk sends a complete approved
    snapshot, never a guessed history. Capability callbacks do not run inside a file lock.
    """

    def __init__(self, root, owner, task_id, observe, clock=time.time):
        self.task = Task(root, owner, task_id)
        self.corrections = Corrections(root, owner)
        self.observe, self.clock = observe, clock
        self._lock = Lock()
        self._cursor = None

    @property
    def history(self):
        return self._cursor[2] if self._cursor else ""

    def status(self):
        return self.task.view(self.clock(), self.observe)

    def local_status(self, *, lang="zh"):
        """Render only host-verified status. No provider or model-authored text."""
        view = self.status()
        labels = dict(view.steps)
        en = lang == "en"
        prefix = "Verified" if en else "已核实"
        lines = [f"{prefix} {len(view.verified)}/{len(labels)}"]
        if set(view.recorded) & set(view.pending):
            lines.append("Previously written, current state needs review" if en else "曾核实写入，现状待核对")
        if view.paused:
            lines.append("Paused" if en else "已暂停")
        for key, nodes in ((("Unresolved" if en else "待核对"), view.pending),
                           (("Ready" if en else "可继续"), view.ready),
                           (("Waiting" if en else "等待中"), view.waiting)):
            if nodes:
                lines.append(key + "  " + ", ".join(" ".join(labels[n].split()) for n in nodes))
        return "\n".join(lines)

    def preview(self, route, question, roles, *, override=(), budget=8192):
        view = self.status()
        if view.paused or view.pending or view.private:
            raise Changed("Task paused, unresolved or restricted to this device")
        rev, prefs, conflicts = self.corrections.select(roles, override=override)
        if conflicts:
            raise Changed("Conflicting preferences")
        if not view.complete and not view.ready:
            raise Changed("No eligible step yet")
        wire = view.brief(prefs).render(question, budget=budget)
        # The outbound wire never contains verifier receipts, private results, account or profile IDs.
        return Preview(route, view.scope, view.revision, rev, digest([view.verified, view.ready]), wire)

    def advise(self, preview, question, roles, permission, send, *, override=(), budget=8192):
        """Run from a worker thread. send(route, wire, session) returns (raw, opaque_session)."""
        if not self._lock.acquire(blocking=False):
            raise Changed("Another request is active")
        cursor, self._cursor = self._cursor, None
        try:
            roles, override = tuple(roles), tuple(override)

            def check():
                current = self.preview(preview.route, question, roles, override=override, budget=budget)
                if current != preview:
                    raise Changed("Task or corrections changed")
                grant = permission()
                if not (isinstance(grant, Permission) and grant.key == current.key and grant.epoch
                        and grant.included is True and grant.tools_disabled is True
                        and math.isfinite(grant.until) and self.clock() < grant.until):
                    raise PermissionError("No current authorization for this snapshot")
                return grant

            grant = check()
            session = None
            retention = (preview.preference_revision, tuple(sorted(roles)), tuple(sorted(override)))
            if cursor and cursor[:4] == (preview.route, grant.epoch, grant.history, retention):
                session = cursor[4]
            if self.preview(preview.route, question, roles, override=override, budget=budget) != preview:
                raise Changed("Context changed during authorization")
            raw, returned = send(preview.route, preview.wire, session)
            if session is not None and session != returned:
                raise Changed("Unexpected session replacement")
            if check() != grant:
                raise Changed("Permission changed")
            view = self.status()
            if view.revision != preview.revision or digest([view.verified, view.ready]) != preview.state:
                raise Changed("Evidence changed")
            graph, choice, answer = suggestion(view.brief(), raw)
            edges = tuple(sorted((k, tuple(v)) for k, v in graph.items()))
            same = edges == tuple(sorted(view.needs))
            if choice is not None and choice not in view.ready and same:
                raise Changed("Suggested step is not available")
            if returned and same:
                retained = digest([grant.history if session else "", preview.key, raw])
                self._cursor = (preview.route, grant.epoch, retained, retention, returned)
            return Draft(answer, choice, edges, same)
        finally:
            self._lock.release()
