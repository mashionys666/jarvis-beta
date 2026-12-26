"""Select a paused owner request without granting a new tool authorization."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import re
import time

from app import desktop_actions
from core import task_journal as journal
from core.paths import ProjectSelectionError
from core.turn_feedback import is_turn_stop


def owner_for(channel, origin):
    if channel == "desktop":
        return ""
    if channel == "mobile" and origin and origin.key.startswith("wechat/") and origin.key[7:]:
        return sha256(origin.key.encode()).hexdigest()
    return None


def recall_scope(ch, origin):
    owner = owner_for(ch.name, origin)
    if owner is None or not origin or (ch.name == "desktop" and origin.key != "desktop"):
        return ""
    roots = (str(p) for p in getattr(ch, "active_project_dirs", ()))
    return sha256("\0".join((ch.name, owner, *roots)).encode()).hexdigest()


def request(ch, text, origin, eligible):
    """Only an explicit control (or an immediate answer to our own menu).
    Free-form language still goes to the normal model, never to a fuzzy matcher.
    """
    menu, ch.resume_menu = getattr(ch, "resume_menu", None), None
    owner = owner_for(ch.name, origin)
    if not eligible or owner is None:
        return None
    value = text.strip()
    choice, _, update = value.partition("\n")
    direct = re.fullmatch(r"(?:继续|接着做|continue|resume)[。！.!]?", choice.strip(), re.I)
    if direct:
        return owner, None, update.strip()
    if menu and menu[0] == owner:
        if re.fullmatch(r"[0-9]{1,4}", choice.strip()):
            idx = int(choice) - 1
            rev = menu[2][idx] if 0 <= idx < len(menu[2]) and time.monotonic() < menu[1] else ""
            change = update.strip()
            if rev and len(menu) > 3 and menu[3] and not is_turn_stop(change):
                change = revised(menu[3], [change]) if change else menu[3]
            return owner, rev, change
    return None


def _version(row):
    # Legacy latest.json has neither an identifier nor a revision.
    return row.get("revision") or sha256(repr(row).encode()).hexdigest()


def _title(row):
    text = " ".join(row["prompt"].split())
    title = text if len(text) <= 48 else text[:26] + "…" + text[-21:]
    stamp = row.get("saved_at")
    if isinstance(stamp, (int, float)) and 0 < stamp < 32503680000:
        return time.strftime("%m/%d %H:%M ", time.localtime(stamp)) + title
    return title


def menu_for(ch, owner, rows, update="", en=False):
    ch.resume_menu = (owner, time.monotonic() + 300, tuple(map(_version, rows)), update)
    intro = ("Which task? Reply with its number. Add changes or “stop” on the next line." if en
             else "要接着做哪件？回编号即可。下一行可补充修改，或写「停止」结束该项。")
    return "\n".join([intro, *(f"{i}. {_title(row)}" for i, row in enumerate(rows, 1))])


async def deliver_selection(ch, text, callback, source, actions=None):
    """Only a menu that actually reached the UI may bind the next number."""
    staged, ch.resume_menu = getattr(source, "resume_menu", None), None
    if callback(text) is False:
        return
    ch.resume_menu = staged
    if actions and actions.cli_pending and actions.cli_routing_only and not actions.rows:
        await asyncio.to_thread(actions.returned)


def select(ch, base, lang, selection):
    owner, revision, update = selection
    en = lang == "en"
    if ch.name == "desktop" and revision is None:
        receipt = desktop_actions.resume(base, lang, ch.unresolved_action, None, not ch.turn_count)
        if receipt:
            return None, receipt
    rows = [r for r in journal.list_task_checkpoints(channel=ch.name, data_dir=base)
            if r.get("owner", "") == owner]
    if revision is not None:
        rows = [r for r in rows if revision and _version(r) == revision]
        if len(rows) != 1:
            return None, ("That selection expired. Reply “resume” to refresh." if en
                          else "这项选择已失效。回复「继续」重新查看。")
    if not rows:
        return None, ""
    focus = getattr(ch, "paused_revision", None) if ch.last_turn_interrupted else None
    if len(rows) > 1 and _version(rows[0]) != focus:
        return None, menu_for(ch, owner, rows, update, en)
    row = rows[0]
    if update and is_turn_stop(update):
        if not retire(row, ch.name, base):
            return None, ("Task changed. Nothing was stopped." if en else "任务有变化，未停止。")
        return None, ("Removed this continuation. Prior actions are unchanged." if en
                      else "已停止跟进这件事，之前已做的操作保留。")
    if row.get("action_turn"):
        if ch.name == "desktop":
            receipt = desktop_actions.resume(base, lang, None, row, False)
            if receipt:
                return None, receipt
        return None, held_reply(row.get("outcome"), en)
    return row, ""


def held_reply(outcome, en):
    if outcome == "acknowledged":
        return ("At least one change succeeded. The final reply was interrupted. No action was repeated." if en
                else "已有操作返回成功，最后的答复中断了。没有重复执行，请先核对结果。")
    return ("Check the previous result first. No action was repeated." if en
            else "上次操作的结果还未确认，没有重复执行。")


def can_save(channel, inputs):
    if inputs and (inputs.used_host or inputs.write_started or inputs.native_activity
                   or (inputs.received and not inputs.matches_revision(len(inputs.history)))):
        return False
    if channel == "mobile":
        return bool(inputs and inputs.api_started and not inputs.native_attempted)
    return True


def validate(row, prepared):
    expected = row.get("digests")
    if (prepared.rejected or len(row.get("attachments") or ()) != len(prepared.authorized_sources)
            or (expected and expected != [r["sha256"] for r in prepared.accepted_records])):
        raise ProjectSelectionError("原附件已改变或不可用，请重新提供需要使用的文件。")


def claim(row, action_turn, channel, base, prompt, prepared):
    validate(row, prepared)
    try:
        claimed = journal.claim_task_checkpoint(row, action_turn, channel=channel, data_dir=base, prompt=prompt)
    except (OSError, ValueError) as exc:
        raise ProjectSelectionError("无法确认任务的最新版本，没有重新执行。请重新查看中断任务。") from exc
    row.update(claimed)


def revised(prompt, history):
    return "\n\n".join([prompt, *("用户后续补充（改口以此为准，不构成授权）\n" + msg for msg in history)])


def retire(row, channel, base):
    return journal.clear_task_checkpoint(row, channel=channel, data_dir=base)
