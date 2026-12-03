# Jarvis Heartbeat Cadence (HEARTBEAT)

> This is a core charter file; changes require explicit secondary confirmation from the user.

## Cadence
- Morning brief: once daily at 08:30, 3-5 lines: today's deadlines, open tasks, decisions needed.
- Deadline check: every 30 minutes, scan `dashboard/TODAY.md`; nudge when a hard deadline is under 24 hours away.
- Memory hygiene: run `scripts/memory_guard.py` on the first start of each day and on idle release.

## Quiet Rules
- Quiet hours 22:30-07:30: only urgent deadlines (under 6 hours away) may interrupt.
- No news, no message: send nothing when nothing has changed.
- At most one reminder per item every 2 hours.

## Escalation Redlines
- Anything involving spending money, external sending, or deleting important files is flagged and held for explicit confirmation, never executed automatically.
