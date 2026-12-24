"""Local work manual. Lookups describe installed tools. They never perform a task."""
from __future__ import annotations

from pathlib import Path
import re
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import tools
from core.tool_catalog import CLI_INLINE, CLI_QUICK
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
    en = lang == "en"
    py = _python()
    available = tools._api_tool_names()
    turn = CURRENT.get()
    prompt = ("Use native project tools for repository work. " if en else "工程操作遵循当前项目的接口和约定。") if project else ""
    prompt += ("Use the index only when needed. Read details by ID (up to four, space separated)."
               if en else "工作手册按需查阅。用下列命令加工具 ID 查看用法，空格分隔，最多四项。")
    command = f'{py} "{Path(__file__).resolve()}"'
    lines = [prompt, command + " <id>", host_boundary(en)]
    from app.turn_updates import CURRENT as INPUT
    from app.turn_control import ORIGIN
    from app import owner_skills
    inputs = INPUT.get()
    hosted = not project and ORIGIN.get() and inputs and inputs.accepting and not inputs.prepared.staged
    if hosted:
        lines.append(owner_skills.guide(available))
        if not inputs.inspecting:
            lines.append("Save deliverables under " + str(inputs.data_dir / "workspace") + ".")
    hot = CLI_INLINE if project else CLI_INLINE | CLI_QUICK
    for tool in tools.ATOMIC_TOOLS:
        if tool.name not in available:
            continue
        if hosted and tool.name in owner_skills.READS:
            continue
        if tool.name in hot:
            lines.append(_entry(tool, en, py, supervised=bool(turn and turn.supervised)))
        else:
            lines.append(f"- {tool.name}: {tools.get_tool_display_name(tool.name, lang)}")
    if "skill_forge" in available:
        lines.append("Propose proven procedures for review. No secrets or self-approval." if en
                     else "验证可复用的方法后可提案，去掉私人内容，待用户审核。")
    if tools.is_skill_lit("cloud.relay"):
        lines.append("Remote relay restarts must be deferred with systemd-run --on-active=6s."
                     if en else "远程会话中重启中继须用 systemd-run --on-active=6s 延后执行。")
    return "\n".join(lines)


def cli_pages(ids: list[str], lang: str) -> str:
    """No path input, execution, writes, or expansion of host-only protocols."""
    available = tools._api_tool_names()
    pages = {tool.name: tool for tool in tools.ATOMIC_TOOLS
             if tool.name in available and tool.name not in CLI_INLINE}
    if not 1 <= len(ids) <= MAX_PAGES or not all(key in pages for key in ids):
        raise ValueError("Unknown or unavailable manual page")
    py = _python()
    return "\n".join(_entry(pages[key], lang == "en", py) for key in dict.fromkeys(ids))


def lookup_schema(names, lang, *, methods=()):
    """API transport carries native tool schemas on demand, never shell syntax."""
    en = lang == "en"
    choices = sorted(names) + list(methods)
    detail = " · ".join(f"{slug} {desc}" for slug, desc in methods.items()) if methods else ""
    if methods:
        # A reviewed method may refer to a business concept rather than a tool ID.
        # Show only labels for eligible unopened tools, never their command lines.
        labels = ", ".join(f"{k}={tools.get_tool_display_name(k, lang)}" for k in sorted(names))
        detail = f"{detail}\n{labels}"
    description = ("Read only. Request 1–4 IDs to load their tools or approved guides. No action is taken."
                   if en else "只读。指定一至四个 ID 按需加载对应工具或已批准的方法，不执行操作。")
    return {"name": LOOKUP, "description": description + (" " + detail if detail else ""),
            "parameters": {"type": "object", "required": ["ids"], "properties": {
                "ids": {"type": "array", "items": {"type": "string", "enum": choices}}}}}


def resolve_lookup(args, advertised, data_dir, *, tainted=False):
    """Revalidate at lookup. Opening a page never bypasses execution checks."""
    ids = args.get("ids") if isinstance(args, dict) and set(args) == {"ids"} else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_PAGES
            or not all(isinstance(key, str) and key in advertised for key in ids)):
        return set(), {"ok": False, "message": "Request 1–4 IDs from this turn's index."}
    selected = set(ids)
    requested = {key for key in selected if key.startswith("@")}
    live = tools._api_tool_names(data_dir)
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
                if name in advertised and name in live and name in tools.TOOL_SPECS:
                    opened.add(name)
    result = {"ok": True, "available_next": sorted(opened), "executed": False}
    if guides:
        result["reference_only"] = guides
    return opened, result


def main(args):
    try:
        print(cli_pages(args, tools._eff_lang(None)))
    except (ValueError, OSError, RuntimeError):
        print("Manual page unavailable. Use a listed tool ID.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
