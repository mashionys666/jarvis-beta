"""Desktop recovery for structured tools and interrupted command-line requests.

No arguments, prompts, tool output or secrets are stored. A later user submission
gets a fresh identity, even for identical text. Model call IDs are never keys.
"""
from __future__ import annotations

from contextvars import ContextVar
from hashlib import sha256
import json
import re
from pathlib import Path
from uuid import uuid4

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir
from core.todo_receipts import checksum, present, safe, todo_body
from app.tools import _call_arguments, is_read_action, get_tool_display_name, execute_structured_tool

CURRENT: ContextVar[DesktopTurn | None] = ContextVar("desktop_actions", default=None)

ESCALATE_RE = re.compile(
    r"^\s*\[ESCALATE\s*:\s*(research|research_deep|workload|apex|orchestrate|orchestra|balanced|writing|engineering|deep)\]\s*$",
    re.IGNORECASE | re.MULTILINE,
)

_LABELS = {
    "verified": ("已核实写入", "Write verified"),
    "reported": ("工具报告成功，未独立核验", "Tool reported success, not independently verified"),
    "pending": ("结果待核实，请勿重复提交", "Outcome unknown, do not resubmit"),
    "blocked": ("未获准执行", "Blocked"),
    "approval": ("等待确认", "Awaiting confirmation"),
    "repeat": ("重复或变更的请求未再次执行", "Repeated or revised request held"),
    "fault": ("无法核实操作记录，请勿重复提交", "Receipt unavailable, do not resubmit"),
}


class NoAnswer(RuntimeError):
    """A submitted desktop request has no usable terminal answer."""


class PermissionBlocked(NoAnswer):
    """The provider needed an approval which this turn could not supply."""


def _missing(lang):
    return ("No final reply. Check the outcome before resubmitting." if lang == "en" else
            "未收到完整答复。请先核对执行结果，避免重复提交。")


def _current(base, row):
    # Historical receipts remain intact. Only the view reflects subsequent edits.
    if row["status"] != "verified":
        return row
    try:
        if ((row["name"], row["action"]) == ("todo_manage", "add")
                and row["expected"] and present(base, row["token"], row["expected"])):
            return row
    except (OSError, ValueError, RuntimeError):
        pass
    return dict(row, status="pending", previously_verified=True)


def require_cli_reply(turn, text):
    # A pending CLI must never enter the forced-answer retry, even on the second hop.
    if turn and turn.cli_pending and not text:
        raise NoAnswer
    return text


async def local_reply(base, raw, original, header, *, wrapped, projects):
    """Read-only receipts and exact local commands. Never scan quoted text for consent."""
    import asyncio
    from app import task_path
    from core.i18n import get_lang
    from core.triage_guard import _normalize

    message = original.strip()
    if message == "/receipts":
        task_path.mark("receipts")
        return await asyncio.to_thread(recall, base, get_lang(base))
    if (not wrapped and not projects and raw.strip() == message and agenda_request(message)
            and header.strip() == _normalize(original).strip()):
        task_path.mark("agenda")
        return await asyncio.to_thread(agenda, base, message)
    return None


def agenda_request(message):
    import re
    command = message.casefold()
    return command.startswith("/agenda") or re.fullmatch(
            r"(?:我?今天(?:我)?(?:有)?(?:啥|什么|哪些)?(?:安排|待办)(?:事项)?|今日待办|"
            r"(?:what(?:'s| is) )?(?:on )?my (?:agenda|schedule)(?: for)? today)[?？。!]?", command) is not None


