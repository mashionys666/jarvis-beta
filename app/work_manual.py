"""Local work manual. Lookups describe installed tools. They never perform a task."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import tools
from app.manual_index import GROUP, browse, domain_for, index
from core.tool_catalog import CLI_INLINE, CLI_QUICK, OWNER_DIRECT
from core.work_methods import shared_methods

LOOKUP = "work_manual"
MAX_PAGES = 4


def host_boundary(en):
    return ("Jarvis updates are checked and installed by the user in Cockpit only."
            if en else "Jarvis 版本检查与安装由用户在管理后台操作。")


def _python() -> str:
    resolved = tools.find_python_cli()
    if not resolved:
        return "py -3"
    prefix = "& " if sys.platform == "win32" else ""
    return f'{prefix}"{resolved}"' + (" -3" if Path(resolved).stem.lower() == "py" else "")


def _entry(tool, en, py, *, supervised=False):
    purpose = tools.PURPOSE_EN.get(tool.name, tool.purpose) if en else tool.purpose
    if tool.name == "butler_name":
        return ("- butler_name: available in the owner's text chat." if en
                else "- butler_name: 通过本人的独立文字会话查询或修改管家名字。")
    if tool.name == "session_ctl":
        return f"- {tool.name}: {purpose}"
    if tool.name == "notify_wechat" and supervised:
        return ('- notify_wechat: return ONLY {"jarvis_tool":"notify_wechat","arguments":{"title":"…","body":"…"}}. '
                'Attach an existing image (absolute PNG/JPEG path) or supported file. The primary relay takes text and images only. '
                'Desktop confirms and sends. Do not execute or ask for chat confirmation.')
    command = tool.command.replace("-m app.memory_tree", "app/memory_tree.py").replace("-m app.local_workspace", "app/local_workspace.py")
    command = re.sub(r"(?<=py -3 )((?:app|scripts|core)/[a-z_]+\.py)\b",
                     lambda match: f'"{(tools._ROOT / match[1]).resolve()}"', command)
    return f"- {tool.name}: {purpose} → " + command.replace("py -3", py)


def cli_index(lang: str, *, project=False) -> str:
    from app.desktop_actions import CURRENT
    from app.turn_updates import CURRENT as INPUT
    inputs = INPUT.get()
    if getattr(inputs, "answer_only", False):
        return ""
    en = lang == "en"
    py = _python()
    available = tools._api_tool_names()
    turn = CURRENT.get()
    prompt = ("Use native project tools for repository work. " if en else "工程操作遵循当前项目的接口和约定。") if project else ""
    prompt += ("Use the index only when needed. Read details by ID (up to four, space separated)."
               if en else "工作手册按需查阅。用下列命令加工具 ID 查看用法，空格分隔，最多四项。")
    command = f'{py} "{Path(__file__).resolve()}"'
    from app.turn_control import ORIGIN
    from app import owner_skills
    hosted = not project and ORIGIN.get() and inputs and inputs.accepting and not inputs.prepared.staged
    lines = [prompt, command + " <id>", host_boundary(en)]
    direct = set()
    if hosted:
        lines[:2] = [
            ('Read the manual without shell access. Return only ' if en else '查工作手册无需终端，只返回 ')
            + '{"jarvis_manual":{"ids":["ID"]}}'
            + (' for one group or 1–4 tools.' if en else '，每次查一个分组或一至四项工具。')
        ]
        direct = OWNER_DIRECT.intersection(available, owner_skills.READS)
        lines.append(owner_skills.guide(direct))
        if not inputs.inspecting:
            lines.append("Save deliverables under " + str(inputs.data_dir / "workspace") + ".")
    hot = (CLI_INLINE if project else CLI_INLINE | CLI_QUICK) - direct
    for tool in tools.ATOMIC_TOOLS:
        if tool.name not in available:
            continue
        if tool.name in hot:
            lines.append(_entry(tool, en, py, supervised=bool(turn and turn.supervised)))
    links = index(available - direct - hot, lang)
    if any(k.startswith(GROUP) for k in links):
        options = "query, page" if hosted else "--query, --page"
        lines.append(f"Browse a group first (optional {options}), then request selected IDs." if en else
                     f"先按分组 ID 查目录，可选参数 {options}，再按需查具体 ID。")
    lines.extend(f"- {key}: {label}" for key, label in links.items())
    if "skill_forge" in available:
        lines.append("Propose proven procedures for review. No secrets or self-approval." if en
                     else "验证可复用的方法后可提案，去掉私人内容，待用户审核。")
    if tools.is_skill_lit("cloud.relay"):
        lines.append("Remote relay restarts must be deferred with systemd-run --on-active=6s."
                     if en else "远程会话中重启中继须用 systemd-run --on-active=6s 延后执行。")
    lines.insert(0, "Answer conversation and adapt to feedback directly. Use tools only for actual operations."
                 if en else "聊天和表达反馈直接回应，能在对话里调整的当场调整。只有实际操作才需要工具。")
    return "\n".join(lines)


def cli_pages(ids: list[str], lang: str, *, owner=False, query="", page=1, data_dir=None) -> str:
    """No path input, execution, writes, or expansion of host-only protocols."""
    from app import owner_skills
    available = tools._api_tool_names(data_dir) - CLI_INLINE
    if len(ids) == 1 and ids[0].startswith(GROUP):
        if owner:
            available -= OWNER_DIRECT.intersection(owner_skills.READS)
        result = browse(ids[0], available, lang, query=query, page=page)
        rows = [f"- {key}: {label}" for key, label in result["items"].items()]
        if result["next_page"]:
            rows.append(f"--page {result['next_page']}")
        return "\n".join(rows) or "No matching entries."
    pages = {tool.name: tool for tool in tools.ATOMIC_TOOLS
             if tool.name in available and tool.name not in CLI_INLINE}
    if query or page != 1 or not 1 <= len(ids) <= MAX_PAGES or not all(key in pages for key in ids):
        raise ValueError("Unknown or unavailable manual page")
    py = _python()
    managed = {key for key in ids if owner and any(owner_skills.allowed(key, a) for a in tools.TOOL_SPECS[key].actions)}
    rows = [owner_skills.guide(managed)] if managed else []
    rows.extend(_entry(pages[key], lang == "en", py) for key in dict.fromkeys(ids) if key not in managed)
    return "\n".join(rows)


def lookup_schema(names, lang, *, methods=(), listed=()):
    """API transport carries native tool schemas on demand, never shell syntax."""
    en = lang == "en"
    # A familiar operation without a prefetched schema needs just one lookup.
    choices = index(names, lang, methods, listed, shortcuts=OWNER_DIRECT)
    detail = " · ".join(f"{key} {label}" for key, label in choices.items())
    description = ("Read only. Request 1–4 IDs to load their tools or approved guides. No action is taken."
                   if en else "只读。指定一至四个 ID 按需加载对应工具或已批准的方法，不执行操作。")
    fields = {"ids": {"type": "array", "items": {"type": "string", "enum": list(choices)}}}
    if any(key.startswith(GROUP) for key in choices):
        description += (" Browse one group ID with optional keyword and page, then select IDs."
                        if en else "用单个分组 ID 查目录，可按关键词和页码筛选，再选具体 ID。")
        fields.update(query={"type": "string"}, page={"type": "integer"})
    return {"name": LOOKUP, "description": description + " " + detail,
            "parameters": {"type": "object", "required": ["ids"], "properties": fields}}


class ManualRequestError(ValueError):
    """Invalid or stale registry request. Never expose or execute its payload."""


async def follow_cli(inputs, reply, runner, prompt, route, kwargs):
    """Serve registry pages in the current owner turn, with no shell or permission grant."""
    from app import owner_skills, task_path

    seen = set()
    counts = {True: 0, False: 0}
    while isinstance(reply, str) and reply.lstrip().startswith("{"):
        try:
            request = json.loads(reply, object_pairs_hook=owner_skills._unique)
        except (ValueError, RecursionError) as exc:
            if "jarvis_manual" in reply:
                raise ManualRequestError("Invalid manual request") from exc
            break
        if not isinstance(request, dict) or "jarvis_manual" not in request:
            break
        args = request["jarvis_manual"]
        if (len(request) != 1 or not isinstance(args, dict) or args.keys() - {"ids", "query", "page"}
                or inputs.inspecting or inputs.native_activity or not owner_skills.safe(inputs)):
            raise ManualRequestError("Invalid manual request")
        ids = args.get("ids")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_PAGES
                or not all(isinstance(i, str) for i in ids)):
            raise ManualRequestError("Invalid manual IDs")
        group = len(ids) == 1 and ids[0].startswith(GROUP)
        if not group and len(args) != 1:
            raise ManualRequestError("Only groups accept filters")
        signature = json.dumps(args, sort_keys=True)
        if signature in seen or counts[group] >= 2:
            raise ManualRequestError("Manual lookup budget exhausted")
        seen.add(signature)
        counts[group] += 1
        inputs.used_host = True
        task_path.mark("manual", force=True)
        try:
            page = await asyncio.to_thread(cli_pages, lang=tools._eff_lang(None), owner=True,
                                           data_dir=inputs.data_dir, **args)
        except (ValueError, OSError) as exc:
            raise ManualRequestError("Unavailable page") from exc
        if not owner_skills.safe(inputs):
            raise ManualRequestError("Task changed while looking up a tool")
        continuation = dict(kwargs, attachments=[], game_checked=False, recent_handoff=prompt)
        if route.provider == "agy":
            continuation.update(warm_handoff=lambda conv: "" if conv else prompt, recent_handoff="")
        inputs.routing_only = None
        task_path.model(route)
        reply = await runner.ask("Manual reference only. No action taken. Continue the owner's request.\n" + page,
                                 route, [], [], **continuation)
    return reply


def resolve_lookup(args, advertised, data_dir, *, tainted=False, lang="zh-CN", opened_names=()):
    """Revalidate at lookup. Opening a page never bypasses execution checks."""
    ids = args.get("ids") if isinstance(args, dict) else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_PAGES
            or not all(isinstance(key, str) and key in advertised for key in ids)):
        return set(), {"ok": False, "message": "Request 1–4 IDs from this turn's index."}
    selected = set(ids)
    requested = {key for key in selected if key.startswith("@")}
    live = tools._api_tool_names(data_dir)
    if any(key.startswith(GROUP) for key in selected):
        if len(ids) != 1 or set(args) - {"ids", "page", "query"}:
            return set(), {"ok": False, "message": "Browse one group at a time."}
        methods = (shared_methods(data_dir) if ids[0] == GROUP + "methods" and not tainted
                   and "skill_forge" in live else {})
        try:
            result = browse(ids[0], live.difference(opened_names), lang, methods=methods,
                            query=args.get("query", ""), page=args.get("page", 1))
        except ValueError:
            return set(), {"ok": False, "message": "Invalid manual request."}
        return set(), {"ok": True, "executed": False, **result}
    if set(args) != {"ids"}:
        return set(), {"ok": False, "message": "Only groups accept filters."}
    opened = selected - requested
    guides = {}
    if requested and not tainted and "skill_forge" in live:
        guides = shared_methods(data_dir, requested=requested)
    if not opened <= live or requested != guides.keys():
        return set(), {"ok": False, "message": "Unavailable manual page."}
    # A reviewed guide may point to tools in the current index. Never follow
    # another guide or expand the page budget, even if the text requests it.
    for key, body in guides.items():
        header = body.removeprefix("# " + key[1:] + "\n").lstrip().partition("\n")[0].split()
        if header[:1] == ["@tools"] and len(header) <= MAX_PAGES:
            for name in header[1:]:
                if len(opened) + len(requested) >= MAX_PAGES:
                    break
                if name in live and name in tools.TOOL_SPECS and (name in advertised or GROUP + domain_for(name) in advertised):
                    opened.add(name)
    result = {"ok": True, "available_next": sorted(opened), "executed": False}
    if guides:
        result["reference_only"] = guides
    return opened, result


def main(args):
    import argparse
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--owner", action="store_true")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--query", default="")
    parser.add_argument("ids", nargs="+")
    options = parser.parse_args(args)
    try:
        print(cli_pages(options.ids, tools._eff_lang(None), owner=options.owner,
                        query=options.query, page=options.page))
    except (ValueError, OSError, RuntimeError):
        print("Manual page unavailable. Use a listed tool ID.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
