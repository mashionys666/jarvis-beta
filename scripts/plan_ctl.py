"""Manage the current desktop instance's scheduled plans."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import proc as jarvis_proc
from core import cron_plans


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add")
    add.add_argument("--title", required=True)
    add.add_argument("--schedule", required=True)
    add.add_argument("--mode", choices=cron_plans.MODES, required=True)
    add.add_argument("--prompt", required=True)
    add.add_argument("--start-date")
    add.add_argument("--progress", default="")
    add.add_argument("--source", default="")
    source = actions.add_parser("set-source")
    for field in ("target", "source", "prompt"):
        source.add_argument("--" + field, required=True)
    actions.add_parser("list")
    for name in ("defer", "pause", "resume", "remove", "update-progress"):
        action = actions.add_parser(name)
        action.add_argument("--target", required=True, help="Plan ID or title")
        if name == "defer":
            action.add_argument("--days", type=int, default=1)
        if name == "update-progress":
            action.add_argument("--progress", required=True)
    args = parser.parse_args()
    try:
        match args.action:
            case "add":
                result = cron_plans.add_plan(
                    args.title, args.schedule, args.mode, args.prompt,
                    start_date=args.start_date, progress=args.progress, source=args.source,
                )
            case "set-source":
                result = cron_plans.set_plan_source(args.target, args.source, args.prompt)
            case "list":
                result = cron_plans.list_plans()
            case "defer":
                result = cron_plans.defer_plan(args.target, args.days)
            case "pause" | "resume":
                result = cron_plans.set_plan_enabled(args.target, args.action == "resume")
            case "remove":
                result = cron_plans.remove_plan(args.target)
            case "update-progress":
                result = cron_plans.update_plan_progress(args.target, args.progress)
    except (OSError, ValueError, OverflowError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.action in {"defer", "pause", "resume", "remove", "update-progress", "set-source"} and os.environ.get("JARVIS_TEST_MODE") != "1":
        try:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            jarvis_proc.popen(
                [sys.executable, "-m", "core.schedule.outbox_sync"], cwd=ROOT, **options,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass  # The desktop scheduler also retries the durable cancellation.
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