def agenda(root, message):
    """Direct desktop input only. No prompt history, CLI, account or chat transcript."""
    from datetime import date, datetime
    from app import tools
    from core import agenda as local
    from core.i18n import get_lang
    from core.paths import get_data_dir

    if not agenda_request(message):
        return None
    command = message.casefold()
    explicit = command.startswith("/agenda")
    root = root or get_data_dir(auto_bootstrap=False)
    en = get_lang(root) == "en"
    try:
        available = tools._api_tool_names(root)
        if "todo_manage" not in available:
            return "To-dos are disabled." if en else "待办功能已关闭。"
        if command in {"/agenda brief on", "/agenda brief off"}:
            from core import brief_sync
            enabled = command.endswith(" on")
            if not brief_sync.configure(root, enabled):
                return ("Sync off. No cloud clearance receipt." if en else
                        "已停止同步，未确认云端清空。已存摘要最多有效 30 小时。")
            if enabled:
                return ("Brief sharing enabled for dates and short titles only. Pending sync." if en else
                        "已允许同步今天及未来 15 天的日期和短标题，等待云端接收。")
            return "Brief cleared." if en else "已停止晨报同步并清空云端摘要。"
        if explicit and command != "/agenda":
            args = command.split()
            if len(args) != 3 or args[0] != "/agenda":
                raise ValueError("Invalid agenda command")
            local.update(root, args[2], args[1])
            return ("Local entry updated. " if en else "已更新本机条目。") + args[1]
        now = date.today()
        if explicit:
            items = local.read(root, now)
        else:
            items = [e for e in local.recent(root, now) if not e.due or e.due <= now]
        lines = []
        rows = local.read_file(local.sources(root)[1], now)
        lines.extend(e.body + (" · TODAY" if explicit else "") for e in rows
                     if e.active and (explicit or not e.due or e.due <= now))
        for item in items:
            label = f" · {item.code} ({item.scope})" if explicit and item.key else ""
            lines.append(item.body + label)
        if not explicit:
            if "plan_schedule" in available:
                from core.cron_plans import collect_due_plans
                end = datetime.combine(now, datetime.max.time())
                plans = collect_due_plans(end, data_dir=root)
                lines.extend(f"{p['schedule'].split('@')[1]} · {p['title']}"
                             for p in sorted(plans, key=lambda p: p["schedule"].split("@")[1]))
            if "special_dates" in available:
                from core.special_dates import manage_special_dates
                result = manage_special_dates("upcoming", data_dir=root, days=1)
                lines.extend(str(e["title"]) for e in result.get("items",[]) if e.get("delta")==0)
            if not lines:
                return None
        title = (("Local to-dos" if en else "本机待办") if explicit else
                 ("Local agenda · including overdue and undated items" if en else "本机今日安排（含逾期和未定日期的事项）"))
        if explicit:
            lines.append(("/agenda done|private|context|cloud|both <id>\n"
                          "Mark done, local only, include in model context, allow cloud sync, or allow both."
                          if en else "/agenda done|private|context|cloud|both <编号>\n"
                          "依次为完成、仅本机、允许加入模型上下文、允许云同步、两者都允许。"))
        return title + "\n" + "\n".join(lines)
    except (OSError, IndexError, KeyError, TypeError, ValueError, RuntimeError):
        return ("Unable to verify. Refresh with /agenda." if en else "未能核对，请用 /agenda 刷新后再试。")


def resume(base, lang, request_id, saved, cold):
    if request_id:
        return recall(base, lang, request_id)
    if cold and (msg := recall(base, lang, interrupted_only=True)):
        return msg
    return recall(base, lang, saved["action_turn"]) if saved and saved.get("action_turn") else ""


def _path(base):
    return safe(Path(base) / "task_journal" / "desktop_actions.json")


def _lock(path):
    return file_lock(safe(path.with_suffix(".lock")))


def _load(path):
    data = read_json(path, {"version": 1, "turns": {}})
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("turns"), dict):
        raise ValueError("Invalid action journal")
    if "cli_pending" in data and (not isinstance(data["cli_pending"], str) or not data["cli_pending"]):
        raise ValueError("Invalid pending request")
    if "interrupted" in data and data["interrupted"] not in data["turns"]:
        raise ValueError("Invalid recovery pointer")
    for rows in data["turns"].values():
        if not isinstance(rows, list) or not rows:
            raise ValueError("Invalid action list")
        for row in rows:
            if (not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in
                    ("name", "action", "batch", "signature", "token", "expected", "status"))
                    or row["status"] not in _LABELS):
                raise ValueError("Invalid action receipt")
    return data


