"""Read-only Cockpit architecture blueprint and process-local view preferences."""

from __future__ import annotations

import re
import secrets
import shutil
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from core.cron_plans import MAX_ACTIVE_PLANS, list_plans
from core.identity import list_peers
from core.paths import require_plain_path
from core.peer_settings import get_relay_settings
from core.settings import get_setting, get_worker_root

_PROCESS_BOOT_ID = secrets.token_hex(6)
_PREFS_LOCK = threading.Lock()
_PREF_LIMITS = {"scenario": 32, "selected_id": 64}
_UNPLUGGED_ID_LIMIT = 48
_UNPLUGGED_LIMIT = 16
_PREF_TABS = {"overview", "parts", "memory", "topology", "paths"}
_PART_IDS = {"core", "brain", "voice", "planner", "skills", "channels", "peers", "worker"}
_DEVELOPER_IDS = {"protection", "api_tools", "relay_security"}
_SCENARIO_IDS = {"todo", "voice", "plan", "peer"}
_MEMORY_IDS = {"l0", "l1", "l2a", "l2b", "l3"}
_TODO_LINE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\[ \]\s+")

Localize = Callable[[str, str], str]


def _default_prefs() -> dict[str, Any]:
    return {"tab": "overview", "scenario": "", "selected_id": "", "unplugged": []}


_PROCESS_ARCH_PREFS = _default_prefs()


def _copy_prefs() -> dict[str, Any]:
    return {**_PROCESS_ARCH_PREFS, "unplugged": list(_PROCESS_ARCH_PREFS["unplugged"])}


def get_process_arch_prefs() -> dict[str, Any]:
    with _PREFS_LOCK:
        return _copy_prefs()


def get_process_arch_session() -> dict[str, Any]:
    return {"process_boot_id": _PROCESS_BOOT_ID, "prefs": get_process_arch_prefs()}


def reset_process_arch_prefs() -> dict[str, Any]:
    with _PREFS_LOCK:
        _PROCESS_ARCH_PREFS.update(_default_prefs())
        return _copy_prefs()