def _observe(base, row):
    if (row["status"] == "pending" and row["expected"] and
            (row["name"], row["action"]) == ("todo_manage", "add")
            and present(base, row["token"], row["expected"])):
        row["status"] = "verified"
        return True
    return False


def _format(rows, lang):
    en = int(lang == "en")
    lines = []
    for i, row in enumerate(rows, 1):
        title = get_tool_display_name(row["name"], lang) if row["name"] else ""
        label = _LABELS[row["status"]][en]
        if row.get("previously_verified"):
            label = ("Outcome unknown now. Original write was verified. Do not resubmit." if en
                     else "此前已核实写入，条目现状有变，请先核对，避免重复提交。")
        lines.append(f"{i}. {title} · {label}" if title else f"{i}. {label}")
    return "\n".join(lines)


def retire_recovery(base, key=None):
    """Detach an explicit topic reset or delivered request, retaining receipts."""
    try:
        path = _path(base or get_data_dir(auto_bootstrap=False))
        if not path.exists():
            return
        with _lock(path):
            data = _load(path)
            remove = [field for field in ("interrupted", "cli_pending")
                      if field in data and (key is None or data[field] == key)]
            if remove:
                for field in remove:
                    del data[field]
                write_json(path, data)
    except (OSError, TypeError, ValueError):
        pass  # Keep the recovery marker on storage trouble.


def recall(base, lang, request_id=None, *, interrupted_only=False):
    """Read-only toward tools. Never replay an interrupted request."""
    base = base or get_data_dir(auto_bootstrap=False)
    try:
        path = _path(base)
        if interrupted_only and not path.exists():
            return ""
        with _lock(path):
            data = _load(path)
            turns = data["turns"]
            if data.get("cli_pending") and request_id in (None, data["cli_pending"]):
                return _missing(lang)
            if interrupted_only:
                request_id = data.get("interrupted")
                if not request_id:
                    return ""
            key = request_id or next(reversed(turns), None)
            rows = turns.get(key, [])
            changed = False
            for row in rows:
                changed |= _observe(base, row)
            if changed:
                write_json(path, data)
            return _format([_current(base, r) for r in rows], lang) or ("No matching receipt." if lang == "en" else "暂无对应的操作回执。")
    except (OSError, TypeError, ValueError, KeyError):
        return _LABELS["fault"][lang == "en"]


def deliver(turn, reply, finalize, **kwargs):
    """Keep host evidence separate from any rewriting of the model answer."""
    if turn is None or not turn.api:
        return finalize(reply, **kwargs)

    from app.style.delivery import ChannelReply

    summary = turn.summary()
    if summary and reply == summary:
        delivered = ChannelReply(reply)
    else:
        delivered = finalize(reply, **kwargs)
        if not isinstance(delivered, ChannelReply):
            delivered = ChannelReply(delivered)
    delivered.action_summary = summary
    return delivered


class DesktopTurn:
    def __init__(self, base=None, *, supervised=False):
        self.key = uuid4().hex
        self.base = get_data_dir(auto_bootstrap=False) if supervised and base is None else base
        self.rows = []
        self.path = None
        self.api = False
        self.closed = False
        self.lang = "zh-CN"
        self.supervised = supervised
        self.cli_pending = False
        self.cli_routing_only = False
        self.cli_timings = []
        self.approve = None
        self.host_result = None
        self.prior_cli = None
        if supervised:
            try:
                path = _path(self.base)
                if path.exists():
                    self.prior_cli = _load(path).get("cli_pending")
            except (OSError, TypeError, ValueError):
                pass  # A damaged journal cannot authorize cleanup.
        self.readback = None
        self.keep_receipt = False
        self.bound_add = False
        self.read_checks = []

    def arm_cli(self):
        """Record only the opaque turn ID before a tool-capable CLI gets the request."""
        if self.closed:
            raise NoAnswer
        if not self.supervised:
            return
        try:
            path = _path(self.base)
            with _lock(path):
                data = _load(path)
                data["cli_pending"] = self.key
                write_json(path, data)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            self.hold("fault")
            raise NoAnswer from exc
        self.path = path
        self.cli_routing_only = False
        self.cli_pending = True

    def can_escalate(self, provider, reply):
        if self.rows or ESCALATE_RE.fullmatch(reply) is None:
            return False
        if not self.cli_pending:
            return True
        return provider in {"agy", "codex"} and self.cli_routing_only

    def cli_proposal(self, text, provider, tainted):
        """Only the whole, final protocol frame may propose a host action."""
        if provider not in {"agy", "codex"} or not text.lstrip().startswith("{"):
            return text
        try:
            call = json.loads(text)
        except ValueError:
            return text
        if not isinstance(call, dict) or "jarvis_tool" not in call:
            return text
        if (not self.supervised or tainted or not self.cli_pending or not self.cli_routing_only or self.rows
                or set(call) != {"jarvis_tool", "arguments"} or call["jarvis_tool"] != "notify_wechat"
                or not isinstance(call["arguments"], dict)):
            return "无法确认工具请求是否安全，未追加执行。"
        from app import task_path
        task_path.tool("notify_wechat", "send")
        result = self.invoke(None, uuid4().hex, call["jarvis_tool"], call["arguments"])
        task_path.receipt(result)
        return result["message"]

    def rejected(self):
        """An explicit rejection before work began leaves no ambiguous operation."""
        retire_recovery(self.base, self.key)
        self.cli_pending = False
        self.cli_routing_only = False
        if not self.rows:
            self.path = None

    def interrupted(self):
        from app.style.delivery import ChannelReply

        # Even verified writes need a receipt-only continuation if the final answer was lost.
        self.keep_receipt |= bool(self.path)
        for row in self.rows:
            try:
                _observe(self.base, row)
                row.update(_current(self.base, row))
            except (ValueError, OSError, RuntimeError):
                row["status"] = "fault"
        summary = self.summary()
        text = summary or (self.readback() if self.readback else "") or _missing(self.lang)
        reply = ChannelReply(text)
        reply.action_summary = summary
        return reply

    def resume_key(self):
        if self.keep_receipt or (self.path and (self.uncertain or self.cli_pending)):
            return self.key
        return None

    def returned(self):
        """An answer was handed back. No claim about display or remote execution."""
        if self.path is not None:
            retire_recovery(self.base, self.key)
            self.cli_pending = False
        elif self.prior_cli and not self.rows:
            # Compare under the journal lock. A concurrent newer interruption wins.
            retire_recovery(self.base, self.prior_cli)

    def summary(self):
        return _format([_current(self.base, row) for row in self.rows], self.lang)

    @property
    def uncertain(self):
        return any(r["status"] in {"fault", "blocked", "pending", "repeat"} for r in self.rows)

    def hold(self, status):
        self.rows.append({"name": "", "status": status})
        return {"ok": False, "status": "blocked", "message": _LABELS[status][self.lang == "en"]}

    def invoke(self, execute, batch, name, args, *, host_transfer=None, **options):
        try:
            action, fields = _call_arguments(name, args)
        except (KeyError, TypeError, ValueError):
            return self.hold("blocked")
        if is_read_action(name, action, fields) or name == "session_ctl":
            result = execute(name, args, **options)
            if self.supervised and (name, action) == ("special_dates", "upcoming"):
                from app.task_actions import CalendarRead
                self.read_checks.append(CalendarRead.capture(fields.get("days", 45), result))
            return result
        if self.closed:
            return self.hold("blocked")
        row = None
        try:
            base = Path(self.base or get_data_dir(auto_bootstrap=False))
            if options.get("data_dir") is not None and Path(options["data_dir"]) != base:
                return self.hold("blocked")
            options["data_dir"] = base
            path = _path(base)
            if self.path is not None and path != self.path:
                return self.hold("blocked")
            canonical = json.dumps([name, action, fields], sort_keys=True, separators=(",", ":"))
            signature = sha256(canonical.encode()).hexdigest()
            expected = ""
            if (name, action) == ("todo_manage", "add"):
                expected = checksum(todo_body(fields["content"], fields.get("date"), fields.get("tier")))
            with _lock(path):
                data = _load(path)
                turns = data["turns"]
                # Recheck the host's decision under the journal lock. The older
                # notification path still requires an entirely action-free CLI.
                host = execute is execute_structured_tool and callable(host_transfer) and host_transfer()
                transfer = ((host or (execute is None and self.cli_routing_only)) and self.cli_pending
                            and data.get("cli_pending") == self.key and not self.rows)
                if self.path is not None and self.key not in turns and not transfer:
                    # Storage loss or eviction must never reopen an active claim.
                    return self.hold("fault")
                rows = turns.setdefault(self.key, [])
                if any(r["signature"] == signature or
                       (r["batch"] != batch and (r["name"], r["action"]) == (name, action))
                       for r in rows):
                    return self.hold("repeat")
                # The cache is for readback only. Old turns are never reopened to execute.
                if len(turns) > 128:
                    # Retain unresolved outcomes preferentially, but a long history
                    # of timeouts must not disable all future user submissions.
                    candidates = [key for key in turns if key not in (self.key, data.get("interrupted"))]
                    oldest = next((key for key in candidates
                                   if all(r["status"] != "pending" for r in turns[key])),
                                  candidates[0])
                    del turns[oldest]
                row = dict(name=name, action=action, signature=signature, batch=batch,
                           token=self.key if self.bound_add else uuid4().hex, expected=expected, status="pending")
                rows.append(row)
                # A newer structured operation owns the resume pointer.
                data.pop("cli_pending", None)
                data["interrupted"] = self.key
                write_json(path, data)
                if transfer:
                    self.cli_pending = self.cli_routing_only = False
                self.base = base
                self.path = path
                self.rows.append(row)
            if expected:
                options["todo_token"] = row["token"]
            if self.closed:
                return self.hold("blocked")
            def live():
                return not self.closed and all(check.current(base) for check in self.read_checks)

            if name == "notify_wechat" and self.supervised:
                from app import owner_wechat

                if options.get("tainted") or self.host_result is not None:
                    result = {"ok": False, "status": "blocked", "message": "未授权或重复的推送请求。"}
                else:
                    self.host_result = "未取得微信回执，请先查看微信，避免重复发送。"
                    try:
                        result = owner_wechat.execute(self, fields, live)
                    except Exception:
                        result = {"ok": False, "status": "unknown", "message": self.host_result}
                self.host_result = result["message"]
            elif not live():
                result = {"ok": False, "status": "blocked", "message": "Calendar changed. Refresh before writing."}
            else:
                result = execute(name, args, still_active=live, **options)
            with _lock(path):
                data = _load(path)
                saved = next(r for r in data["turns"][self.key] if r["token"] == row["token"])
                if result.get("status") == "confirmation_required":
                    saved["status"] = "approval"
                elif result.get("status") == "blocked":
                    saved["status"] = "blocked"
                elif expected:
                    _observe(base, saved)
                elif result.get("ok") is True:
                    saved["status"] = "reported"
                write_json(path, data)
                row.update(saved)
            if row["status"] == "pending":
                return {"ok": False, "status": "unknown", "message": _LABELS["pending"][self.lang == "en"]}
            if row["status"] == "verified":
                return {**result, "ok": True, "status": "success", "message": _LABELS["verified"][self.lang == "en"]}
            return result
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, StopIteration):
            # A durable pending row already describes this attempt. Don't turn
            # a transport exception into a second, fictitious operation.
            if row and row in self.rows:
                return {"ok": False, "status": "unknown", "message": _LABELS["pending"][self.lang == "en"]}
            return self.hold("fault")