def update_process_arch_prefs(patch: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an entire patch before replacing any process-local preference."""
    if not isinstance(patch, Mapping) or not patch.keys() <= _PROCESS_ARCH_PREFS.keys():
        raise ValueError("Invalid architecture preferences")
    updates = dict(patch)
    for key, value in updates.items():
        if key == "unplugged":
            if not isinstance(value, list) or len(value) > _UNPLUGGED_LIMIT or any(
                not isinstance(item, str) or len(item) > _UNPLUGGED_ID_LIMIT for item in value
            ):
                raise ValueError("Invalid unplugged parts")
            updates[key] = list(value)
        elif not isinstance(value, str) or (
            value not in _PREF_TABS if key == "tab" else len(value) > _PREF_LIMITS[key]
        ):
            raise ValueError("Invalid architecture preference")
    with _PREFS_LOCK:
        _PROCESS_ARCH_PREFS.update(updates)
        return _copy_prefs()


def _presentation_session(live_server: bool, developer_mode: bool) -> dict[str, Any]:
    if not live_server:
        return {"process_boot_id": None, "prefs": _default_prefs()}
    session = get_process_arch_session()
    prefs = session["prefs"]
    tabs = _PREF_TABS if developer_mode else _PREF_TABS - {"topology", "paths"}
    parts = _PART_IDS | _DEVELOPER_IDS if developer_mode else _PART_IDS
    if prefs["tab"] not in tabs:
        prefs["tab"] = "overview"
    if prefs["scenario"] not in _SCENARIO_IDS:
        prefs["scenario"] = ""
    if prefs["selected_id"] not in parts | _MEMORY_IDS:
        prefs["selected_id"] = ""
    prefs["unplugged"] = list(dict.fromkeys(item for item in prefs["unplugged"] if item in parts - {"core", "protection"}))
    return session


def _file(path: Path) -> Path | None:
    try:
        return require_plain_path(path) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _directory(path: Path) -> Path | None:
    try:
        return require_plain_path(path) if path.is_dir() else None
    except (OSError, ValueError):
        return None


def _text_stats(path: Path | None, *, count_todos: bool = False) -> tuple[int | None, int]:
    if path is None:
        return None, 0
    lines = todos = 0
    try:
        with path.open(encoding="utf-8", errors="replace") as source:
            for raw_line in source:
                for line in raw_line.splitlines():
                    lines += 1
                    todos += bool(_TODO_LINE.match(line)) if count_todos else 0
    except OSError:
        return None, 0
    return lines, todos


def _file_row(relative: str, path: Path | None, lines: int | None = None, limit: int | None = None) -> dict:
    return {"path": relative, "exists": path is not None, "lines": lines, "limit": limit}


def _plan_stats(data: Path) -> tuple[int | None, int | None]:
    try:
        plans = list_plans(data)
        return sum(bool(plan.get("enabled")) for plan in plans), len(plans)
    except (AttributeError, OSError, ValueError):
        return None, None


def _peer_stats(data: Path, env: Path) -> tuple[int | None, bool, bool]:
    try:
        peers = len(list_peers(data))
    except (AttributeError, OSError, ValueError):
        peers = None
    try:
        relay, bridge = get_relay_settings(data, env_path=env)
        return peers, bool(relay), bool(relay and bridge)
    except (AttributeError, OSError, ValueError):
        return peers, False, False


def _route_available(target: Mapping[str, Any] | None, providers: set[str] | None) -> bool:
    if not target or target.get("unconnected"):
        return False
    provider = "watergate_openai" if target.get("provider_id") == "watergate" else target.get("provider_id")
    return providers is None or provider in providers


def _route_stats(slots: Mapping[str, Any], providers: set[str] | None) -> tuple[int, int, int]:
    rows = slots.get("slots", ())
    primary = sum(_route_available(row.get("primary"), providers) for row in rows)
    alternatives = sum(
        _route_available(row.get(key), providers) for row in rows for key in ("fallback_1", "fallback_2")
    )
    return primary, len(rows), alternatives


def _voice_status(data: Path) -> bool:
    # The installer status also performs upkeep. Use its availability check for this view.
    try:
        from core.voice_assets import _availability, _deps, model_dir

        return _availability(_deps(data), model_dir(data))["ready"]
    except (ImportError, OSError, ValueError):
        return False


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.025):
            return True
    except OSError:
        return False


def _check_listener(key: str, default: int, env: Path, live_server: bool) -> bool:
    if not live_server:
        return False
    try:
        port = int(get_setting(key, default=str(default), env_file=env))
    except (OSError, ValueError):
        return False
    return 0 < port <= 65535 and _listening(port)


def _remote_channel(skill: Mapping[str, Any], configured: bool = False) -> str:
    state = skill.get("state")
    if state == "DEGRADED":
        return "degraded"
    probe = skill.get("last_probe")
    if state == "LIT" and isinstance(probe, Mapping) and probe.get("ok") is True:
        return "verified"
    return "configured" if configured or state in {"LIT", "CONFIGURED"} else "dormant"


def _channels(l: Localize, env: Path, skills: Mapping[str, dict], bridge: bool,
              live_server: bool, listeners: Mapping[str, bool]) -> tuple[list[str], int, str, list[dict]]:
    def configured(*keys: str) -> bool:
        return all(get_setting(key, env_file=env) for key in keys)

    studio_wecom = configured("WECOM_WORKER_AGENT_ID", "WECOM_WORKER_SECRET") or get_setting("WECOM_WORKER_LIVE", env_file=env) == "1"
    matches = (
        (l("桌面入口", "Desktop"),
         "listening" if listeners["desktop"] else "idle"),
        (l("手机入口", "Mobile"),
         "listening" if listeners["mobile"]
         else _remote_channel(skills.get("mobile.gateway", {}))),
        (l("企业微信", "WeCom"), _remote_channel({}, bridge or configured("WECOM_CORP_ID", "WECOM_SECRET"))),
        (l("工坊微信", "Studio WeCom"), _remote_channel({}, studio_wecom)),
        (l("飞书", "Feishu"), _remote_channel(skills.get("feishu.hub", {}))),
        (l("邮箱", "Email"), _remote_channel(skills.get("mail.sentinel", {}))),
    )
    labels = {
        "listening": l("本机运行中", "Listening locally"),
        "idle": l("本机未运行", "Inactive locally") if live_server else l("随桌面进程启动", "Starts with the desktop app"),
        "verified": l("上次验证通过", "Last check passed"),
        "degraded": l("上次验证失败", "Last check failed"),
        "configured": l("已配置", "Configured"),
        "dormant": l("未配置", "Not configured"),
    }
    ready = sum(state in {"listening", "verified", "configured"} for _, state in matches)
    status = "degraded" if any(state == "degraded" for _, state in matches) else ("lit" if ready else "dormant")
    nodes = [dict(label=name, state=state, detail=labels[state]) for name, state in matches]
    return [f"{name} · {labels[state]}" for name, state in matches], ready, status, nodes


def _worker_status(data: Path, config: Path, env: Path, skills: Mapping[str, dict], online: bool) -> tuple[bool, bool, str]:
    settings_file = config if config.suffix.lower() == ".toml" else data / "config.toml"
    try:
        home = get_worker_root(env_file=env, config_file=settings_file) or data / "worker_runtime"
        ready = _directory(home) is not None
    except (OSError, ValueError):
        ready = False
    state = skills.get("jarvis.worker", {}).get("state")
    available = online or state == "LIT"
    return ready, online, "lit" if available else ("degraded" if ready or state == "DEGRADED" else "dormant")


def _tool_states(data: Path, env: Path, skills: Mapping[str, dict], peers: int | None,
                 bridge: bool, relay: bool = False) -> dict[str, str]:
    from core.skill_nodes import SKILL_NODES
    from core.skill_registry import disabled_tool_names
    from core.tool_catalog import CATALOG, available_tools

    # Instance inventory only. Do not infer a live conversation or desktop approval.
    lit = {sid for sid, status in skills.items() if status.get("state") == "LIT"}
    grants = (name for node in SKILL_NODES if node.id in lit for name in node.exposed_tools)
    available = available_tools(grants, brain="core.brain" in lit, paired=bool(peers),
                                primary=relay and not bridge, owner_route=bridge)

    policy = disabled_tool_names(data, env_file=env)
    return {name: ("restricted" if name in policy else "enabled" if name in available else "inactive")
            for name in CATALOG}


def _api_tool_stats(states: Mapping[str, str]) -> tuple[int, int, int]:
    return len(states), sum(v == "enabled" for v in states.values()), sum(v == "restricted" for v in states.values())


def _protected_status(root: Path, data: Path) -> tuple[int, bool, bool, bool]:
    try:
        from core.isolation_guard import RING0_PROTECTED_REL_PATHS
        from core.lineage import is_genesis_intact

        paths = len(RING0_PROTECTED_REL_PATHS)
        baseline = is_genesis_intact()
    except (ImportError, OSError, ValueError):
        paths, baseline = 0, False
    manifest = any(_file(folder / "memory" / ".ring0_manifest.bin") for folder in {root, data})
    git = bool(shutil.which("git") and (_directory(root / ".git") or _file(root / ".git")))
    return paths, manifest, baseline, git


def _counts(path: Path | None, statements: tuple[str, ...]) -> list[int | None]:
    if path is None:
        return [None] * len(statements)
    counts: list[int | None] = []
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.02)) as conn:
            deadline = time.monotonic() + 0.025
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            for sql in statements:
                try:
                    counts.append(conn.execute(sql).fetchone()[0])
                except sqlite3.Error:
                    counts.append(None)
    except sqlite3.Error:
        return [None] * len(statements)
    return counts


def _archive_counts(data: Path) -> tuple[int, int]:
    archives = _directory(data / "logs")
    daily_logs = _directory(data / "logs" / "blackbox")
    monthly = sum(path.is_file() for path in archives.glob("????-??.md")) if archives else 0
    today = date.today()
    daily = sum(
        (daily_logs / f"{today - timedelta(days=offset):%Y-%m-%d}.md").is_file()
        for offset in range(14)
    ) if daily_logs else 0
    return monthly, daily


_TECH = {
    "core": (
        "shell_desktop", ("桌面消息、命令行参数、总览请求", "Desktop messages, CLI arguments and Cockpit requests"),
        ("统一任务入口、当前会话的处理状态", "Unified task entry and current session status"),
        ("app/jarvis_hud.py", "jarvis_ctl.py", "scripts/cockpit_server.py", "core/arch_blueprint.py"),
        ("app/test_cockpit_ui.py", "app/test_phase_a_foundation.py"),
    ),
    "brain": (
        "brain_slots", ("用户意图、附件类型、显式模式和路由配置", "Intent, attachment type, explicit mode and routing settings"),
        ("已选执行器、主备目标与会话模式", "Selected runner, primary and fallback targets and session mode"),
        ("app/router.py", "app/brain_config.py", "app/runners.py"), ("app/test_brain_config_and_cockpit.py",),
    ),
    "voice": (
        "shell_desktop", ("麦克风采样、语音输入状态及草稿编辑", "Microphone samples, dictation state and draft edits"),
        ("转写预览、可编辑草稿或系统语音输入提示", "Transcription preview, editable draft or system dictation prompt"),
        ("app/voice_stt.py", "app/hud_voice.py", "core/voice_assets.py"), ("app/test_voice_input.py", "app/test_voice_meter.py"),
    ),
    "planner": (
        "mem_drawers", ("已启用的计划、当前时间、上次运行与顺延日期", "Enabled plans, current time, last run and deferral dates"),
        ("到期触发、静态提醒或动态内容生成任务", "Due trigger, static reminder or dynamic generation task"),
        ("core/cron_plans.py", "scripts/wake_sentinel.py", "scripts/remind_ctl.py"), ("app/test_v071_perf_voice_peer_and_plans.py",),
    ),
    "skills": (
        "skills_t0", ("能力注册表、配置状态、依赖及最近验证结果", "Capability registry, configuration, dependencies and last checks"),
        ("可调用的能力以及每项能力的状态", "Callable capabilities and their states"),
        ("core/skill_registry.py", "core/skill_nodes.py", "app/tools.py"), ("app/test_skill_tree_and_bilingual.py",),
    ),
    "channels": (
        "shell_bus", ("本地消息、移动入口和已配置的渠道", "Local messages, mobile gateway and configured channels"),
        ("来源渠道与该渠道可接收的结果", "Source channel and results it can receive"),
        ("core/ipc_bus.py", "app/mobile_gateway.py", "scripts/notify_wechat.py", "scripts/feishu_hub.py"),
        ("app/test_wechat_staging_and_routing.py",),
    ),
    "peers": (
        "cloud_relay", ("本地已配对联系人、草稿与中继配置", "Local pairings, drafts and relay settings"),
        ("发送前预览及对端消息信封", "Send preview and peer message envelopes"),
        ("core/identity.py", "app/peer_bridge.py", "app/diplomat_orchestrator.py"),
        ("app/test_peer_identity_and_federation.py",),
    ),
    "worker": (
        "worker_studio", ("具备权限的派单、工作目录和流水线配置", "Authorized jobs, work directory and pipeline settings"),
        ("作业状态、验证结果和交付文件", "Job state, verification results and deliverables"),
        ("worker/daemon.py", "worker/runners.py", "worker/verifier.py"), ("app/test_cockpit_ui.py",),
    ),
    "protection": (
        "ring0_seal", ("受保护路径表、完整性清单与身份基线", "Protected path list, integrity manifest and identity baseline"),
        ("路径计数、清单存在状态与身份基线验证结果", "Path count, manifest presence and identity baseline check"),
        ("core/isolation_guard.py", "core/lineage.py", "core/release_integrity.py"), ("app/test_lineage_and_isolation.py",),
    ),
    "api_tools": (
        "skills_t0", ("可用能力、当前禁用策略与已登记工具定义", "Available capabilities, current disable policy and registered tool definitions"),
        ("当前向模型开放的结构化工具集合", "Structured tool set currently exposed to models"),
        ("app/tools.py", "app/api_tool_loop.py", "app/orchestrator_execution.py"),
        ("app/test_v065_api_tool_loop_and_evolve.py", "app/test_v070_encrypted_family_wizard.py"),
    ),
    "relay_security": (
        "cloud_relay", ("已配对联系人、签名消息信封与中继配置", "Peer pairings, signed message envelopes and relay settings"),
        ("信封校验结果与租户凭据密封传输", "Envelope validation results and sealed tenant credentials"),
        ("core/peer_protocol.py", "core/peer_crypto.py", "scripts/cloud_peer_hub.py"),
        ("app/test_peer_identity_and_federation.py", "app/test_v070_encrypted_family_wizard.py"),
    ),
    "l0": (
        "mem_drawers", ("本轮输入和活动会话状态", "Current request and active session state"),
        ("处理本轮请求所需的临时上下文", "Temporary context for the current request"),
        ("app/session_ctl.py", "app/context_ledger.py"), ("app/test_context_ledger.py",),
    ),
    "l1": (
        "mem_records", ("待办、截止日期、计时提醒与周期计划", "To-dos, due dates, timers and recurring plans"),
        ("未完成事项与当前启用计划的计数", "Open to-do and enabled plan counts"),
        ("scripts/heartbeat.py", "core/cron_plans.py"), ("app/test_v071_perf_voice_peer_and_plans.py",),
    ),
    "l2a": (
        "mem_records", ("画像、常用规则和可选使用习惯", "Profile, standing rules and optional preferences"),
        ("每轮可取用的默认偏好与约束", "Default preferences and constraints available per turn"),
        ("app/config.py", "scripts/memory_guard.py"), ("app/test_memory_tree.py",),
    ),
    "l2b": (
        "mem_records", ("主题索引、主题资料与用户请求", "Topic index, topic notes and user request"),
        ("仅取用与当前问题匹配的主题", "Topic material relevant to the current request"),
        ("app/router.py", "scripts/memory_index.py"), ("app/test_memory_tree.py",),
    ),
    "l3": (
        "mem_drawers", ("本地对话账本、抽屉条目和归档文件", "Local conversation ledger, drawer entries and archives"),
        ("按需检索、抽屉汇总、过期项归档及容量管理", "On-demand recall, drawer summaries, expiry archiving and storage limits"),
        ("app/context_ledger.py", "app/memory_tree.py", "scripts/memory_guard.py", "scripts/blackbox_trim.py"),
        ("app/test_context_ledger.py", "app/test_memory_tree.py"),
    ),
}


def _technical(row: dict, l: Localize, root: Path, modules: Mapping[str, dict]) -> None:
    if row["id"] not in _TECH:
        return  # A source-file reference is optional for a functional node.
    ref, inputs, outputs, sources, tests = _TECH[row["id"]]
    row.update(
        contracts={"inputs": l(*inputs), "outputs": l(*outputs)},
        modules=[
            {"path": rel, "lines": modules[rel]["lines"], "budget": 1650,
             "summary": modules[rel].get("doc") or l("该源文件未提供摘要。", "Source summary unavailable.")}
            for rel in sources if rel in modules
        ],
        tests=[rel for rel in tests if (root / rel).is_file()],
        arch_card_ref=ref,
    )


def _memory(
    l: Localize, data: Path, plan_count: int | None, developer_mode: bool,
) -> tuple[dict[str, Any], int | None]:
    from scripts.memory_guard import BUDGETS

    def layer(
        layer_id: str, title: tuple[str, str], description: tuple[str, str],
        status: str, metrics: list[str], effect: tuple[str, str],
        files: list[dict] | None = None, capacity: list[dict] | None = None,
    ) -> dict[str, Any]:
        label = l(*title)
        row = {
            "id": layer_id, "title": f"{layer_id.capitalize()} · {label}" if developer_mode else label,
            "description": l(*description), "status": status, "metrics": metrics,
            "unplugged_description": l(*effect), "action": "memory",
        }
        if developer_mode:
            row.update(files=files or [], depends_on=["planner" if layer_id == "l1" else "core"], capacity=(capacity or []) + [
                {"title": item["path"], "lines": item["lines"], "limit": item["limit"]}
                for item in files or [] if item["limit"] is not None
            ])
        return row

    def file_row(relative: str, limit: int | None = None, *, count_todos: bool = False) -> tuple[dict, int]:
        path = _file(data / relative)
        lines, undone = _text_stats(path, count_todos=count_todos) if developer_mode or count_todos else (None, 0)
        return _file_row(relative, path, lines, limit), undone

    today, today_open = file_row("dashboard/TODAY.md", BUDGETS["today"], count_todos=True)
    todos, todo_open = file_row("dashboard/todos.md", count_todos=True)
    active_items = today_open + todo_open if today["lines"] is not None or todos["lines"] is not None else None
    notes = [
        file_row("memory/profile.md")[0],
        file_row("memory/rules.md")[0],
        file_row("memory/persona_model.md", BUDGETS["persona"])[0],
    ]
    index, _ = file_row("memory/vault/INDEX.md", BUDGETS["vault_index"])
    vault = _directory(data / "memory" / "vault")
    topics = [
        path for path in sorted(vault.glob("*.md"))
        if path.name.casefold() != "index.md" and _file(path) is not None
    ] if vault else []
    tree_rel, ledger_rel = "memory/memory_tree.db", "memory/context_ledger.db"
    tree, ledger = _file(data / tree_rel), _file(data / ledger_rel)
    entries, drawers, legacy_drawers = _counts(tree, (
        "SELECT COUNT(*) FROM drawer_entries",
        "SELECT COUNT(DISTINCT drawer) FROM drawer_entries",
        "SELECT COUNT(*) FROM drawers",
    ))
    turns, = _counts(ledger, ("SELECT COUNT(*) FROM turns",)) if developer_mode else (None,)
    has_notes = any(row["exists"] for row in notes[:2])
    base_lines = sum(row["lines"] or 0 for row in notes[:2])
    l1_metrics = [] if active_items is None else [l(f"{active_items} 项待办", f"{active_items} open to-dos")]
    if plan_count is not None:
        l1_metrics.append(l(f"{plan_count} 条已启用计划", f"{plan_count} enabled plans"))
    l3_metrics = []
    drawer_count = drawers if drawers is not None else legacy_drawers
    if drawer_count is not None:
        l3_metrics.append(l(f"{drawer_count} 个资料抽屉", f"{drawer_count} drawers"))
    elif tree or ledger:
        l3_metrics.append(l("本地记录库已建立", "Local record store exists"))
    else:
        l3_metrics.append(l("开始保存记录后可回查", "Recall becomes available when records are saved"))
    l1_files, l2a_capacity, l2b_files, l3_files = [], [], [], []
    if developer_mode:
        l1_files = [today, todos] + [file_row(rel)[0] for rel in ("memory/reminders.json", "memory/cron_plans.json")]
        l2a_capacity = [{"title": l("画像与规则合计", "Profile and rules combined"),
                         "lines": base_lines if has_notes and all(row["lines"] is not None or not row["exists"] for row in notes[:2]) else None, "limit": BUDGETS["core_l2a"]}]
        l2b_files = [index] + [file_row(f"memory/vault/{path.name}", BUDGETS["vault_card"])[0] for path in topics]
        monthly, daily = _archive_counts(data)
        l3_metrics += [l(f"{monthly} 个月归档文件", f"{monthly} monthly archives"),
                       l(f"近 14 天有 {daily} 份运行记录", f"{daily} run logs in the last 14 days")]
        if entries is not None:
            l3_metrics.append(l(f"抽屉条目 {entries} 条", f"{entries} drawer entries"))
        if turns is not None:
            l3_metrics.append(l(f"对话记录 {turns} 轮", f"{turns} conversation turns"))
        today_date = date.today()
        l3_files = [
            _file_row(tree_rel, tree), _file_row(ledger_rel, ledger),
            _file_row("memory/.memory_fts.db", _file(data / "memory" / ".memory_fts.db")),
            _file_row("memory/drawers/", _directory(data / "memory" / "drawers")),
            file_row(f"logs/{today_date:%Y-%m}.md")[0],
            file_row(f"logs/blackbox/{today_date:%Y-%m-%d}.md", 400)[0],
        ]

    flow_specs = (
        (("写前四问过滤", "Four questions before saving"),
         ("写入前判断是否需要近期跟进、以后复用或明确保存，并排除临时内容。",
          "Before saving, check for upcoming follow-up, future reuse, an explicit request to remember, or transient content.")),
        (("已完成项归档", "Archive completed items"),
         ("完成的待办转入当月归档。", "Completed to-dos move to the current monthly archive.")),
        (("memory_guard.py", "memory_guard.py"),
         ("整理过期事项，刷新索引与抽屉摘要，检查各层容量。", "Archives expired items, refreshes indexes and drawer summaries, and checks capacity.")),
        (("dream_consolidate.py", "dream_consolidate.py"),
         ("从用户原话提取长期记忆候选，写入待审清单。", "Extracts candidate memories from the user's words for review.")),
        (("blackbox_trim.py", "blackbox_trim.py"),
         ("运行记录按 14 天、单日 400 行和总量 5 MB 管理。", "Keeps run logs within 14 days, 400 lines per day and 5 MB total.")),
    ) if developer_mode else ()
    layers = [
        layer("l0", ("当前请求", "Current request"),
              ("用于理解和完成当前请求的临时工作内容。", "Temporary working context used to handle the current request."),
              "lit", [l("随本轮处理临时使用", "Used during the current turn")],
              ("将无法引用当前请求中的前文。", "The request could no longer refer to earlier details in this turn.")),
        layer("l1", ("待办与近期安排", "To-dos and upcoming plans"),
              ("保存近期要做的事、具体提醒和到期计划。", "Keeps upcoming work, reminders and plans that come due."),
              "lit" if today["exists"] or todos["exists"] or plan_count else "dormant", l1_metrics,
              ("近期事项与计划将无法自动带入回答。", "Upcoming items and plans would no longer be included automatically."),
              l1_files),
        layer("l2a", ("使用习惯", "Standing preferences"),
              ("保存称呼、工作方式以及需要长期遵守的约定。", "Keeps how you like to be addressed, how you work and your standing instructions."),
              "lit" if has_notes else "dormant",
              [l("已有常用约定", "Standing preferences saved")] if has_notes else [],
              ("将使用通用设置，仍可在当前请求里补充要求。", "General defaults would apply, and you could still give instructions in the request."),
              notes, l2a_capacity),
        layer("l2b", ("主题资料", "Topic notes"),
              ("按主题整理长期资料，遇到相关问题时取用。", "Keeps longer-lived notes by topic and recalls them when relevant."),
              "lit" if topics and index["exists"] else ("degraded" if topics else "dormant"),
              [l(f"{len(topics)} 份主题资料", f"{len(topics)} topic notes")],
              ("仍可继续当前工作，相关主题资料不会自动带入。", "Current work could continue without automatic topic recall."),
              l2b_files),
        layer("l3", ("历史记录与账本", "History and ledgers"),
              ("按需回查过去的对话、笔记与账目。", "Looks up earlier conversations, notes and ledger entries on demand."),
              "lit" if tree or ledger else "dormant", l3_metrics,
              ("历史查询将暂停，近期事项与常用约定仍可使用。", "Historical lookup would pause while upcoming work and standing preferences remain available."),
              l3_files),
    ]
    return {
        "intro": l("当前请求先用眼前的信息。需要长期资料时，Jarvis 按相关主题或时间查找。",
                   "Jarvis starts with the current request and looks up longer-lived material by topic or date as needed."),
        "layers": layers,
        "flows": [{"title": l(*title), "description": l(*description)} for title, description in flow_specs],
    }, active_items


def _parts(
    l: Localize, root: Path, data: Path, config: Path, env: Path,
    modules: Mapping[str, dict], skills: Mapping[str, dict],
    route: tuple[int, int, int], plans: tuple[int | None, int | None],
    peer_state: tuple[int | None, bool, bool], voice_ready: bool, channel_state: tuple[list[str], int, str],
    developer_mode: bool, live_server: bool, worker_online: bool, tool_states: Mapping[str, str],
) -> list[dict[str, Any]]:
    def part(
        part_id: str, area: str, title: tuple[str, str], description: tuple[str, str],
        status: str, metrics: list[str], effect: tuple[str, str], action: str,
        dependencies: dict[str, tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        fallbacks = {key: l(*value) for key, value in (dependencies or {}).items()}
        return {
            **({"area": area} if developer_mode else {}),
            "id": part_id, "title": l(*title), "description": l(*description), "status": status,
            "metrics": metrics, "unplugged_description": l(*effect), "action": action,
            "fixed": part_id in {"core", "protection"}, "depends_on": list(fallbacks), "fallback": fallbacks,
        }

    connected, total_routes, alternative_routes = route
    enabled, total_plans = plans
    peer_count, relay, bridge = peer_state
    channel_metrics, _, channel_status = channel_state
    lit = sum(row.get("state") == "LIT" for row in skills.values())
    entry_sources = ("app/jarvis_hud.py", "jarvis_ctl.py", "scripts/cockpit_server.py")
    entry_sources_present = sum(path in modules for path in entry_sources)
    home_ready, worker_online, worker_status = _worker_status(data, config, env, skills, worker_online)
    route_status = (
        "lit" if connected and connected == total_routes
        else "degraded" if connected or alternative_routes
        else "dormant"
    )
    route_metrics = [
        l(f"{connected}/{total_routes} 种用途的首选模型可用", f"{connected}/{total_routes} primary routes available"),
        l(f"{alternative_routes} 个备用目标可用", f"{alternative_routes} fallback targets available"),
    ]
    voice_metrics = [l("离线转写已就绪", "Offline transcription ready") if voice_ready
                     else l("离线转写尚未就绪", "Offline transcription needs setup")]
    if sys.platform == "win32":
        voice_metrics.append(l("可选择系统语音输入", "Windows dictation is offered"))
    else:
        voice_metrics.append(l("可继续键盘输入", "Keyboard input remains available"))
    plan_metrics = [l(f"{enabled}/{total_plans} 条计划已启用", f"{enabled}/{total_plans} plans enabled")] if enabled is not None else [
        l("暂无法读取计划", "Plan store is unavailable")
    ]
    skill_metrics = [l(f"{lit}/{len(skills)} 项能力已启用", f"{lit}/{len(skills)} skills active")]
    peer_metrics = [l(f"{peer_count} 个已配对助手", f"{peer_count} paired assistants")] if peer_count is not None else [
        l("暂无法读取配对记录", "Pairing store is unavailable")
    ]
    peer_metrics.append(l("消息中继已配置", "Message relay configured") if relay else
                        l("尚未配置消息中继", "Message relay needs setup"))
    worker_metrics = [
        l("工坊目录可用", "Worker directory available") if home_ready else
        l("工坊目录尚未配置", "Worker directory needs setup"),
        l("本机工坊正在监听", "Local worker listening") if worker_online else
        l("本机工坊未运行", "Local worker inactive") if live_server else
        l("随工坊进程启动", "Starts with the worker"),
    ]
    if developer_mode:
        plan_metrics.append(l(f"最多启用 {MAX_ACTIVE_PLANS} 条计划", f"Up to {MAX_ACTIVE_PLANS} enabled plans"))
        skill_metrics.append(l(f"{len(modules)} 个源代码模块已计入", f"{len(modules)} source modules catalogued"))

    rows = [
        part("core", "core", ("核心管家底座", "Jarvis core"),
             ("消息调度 · 记忆底座 · 身份识别", "Message dispatch, memory and identity"),
             "lit" if entry_sources_present else "dormant",
             [l(f"{entry_sources_present} 个入口随应用提供", f"{entry_sources_present} entry points included")],
             ("主体在演示中保持运行。", "The core stays active in the simulation."), "config"),
        part("brain", "brain", ("模型档位与思维路由", "Model routing"),
             ("按任务类型、附件和指定模式选择适合的模型，保留可用的备用选择。",
              "Chooses a model based on the task, its attachments and the requested mode, with fallback options where available."),
             route_status, route_metrics,
             ("自动模型选择及模型回答暂停。已保存的资料仍可查看。",
              "Automatic model selection and generated replies would pause. Saved material would remain available."), "brain"),
        part("voice", "entry", ("语音听写模块", "Voice dictation"),
             ("把麦克风声音转成可预览和编辑的文字，再由你决定何时发送。",
              "Turns microphone audio into a preview you can edit and send when ready."),
             "lit" if voice_ready else ("degraded" if sys.platform == "win32" else "dormant"), voice_metrics,
             ("继续用键盘输入和编辑已有草稿。", "Continue typing and editing existing drafts."), "config",
             {"brain": ("仍可离线转写和编辑，生成式回答需要模型。",
                        "Offline transcription and editing can continue. Generated replies need a model.") if voice_ready else
                        ("可以键入请求并编辑已有草稿。自动回答需模型在线。",
                         "You can type requests and edit existing drafts. Generated replies need a model.")}),
        part("planner", "execution", ("本地长期计划器", "Local long-term planner"),
             ("记录要提醒的事项，跟踪阶段进度，并在约定时间提醒或准备下一步。",
              "Keeps reminders, tracks progress and can prepare the next step at the scheduled time."),
             "degraded" if enabled is None else ("lit" if enabled else "dormant"), plan_metrics,
             ("暂停按时间触发，保留已保存的安排。", "Timed runs would pause and saved plans would remain available."), "memory",
             {"brain": ("固定提醒仍可按时触发，动态内容要等模型恢复。",
                        "Fixed reminders can still fire. Dynamic content waits for a model."),
              "skills": ("已有计划可查看，暂停通过对话添加或调整计划。",
                         "Saved plans remain visible. Adding or changing them through chat would pause.")}),
        part("skills", "skills", ("技能接入与授权", "Skill access"),
             ("按需处理待办、笔记、文档和其他已连接的操作。",
              "Handles to-dos, notes, documents and other enabled actions on request."),
             "lit" if lit else ("degraded" if any(s.get("state") == "DEGRADED" for s in skills.values()) else "dormant"),
             skill_metrics,
             ("仍可聊天和查看资料，暂停从对话触发这些操作。",
              "Chat and saved material remain available. Invoking these actions through chat would pause."), "skills",
             {"brain": ("已配置能力可通过自己的入口使用，对话不会替你发起操作。",
                        "Configured skills remain available through their own controls. Chat would stop invoking them.")}),
        part("channels", "channels", ("手机与微信通道", "Mobile and WeChat channels"),
             ("从桌面、手机或已配置的外部渠道接收请求，并把结果送回对应入口。",
              "Accepts requests from the desktop, phone or configured external channels and returns results through the appropriate entry."),
             channel_status, channel_metrics,
             ("暂停转发和外部通知。可以在本机查看需要跟进的工作。",
              "Forwarding and external notifications would pause. Follow-up items remain visible locally."), "links"),
        part("peers", "channels", ("伙伴管家互联", "Paired assistant collaboration"),
             ("为已配对的助手准备消息和附件，让你检查草稿后再发送。",
              "Prepares messages and attachments for paired assistants, with a draft to review before sending."),
             "degraded" if peer_count is None or (peer_count and not relay) else ("lit" if peer_count and relay else "dormant"),
             peer_metrics,
             ("草稿保留在本地，暂停向其他助手发送。",
              "Drafts remain local and delivery to other assistants would pause."), "links",
             {"channels": ("可以继续准备草稿，恢复收发后再交付。",
                           "You can keep preparing drafts for delivery when channels are available."),
              "brain": ("仍可手工准备消息，自动起草与整理摘要暂停。",
                        "You can still compose messages manually. Generated drafts and summaries would pause.")}),
        part("worker", "execution", ("独立任务工坊", "Independent worker"),
             ("把耗时的文件处理和流水线作业交给独立工作环境，汇报进度和产物。",
              "Runs longer file-processing and workflow jobs in a separate work environment and reports progress and deliverables."),
             worker_status, worker_metrics,
             ("暂停新派单。工坊已接收的作业仍按自身状态处理。",
              "New dispatches would pause. Jobs already accepted by the worker follow its own queue."), "worker",
             {"skills": ("可继续从工坊入口查看已有作业，通过对话派单暂停。",
                         "Existing jobs stay visible in the worker. Chat dispatch would pause."),
              "brain": ("工坊可继续处理已接收的作业，助手不再自动整理派单内容。",
                        "The worker can keep processing accepted jobs. The assistant would stop preparing job requests.")}),
    ]
    if developer_mode:
        protected, manifest, baseline, git = _protected_status(root, data)
        atomic_tools, enabled_tools, disabled_tools = _api_tool_stats(tool_states) if tool_states else (None, None, None)
        signed_envelopes = "core/peer_protocol.py" in modules and "app/peer_bridge.py" in modules
        local_identity = _file(data / "memory" / ".agent_identity.json") is not None
        relay_status = "lit" if relay and signed_envelopes and local_identity else ("degraded" if relay else "dormant")
        rows.extend([
            part("protection", "core", ("核心防护与自演进引擎", "Core protection and self-evolution"),
                 ("核对受保护路径、完整性清单与当前身份基线。",
                  "Shows protected path coverage, integrity manifest presence and the current identity baseline."),
                 "lit" if protected and manifest and baseline else ("degraded" if protected else "dormant"),
                 [l(f"{protected} 条受保护路径", f"{protected} protected paths"),
                  l("完整性清单存在", "Integrity manifest present") if manifest else
                  l("尚无完整性清单", "Integrity manifest missing"),
                  l("身份基线验证通过", "Identity baseline verified") if baseline else
                  l("身份基线未通过验证", "Identity baseline could not be verified"),
                  l("检测到 Git 和工作树", "Git and a checkout present") if git else
                  l("Git 或工作树不可用", "Git or checkout unavailable")],
                 ("核心保护固定在底座上，推演期间始终保留完整性校验和回滚基线。",
                  "This fixed part preserves integrity checks and the rollback baseline during simulations."), "config"),
            part("api_tools", "core", ("纯 API 工具闭环与结果门禁", "API tool loop and result checks"),
                 ("按实例禁用策略开放结构化工具，核对停止状态与工具结果后再确认完成。",
                  "Exposes structured tools under the instance policy and checks the stop status and tool results before confirming completion."),
                 "degraded" if enabled_tools is None else ("lit" if enabled_tools else "dormant"),
                 [l(f"已登记 {atomic_tools} 项工具", f"{atomic_tools} registered tools"),
                   l(f"{enabled_tools} 个实例已启用工具", f"{enabled_tools} tools enabled on this instance"),
                  l(f"{disabled_tools} 个工具受禁用策略约束", f"{disabled_tools} registered tools disabled by policy")]
                 if enabled_tools is not None else [l("暂无法读取工具策略", "Tool policy unavailable")],
                 ("模型可继续生成文字，结构化工具调用暂停。",
                  "Models could still generate text while structured tool calls pause."), "skills",
                 {"brain": ("工具仍可从其入口操作，模型发起的调用暂停。",
                            "Tools remain accessible through their own controls. Model calls would pause."),
                  "skills": ("仍可查看工具定义，依赖未启用能力的操作不可调用。",
                             "Definitions remain visible. Actions that depend on inactive skills would be unavailable.")}),
            part("relay_security", "cloud", ("跨管家信封加密与中继防线", "Peer envelope and relay security"),
                 ("按配对关系验证签名。租户凭据通过 X25519 与 AES-GCM 密封，首次连接固定中继公钥（TOFU）。每租户推送限每小时 12 次、每天 48 次。",
                  "Verifies message signatures against pairings. Tenant credentials are sealed with X25519 and AES-GCM, with TOFU relay key pinning. Tenant pushes are limited to 12 per hour and 48 per day."),
                 relay_status,
                 [l("可处理签名消息信封", "Signed envelope handling present") if signed_envelopes else
                  l("签名消息处理组件不可用", "Signed envelope handling unavailable"),
                  l("本地身份记录存在", "Local identity record present") if local_identity else
                  l("尚无本地身份记录", "Local identity record missing"),
                  l("租户桥接已配置", "Tenant bridge configured") if bridge else
                  l("租户桥接未配置", "Tenant bridge unconfigured")],
                 ("模拟暂停中继收发。当前实例的身份和配对关系仍保留。",
                  "Relay delivery would pause in the simulation. The local identity and pairings remain saved."), "links",
                 {"channels": ("中继没有可用收发通道，配对记录仍可查看。",
                               "Relay delivery would be unavailable. Pairings remain visible.")}),
        ])
        peer_row = next(row for row in rows if row["id"] == "peers")
        peer_row["depends_on"].append("relay_security")
        peer_row["fallback"]["relay_security"] = l(
            "草稿仍可保存，签名中继消息暂缓交付。",
            "Drafts remain available. Signed relay delivery would pause.",
        )
    return rows


def _overview(
    l: Localize, route: tuple[int, int, int], lit_count: int, skill_total: int, open_items: int | None,
    voice_ready: bool, providers: set[str], channel_count: int, channel_total: int, plan_count: int | None,
    peer_count: int | None, relay: bool,
) -> dict[str, Any]:
    connected, route_count, _ = route
    channels = l(f"可用通道 {channel_count}/{channel_total}", f"{channel_count}/{channel_total} channels listening or configured")
    routes = l(f"已点亮槽位 {connected}/{route_count}", f"{connected}/{route_count} primary routes available")
    skills = l(f"已启用技能 {lit_count}/{skill_total}", f"{lit_count}/{skill_total} skills active")
    todos = "—" if open_items is None else open_items
    plans = "—" if plan_count is None else plan_count
    recall = l(f"待办 {todos} · 计划 {plans}", f"To-dos {todos} · Plans {plans}")
    delivery = l(f"已配对管家 {peer_count}", f"{peer_count} paired assistants") if peer_count is not None else channels
    pipeline = (
        ("receive", ("收到请求", "Receive the request"),
         ("从常用入口收取请求。", "Receives your request."),
         channels, "parts", "channels"),
        ("route", ("理解与选脑", "Understand and route"),
         ("按任务选择合适的模型。", "Chooses a model for the task."),
         routes, "parts", "brain"),
        ("recall", ("取用记忆", "Recall"),
         ("调出相关安排与资料。", "Looks up relevant context."),
         recall, "memory", "l2b"),
        ("execute", ("调动工具执行", "Run the tools"),
         ("调用已启用的能力。", "Runs the available tools."),
         skills, "parts", "skills"),
        ("reply", ("整理回复与归档", "Prepare the reply and archive"),
         ("回传结果并按设置留档。", "Returns results and saves a record."),
         delivery, "parts", "core"),
    )
    todo = l("说出待办和截止时间后，它会进入近期安排。", "Give Jarvis a task and due date to save with upcoming work.")
    if open_items is not None:
        todo += l(f"当前有 {open_items} 项未完成。", f" There are {open_items} open to-dos now.")
    if "agy" in providers:
        voice = l("Antigravity 已连接，符合条件的语音可以直接交模型处理。也可以发送微信转写的文字。",
                  "Antigravity is connected. Supported audio can go directly to the model, and WeChat transcripts can also be sent as text.")
    elif voice_ready:
        voice = l("先复用微信已有的转写。只有原声时，SenseVoice 可在本机转写后交给可用模型。",
                  "Jarvis can reuse a WeChat transcript or transcribe audio locally with SenseVoice before passing the text to an available model.")
    else:
        voice = l("可以发送微信已转写的文字。原声需接通支持语音的模型，或安装离线转写。",
                  "Send an existing WeChat transcript as text. Direct audio needs a compatible model or offline transcription.")
    if "agy" not in providers:
        text_routes = [name for name, present in (
            ("GPT", bool(providers & {"codex", "watergate", "watergate_openai"})),
            ("DeepSeek", "domestic" in providers),
        ) if present]
        if text_routes:
            voice += l(f"可用的文字路线包括{'、'.join(text_routes)}。", f" Available text routes include {' and '.join(text_routes)}.")
    plan = l("设置固定提醒或按阶段生成内容。", "Schedule a fixed reminder or generate content in stages.")
    if plan_count is not None:
        plan += l(f"当前已启用 {plan_count} 条。", f" {plan_count} plans are enabled now.")
    if not connected:
        plan += l("动态内容需要先连接模型。", " Connect a model for generated content.")
    if peer_count == 0:
        peer = l("先用 6 位配对码连接另一位助手，再准备消息，核对后发送。",
                 "Pair with another assistant using a six-digit code, then prepare and review a message before sending.")
    elif peer_count and relay:
        peer = l(f"可从 {peer_count} 个配对助手中选收件人，准备消息或附件并先复核。",
                 f"Choose from {peer_count} paired assistants and review the message or attachment before sending.")
    else:
        peer = l("草稿和附件可在本机准备。发送前需配置中继并确认配对关系。",
                 "Prepare the draft and attachments locally. Delivery requires a configured relay and a confirmed pairing.")
    route_step = ("route",) if connected else ()
    scenario_specs = (
        ("todo", ("日常交代待办", "Hand off a to-do"), todo, ("receive", *route_step, "recall", "execute", "reply")),
        ("voice", ("发送语音消息", "Send a voice message"), voice, ("receive", *route_step, "execute", "reply")),
        ("plan", ("制定长期计划", "Set a long-term plan"), plan, ("receive", *route_step, "recall", "execute", "reply")),
        ("peer", ("伙伴管家传话", "Message a paired assistant"), peer, ("receive", "execute", "reply") if peer_count else ("receive", "reply")),
    )
    summary = [routes, skills, channels]
    if voice_ready:
        summary.append(l("离线语音转写已就绪", "Offline transcription ready"))
    if plan_count is not None:
        summary.append(l(f"{plan_count} 条计划已启用", f"{plan_count} plans enabled"))
    if peer_count is not None:
        summary.append(l(f"{peer_count} 个已配对助手", f"{peer_count} paired assistants"))
    return {
        "definition": l(
            "Jarvis 是你的个人助手，会接收你的请求，取用相关资料并帮你完成工作。",
            "Jarvis is your personal assistant, taking requests and using relevant information to get the work done.",
        ),
        "summary": summary,
        "steps": [
            {"id": key, "title": l(*title), "description": l(*description),
             "metric": metric, "target_tab": tab, "target_id": target}
            for key, title, description, metric, tab, target in pipeline
        ],
        "scenarios": [
            {"id": key, "title": l(*title), "description": description, "steps": list(steps)}
            for key, title, description, steps in scenario_specs
        ],
    }


def build_arch_blueprint(
    lang: str, *, root_dir: Path, data_dir: Path, config_path: Path, env_path: Path,
    modules: Mapping[str, dict], skills: list[dict], slots_overview: Mapping[str, Any],
    developer_mode: bool, live_server: bool, local_listeners: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Build the public blueprint or its verified developer projection."""
    def l(zh: str, en: str) -> str:
        return en if lang == "en" else zh

    root, data, config, env = map(Path, (root_dir, data_dir, config_path, env_path))
    skill_index = {row["id"]: row for row in skills}
    lit_count = sum(row.get("state") == "LIT" for row in skills)
    slots = slots_overview or {}
    providers = set(slots["connected_providers"]) if "connected_providers" in slots else None
    routes = _route_stats(slots, providers)
    plan_stats = _plan_stats(data)
    peer_stats = _peer_stats(data, env)
    voice_ready = _voice_status(data)
    listeners = local_listeners if local_listeners is not None else {
        "desktop": _check_listener("JARVIS_IPC_PORT", 47291, env, live_server),
        "mobile": _check_listener("JARVIS_MOBILE_PORT", 47292, env, live_server),
        "worker": _check_listener("WORKER_CTL_PORT", 47293, env, live_server),
    }
    channel_stats = _channels(l, env, skill_index, peer_stats[2], live_server, listeners)
    memory, open_items = _memory(l, data, plan_stats[0], developer_mode)
    states = {}
    if developer_mode:
        try:
            states = _tool_states(data, env, skill_index, peer_stats[0], peer_stats[2], peer_stats[1])
        except (ImportError, OSError, ValueError):
            pass
    parts = _parts(
        l, root, data, config, env, modules, skill_index, routes, plan_stats, peer_stats,
        voice_ready, channel_stats[:3], developer_mode, live_server, listeners["worker"], states,
    )
    brain = next(part for part in parts if part["id"] == "brain")
    for slot in slots.get("slots", ()):
        targets = (slot.get(key) for key in ("primary", "fallback_1", "fallback_2"))
        active = next((target for target in targets if _route_available(target, providers)), None)
        if active:
            model = active.get("display_label") or active.get("model") or active["provider_id"]
            brain["metrics"].append(f"{slot.get('title') or slot['slot']} · {model}")
    if developer_mode:
        for row in (*parts, *memory["layers"]):
            _technical(row, l, root, modules)
        # Reuse the same snapshot as the parts view. No extra probes or account identifiers.
        deployment = {
            "desktop": listeners["desktop"] if live_server else None,
            "mobile": listeners["mobile"] if live_server else None,
            "worker": listeners["worker"] if live_server else None,
            "primary": routes[0], "slots": routes[1], "alternatives": routes[2],
            "voice_ready": voice_ready, "plans": plan_stats[0], "peers": peer_stats[0], "bridge": peer_stats[2],
            "custom": slots.get("custom_provider_count"),
            "routes": [
                {"title": slot.get("title") or slot.get("slot"),
                 "primary": _route_available(slot.get("primary"), providers),
                 "backups": sum(_route_available(slot.get(k), providers) for k in ("fallback_1", "fallback_2"))}
                for slot in slots.get("slots", ())
            ],
            "services": {
                key: "blocked" if row.get("state") == "BLOCKED"
                else _remote_channel(row, key == "cloud.relay" and peer_stats[1])
                for key, row in skill_index.items()
            },
        }
    return {
        "developer_mode": bool(developer_mode),
        **({"tree": {"channels": channel_stats[3], "tools": states, "deployment": deployment}}
           if developer_mode else {}),
        **_presentation_session(live_server, developer_mode),
        "overview": _overview(
            l, routes, lit_count, len(skills), open_items, voice_ready, providers or set(),
            channel_stats[1], len(channel_stats[0]), plan_stats[0], peer_stats[0], peer_stats[1],
        ),
        "parts": parts,
        "memory": memory,
    }
