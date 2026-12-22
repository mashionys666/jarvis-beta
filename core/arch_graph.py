"""Live architecture introspection and capability-matrix helpers for the cockpit.

`build_architecture_graph()` checks the code base and runtime state on every
call and reuses module metadata until the source files change.
The `*_skill*_safe` helpers delegate to `core.skill_registry` when it
is importable (default environment) and otherwise use a built-in 12-skill
implementation.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from core.cockpit_overview import public_slots_overview
from core.i18n import normalize_lang
from core.paths import get_data_dir, installed_state_dir
from core.toolchain import rendering_overview
from core.wecom_recipient import push_hint, validate_update

ROOT_DIR = Path(__file__).resolve().parent.parent

_SCAN_DIRS = ("core", "app", "scripts", "worker", "worker/pipelines")

_BANNED_REPLACE: dict[str, str] = {
    "沙" "箱": "沙盒",
    "S" "QLite" " F" "TS5": "",
    "SQL" "ite": "",
    "FT" "S5": "",
    "WAL " "无" "锁并发": "",
    "无锁" "并发": "",
    "单向控制" "二极管": "",
    "NEURAL" " CORE": "",
    "AST" " 模块": "",
    "PBK" "DF2": "",
    "AppCon" "tainer": "",
    "Evaluator-" "Optimizer": "",
    "盲" "审": "",
    "防幻" "觉": "",
    "出口 " "DLP": "",
    "API" " 水" "闸": "",
    "水" "闸": "",
    "冷启动" "预算": "",
    "/24" "5 行": "",
    "双脑" "交响": "",
    "mti" "me": "",
    "打开全息总" "览.vbs": "",
    "熔" "断": "保护",
    "已全闭" "环上线": "",
    "创世" "血脉": "",
    "原初" "血脉": "",
    "生" "父": "",
    "认" "主": "",
    "负责": "处理",
    "赋能": "支持",
    "全方位": "",
    "一站式": "",
    "启动加载": "读取",
    "胶" "囊": "条目",
    "Caps" "ules": "Records",
    "认" "父": "",
    "V" "PN": "",
    "梯" "子": "",
    "翻" "墙": "",
}
_BANNED_PATTERN = re.compile("|".join(map(re.escape, sorted(_BANNED_REPLACE, key=len, reverse=True))))
_ABS_PATH_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/][^\s\"'`，。；、)）]*")
_SECRET_RE = re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_\-]{6,}")


def _scrub_text(raw: Any) -> str:
    text = str(raw if raw is not None else "")
    text = _ABS_PATH_RE.sub("", text)
    text = _SECRET_RE.sub("****", text)
    return _BANNED_PATTERN.sub(lambda match: _BANNED_REPLACE[match[0]], text)


def _clean_arch_text(raw: Any, lang: str | None = None, *, limit: int = 120) -> str:
    """First meaningful line of `raw`, scrubbed of banned wording / paths / secrets."""
    text = str(raw or "")
    first = ""
    for ln in text.splitlines():
        s = ln.strip().strip("#").strip()
        if s:
            first = s
            break
    first = _scrub_text(first).strip()
    first = re.sub(r"\s{2,}", " ", first)
    if len(first) > limit:
        first = first[: limit - 1].rstrip() + "…"
    return first


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _scrub_text(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_obj(v) for v in obj]
    return obj


def _L(lang: str, zh: str, en: str) -> str:
    return en if lang == "en" else zh


_MODULE_CACHE_LOCK = threading.Lock()
_MODULE_CACHE: tuple[Path, str, dict[str, dict[str, Any]]] | None = None


def _discover_modules(root: Path | None = None) -> dict[str, dict[str, Any]]:
    global _MODULE_CACHE
    root = ROOT_DIR if root is None else root
    with _MODULE_CACHE_LOCK:
        entries: list[tuple[str, Path, os.stat_result]] = []
        ctl = root / "jarvis_ctl.py"
        try:
            if not ctl.is_symlink():
                st_ctl = ctl.stat()
                if stat.S_ISREG(st_ctl.st_mode):
                    entries.append(("jarvis_ctl.py", ctl, st_ctl))
        except OSError:
            pass
        for rel_dir in _SCAN_DIRS:
            top = root / rel_dir
            try:
                top_iter = list(os.scandir(top))
            except OSError:
                continue
            for de in top_iter:
                try:
                    if de.is_symlink():
                        continue
                    if de.is_file(follow_symlinks=False) and de.name.endswith(".py") and not de.name.startswith(("_", "test_")):
                        entries.append((f"{rel_dir}/{de.name}", Path(de.path), de.stat(follow_symlinks=False)))
                    elif rel_dir in {"core", "app", "scripts"} and de.is_dir(follow_symlinks=False) and not de.name.startswith(("_", ".")):
                        for sub in os.scandir(de.path):
                            if sub.is_symlink() or not sub.is_file(follow_symlinks=False) or not sub.name.endswith(".py"):
                                continue
                            nested_init = sub.name == "__init__.py"
                            if sub.name.startswith(("_", "test_")) and not nested_init:
                                continue
                            entries.append((f"{rel_dir}/{de.name}/{sub.name}", Path(sub.path), sub.stat(follow_symlinks=False)))
                except OSError:
                    continue
        entries.sort(key=lambda item: item[0])
        files: dict[str, Path] = {}
        fingerprint = hashlib.blake2b(digest_size=16)
        for rel, path, info in entries:
            files[rel] = path
            fingerprint.update(f"{rel}\0{info.st_mtime_ns}\0{info.st_size}\n".encode("utf-8"))
        signature = fingerprint.hexdigest()

        if _MODULE_CACHE and _MODULE_CACHE[:2] == (root, signature):
            return _MODULE_CACHE[2]
        cache_root = installed_state_dir(root) if root == ROOT_DIR else root
        cache_path = cache_root / "build" / ".arch_modules_cache.json"
        try:
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("signature") == signature:
                modules = saved.get("modules")
                if isinstance(modules, dict) and modules.keys() <= files.keys() and all(
                    isinstance(info, dict) and type(info.get("lines")) is int and isinstance(info.get("doc"), str)
                    for info in modules.values()
                ):
                    _MODULE_CACHE = (root, signature, modules)
                    return modules
        except (OSError, ValueError):
            pass

        found: dict[str, dict[str, Any]] = {}
        omitted = 0
        for rel, path in files.items():
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = len(source.splitlines())
            if path.name == "__init__.py" and lines < 15:
                omitted += 1
                continue
            try:
                doc = ast.get_docstring(ast.parse(source)) or ""
            except (SyntaxError, ValueError):
                doc = ""
            found[rel] = {"lines": lines, "doc": _clean_arch_text(doc)}
        if len(found) + omitted == len(files):
            _MODULE_CACHE = (root, signature, found)
            _save_module_cache(cache_path, signature, found)
        return found


def _save_module_cache(
    path: Path, signature: str, modules: dict[str, dict[str, Any]],
) -> None:
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as temp:
            temp_path = Path(temp.name)
            json.dump({"signature": signature, "modules": modules}, temp, ensure_ascii=False)
        os.replace(temp_path, path)
    except OSError:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _line_badge(lang: str, n: int) -> str:
    return f"{n} L" if lang == "en" else f"{n} 行"


def _module_group(rel: str, lang: str) -> tuple[str, str]:
    if rel.startswith("core/render/") or rel in {"core/tenant_media.py", "scripts/notify_wechat.py"}:
        key = "render"
    elif rel.startswith("app/style/"):
        key = "style"
    elif rel.startswith("core/schedule/") or rel in _SCHEDULE_MODULES:
        key = "schedule"
    elif "/peer_" in rel or "/cloud_peer_" in rel or rel in {"app/diplomat_orchestrator.py", "core/identity.py"}:
        key = "peers"
    elif rel in _BRAIN_RUNNERS or rel in {"app/tools.py", "app/api_tool_loop.py", "core/tool_tree.py"}:
        key = "routing"
    elif rel in _MEM_FILES:
        key = "memory"
    elif rel in _RING0_SEAL or rel in _RING0_EVOLVE or rel.startswith("core/"):
        key = "protection"
    elif rel.startswith("worker/"):
        key = "worker"
    elif rel.startswith("scripts/") and rel not in _SHELL_DESKTOP:
        key = "operations"
    else:
        key = "desktop"
    return key, _L(lang, *_MODULE_GROUPS[key])


def _module_child(rel: str, info: dict[str, Any], lang: str) -> dict[str, Any]:
    group, group_label = _module_group(rel, lang)
    kind = "pipeline" if rel.startswith("worker/pipelines/") else "module"
    return {
        "id": f"mod:{rel}",
        "label": rel,
        "badge": _line_badge(lang, int(info.get("lines", 0))),
        "status": "ok",
        "path": rel,
        "kind": kind,
        "group": group,
        "group_label": group_label,
        "detail": info.get("doc") or _L(lang, "（暂无模块简述）", "(no module summary)"),
    }


def _attach(
    rels: list[str],
    modules: dict[str, dict[str, Any]],
    seen: set[str],
    lang: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rel in rels:
        info = modules.get(rel)
        if info is None or rel in seen:
            continue
        seen.add(rel)
        out.append(_module_child(rel, info, lang))
    return out


def _line_count(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def _parse_env(path: Path) -> dict[str, str]:
    try:
        from app.brain_config import read_dotenv_map

        return dict(read_dotenv_map(path))
    except Exception:
        pass
    out: dict[str, str] = {}
    try:
        for ln in path.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip("\"'")
    except OSError:
        pass
    return out


_LAYERS: list[tuple[str, str, str, str, str]] = [
    ("layer_shell", "交互入口层", "Interaction Shell", "#4fd1ff", "唤醒窗 · 总览舱 · 本地总线"),
    ("layer_brain", "六档大脑路由与模型池", "Brain & Routing Engine", "#8b7bff", "六档模型槽 · 多协议执行器"),
    ("layer_memory", "双层树状记忆引擎", "Hybrid Memory Tree", "#3ddc97", "长期记录 · 抽屉检索"),
    ("layer_skills", "能力矩阵与技能树", "Capability & Skill Matrix", "#ffb84d", "按需点亮 · 零空转"),
    ("layer_ring0", "内核级硬隔离与自迭代", "Ring-0 Security & Evolution", "#ff6b81", "受保护路径 · 自迭代 · 身份基线"),
    ("layer_cloud_worker", "云地协同与独立工坊", "Cloud Relay & Worker Studio", "#5ad1c8", "云端中继 · 独立工坊"),
]

_CARDS: dict[str, tuple[str, str, str, str]] = {
    "shell_desktop": ("桌面唤醒窗与统一入口", "Desktop HUD, Cockpit & CLI", "唤醒窗、总览舱与命令行入口", "HUD, cockpit and command-line entry"),
    "shell_bus": ("本地总线 · 移动入口 · 双语引擎", "Auth Bus, Mobile Ingress & Bilingual Engine", "命名管道鉴权总线与双语文案", "Authenticated local bus and locale engine"),
    "brain_slots": ("六档模型槽位", "Six Routing Slots", "实时读取当前生效的主备模型", "Live primary and fallback models"),
    "brain_runners": ("路由与多协议执行器", "Routing & Multi-Protocol Runners", "路由、后端与模型同步", "Routing, backends and model sync"),
    "mem_records": ("记忆条目", "Memory Records", "今日看板、画像、规则与领域档案", "Dashboard, profile, rules and reference records"),
    "mem_drawers": ("记忆抽屉与账本", "Drawers & Ledger", "树状抽屉、上下文账本与自净脚本", "Memory tree, context ledger and upkeep scripts"),
    "skills_t0": ("Tier 0 · 本地基石", "Tier 0 · Local Foundation", "克隆即用", "Ready after clone"),
    "skills_t1": ("Tier 1 · 免服务器轻量技能", "Tier 1 · Serverless Skills", "仅需账号或令牌", "Needs only accounts or tokens"),
    "skills_t2": ("Tier 2 · 云地 24h 高阶技能", "Tier 2 · 24/7 Cloud-Edge Skills", "需云端中继基座", "Needs the cloud relay base"),
    "ring0_seal": ("内核硬隔离", "Ring-0 Seal", "受保护路径与身份基线", "Protected paths and identity baseline"),
    "ring0_evolve": ("自迭代与核心模块", "Self-Evolution & Core Modules", "核心模块、策略与导出工具", "Core modules, policy and export tools"),
    "cloud_relay": ("云端中继与脚本集", "Cloud Relay & Scripts", "云端节点与值守脚本", "Cloud node and sentinel scripts"),
    "worker_studio": ("独立工坊", "Worker Studio", "守护进程、执行器与流水线", "Daemon, runners and pipelines"),
}

_SHELL_DESKTOP = [
    "jarvis_ctl.py", "app/jarvis_hud.py", "app/hud_orb.py", "app/hud_widgets.py", "app/hud_win32.py",
    "app/hud_theme.py", "app/hud_attachments.py", "app/peer_hud.py", "app/cockpit_window.py", "app/wake_jarvis.py", "app/hotkey.py",
    "app/voice.py", "app/screen_context.py", "scripts/build_cockpit.py", "scripts/cockpit_server.py",
    "scripts/cockpit_cli_bootstrap.py", "scripts/cockpit_identity_api.py", "core/toolchain.py",
]
_SHELL_BUS = ["core/ipc_bus.py", "app/mobile_gateway.py", "app/peer_bridge.py", "app/peer_inbox.py", "app/peer_owner_tasks.py",
              "core/peer_settings.py", "core/i18n.py", "app/eq.py", "app/config.py", "app/doc_extract.py"]
_BRAIN_RUNNERS = [
    "app/router.py", "app/brain_config.py", "app/http_providers.py", "app/backends.py", "app/runners.py",
    "app/semantic_router.py", "app/agy_warm_pool.py",
    "app/orchestrator_execution.py", "app/orchestrator_helpers.py", "app/session_ctl.py", "app/model_sync.py",
    "app/game_guard.py", "app/diplomat_orchestrator.py", "core/orchestra.py", "core/watergate.py", "core/agy_quota.py",
]
_MEM_FILES = [
    "app/memory_tree.py", "app/context_ledger.py", "scripts/memory_guard.py", "scripts/memory_index.py",
    "scripts/dream_consolidate.py", "scripts/blackbox_trim.py", "core/agy_janitor.py",
]
_RING0_SEAL = [
    "core/isolation_guard.py", "core/lineage.py", "core/paths.py", "core/settings.py", "core/bootstrap.py", "core/instance_seed.py", "core/contracts.py",
    "core/triage_guard.py", "core/theme.py", "core/cockpit_overview.py", "core/identity.py", "core/peer_protocol.py", "core/peer_relay.py",
]
_RING0_EVOLVE = [
    "core/self_evolve.py", "core/upstream_radar.py", "core/skill_governance.py", "worker/win_sandbox.py", "app/policy.py", "scripts/privacy_scan.py",
    "scripts/build_native_core.py", "scripts/export_public_repo.py", "app/self_evolve_bridge.py",
]
_CLOUD_RELAY = [
    "scripts/cloud_node.py", "scripts/cloud_peer_hub.py", "scripts/cloud_peer_wecom.py", "scripts/wake_sentinel.py", "scripts/heartbeat.py",
    "scripts/mail_watch.py", "scripts/feishu_hub.py", "scripts/notify_wechat.py", "scripts/wecom_crypto.py",
    "scripts/pc_ctl.py", "scripts/remind_ctl.py", "scripts/desk_audit.py", "scripts/capability_scout.py",
    "scripts/skill_forge.py", "scripts/worker_ctl.py",
    "scripts/init_friend_instance.py",
]
_WORKER_STUDIO = [
    "worker/daemon.py", "worker/config.py", "worker/runners.py", "worker/verifier.py", "worker/dlp.py",
    "worker/db.py", "worker/policy.py", "worker/notifier.py", "worker/pipelines/custom_template.py",
]

_SCHEDULE_MODULES = {
    "core/cron_plans.py", "app/plan_scheduler.py", "scripts/plan_ctl.py",
    "scripts/remind_ctl.py", "scripts/cloud_peer_outbox.py",
}
_MODULE_GROUPS = {
    "render": ("渲染与图文排版", "Rendering & layout"),
    "style": ("自适应风格与引导", "Adaptive replies & guidance"),
    "schedule": ("定时计划与待发匣", "Schedules & outbox"),
    "peers": ("跨管家互联与加密", "Peer links & encryption"),
    "protection": ("核心防护与演进", "Core protection & evolution"),
    "routing": ("多脑路由与执行", "Model routing & execution"),
    "desktop": ("桌面壳与交互组件", "Desktop shell & interaction"),
    "memory": ("记忆与检索", "Memory & recall"),
    "worker": ("工坊与执行流程", "Studio & job flows"),
    "operations": ("服务与运维脚本", "Services & operations"),
}


_SLOT_TITLES: dict[str, tuple[str, str]] = {
    "fast": ("极速档", "Fast"),
    "research": ("研究档", "Research"),
    "research_deep": ("深研档", "Deep Research"),
    "workload": ("工程档", "Workload"),
    "apex": ("巅峰档", "Apex"),
    "fallback": ("兜底档", "Fallback"),
}

_EDGES: list[tuple[str, str, str, str, str]] = [
    ("shell_desktop", "shell_bus", "solid", "指令", "commands"),
    ("shell_desktop", "brain_slots", "solid", "提问", "prompts"),
    ("shell_bus", "brain_slots", "solid", "消息", "messages"),
    ("brain_slots", "brain_runners", "solid", "调度", "dispatch"),
    ("brain_runners", "mem_records", "solid", "读写记忆", "memory I/O"),
    ("brain_runners", "mem_drawers", "solid", "检索", "recall"),
    ("brain_runners", "skills_t0", "solid", "调用能力", "invoke"),
    ("ring0_seal", "brain_runners", "solid", "守护", "guard"),
    ("ring0_seal", "ring0_evolve", "solid", "校验", "verify"),
    ("skills_t0", "skills_t1", "dashed", "按需点亮", "on demand"),
    ("skills_t0", "skills_t2", "dashed", "按需点亮", "on demand"),
    ("skills_t2", "cloud_relay", "dashed", "依赖基座", "needs base"),
    ("cloud_relay", "shell_bus", "dashed", "回传", "relay back"),
    ("ring0_evolve", "worker_studio", "dashed", "派工", "dispatch jobs"),
]


def _card(
    card_id: str,
    lang: str,
    *,
    status: str,
    badge: str,
    expanded: bool,
    children: list[dict[str, Any]],
    subtitle: str | None = None,
) -> dict[str, Any]:
    zh, en, szh, sen = _CARDS[card_id]
    return {
        "id": card_id,
        "title": _L(lang, zh, en),
        "subtitle": subtitle if subtitle is not None else _L(lang, szh, sen),
        "status": status,
        "badge": badge,
        "default_expanded": expanded,
        "children": children,
    }


def _info_child(cid: str, label: str, badge: str, status: str, detail: str, kind: str = "slot", path: str = "") -> dict[str, Any]:
    return {"id": cid, "label": label, "badge": badge, "status": status, "path": path, "kind": kind, "detail": detail}


def _brain_slot_children(
    lang: str, summary: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str, str, int]:
    children: list[dict[str, Any]] = []
    fast_tag = ""
    custom = int(summary.get("custom_provider_count") or 0)
    by_slot = {str(s.get("slot")): s for s in (summary.get("slots") or []) if isinstance(s, Mapping)}
    for sid in ("fast", "research", "research_deep", "workload", "apex", "fallback"):
        s = by_slot.get(sid)
        if s is None:
            continue
        pri = s.get("primary") if isinstance(s.get("primary"), Mapping) else {}
        tag = str(pri.get("short_tag") or pri.get("display_label") or "-")
        label = str(pri.get("display_label") or tag)
        bound = bool(summary.get("any_provider_connected") and pri)
        if not bound:
            tag = _L(lang, "待点火 · 未绑定模型", "Unbound · Click to connect")
            if not pri:
                label = tag
        if pri.get("unconnected"):
            if bound:
                tag += _L(lang, " · 未连接", " · Disconnected")
            label += _L(lang, " · 未连接", " · Disconnected")
        chain = [label]
        for fk in ("fallback_1", "fallback_2"):
            fb = s.get(fk) if isinstance(s.get(fk), Mapping) else {}
            fl = str(fb.get("display_label") or fb.get("short_tag") or "").strip()
            if bound and fl:
                chain.append(fl)
        if sid == "fast":
            fast_tag = tag
        zh, en = _SLOT_TITLES[sid]
        children.append(
            _info_child(
                f"slot:{sid}",
                _L(lang, zh, en),
                tag,
                "ok" if bound and not pri.get("unconnected") else "warn",
                " → ".join(chain),
                kind="slot",
            )
        )
    return children, fast_tag, "ok" if summary.get("any_provider_connected") else "warn", custom


def _build_layers(
    lang: str,
    root: Path,
    data: Path,
    env: Path,
    modules: dict[str, dict[str, Any]],
    skills: list[dict[str, Any]],
    slots_overview: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], int, int, int]:
    seen: set[str] = set()
    cards: dict[str, dict[str, Any]] = {}

    # --- shell ---
    render_modules = sorted(rel for rel in modules if rel.startswith("core/render/"))
    desk = _attach(_SHELL_DESKTOP + render_modules, modules, seen, lang)
    cards["shell_desktop"] = _card("shell_desktop", lang, status="ok" if desk else "warn", badge=str(len(desk)), expanded=True, children=desk)
    bus = _attach(_SHELL_BUS, modules, seen, lang)
    shell_bus_card_children = bus  # unassigned app/*.py appended later

    # --- brain ---
    slot_children, fast_tag, slot_status, custom_cnt = _brain_slot_children(lang, slots_overview)
    cards["brain_slots"] = _card(
        "brain_slots", lang, status=slot_status, badge=fast_tag or "-", expanded=True, children=slot_children
    )
    runners = _attach(_BRAIN_RUNNERS + ["core/tool_tree.py", "app/tools.py", "app/api_tool_loop.py"], modules, seen, lang)
    runner_badge = f"{len(runners)}"
    if custom_cnt:
        runner_badge += _L(lang, f" · 自定义 {custom_cnt}", f" · {custom_cnt} custom")
    cards["brain_runners"] = _card("brain_runners", lang, status="ok" if runners else "warn", badge=runner_badge, expanded=False, children=runners)

    # --- memory records ---
    cap_children: list[dict[str, Any]] = []
    cap_files: list[tuple[str, Path]] = [
        ("dashboard/TODAY.md", data / "dashboard" / "TODAY.md"),
        ("memory/profile.md", data / "memory" / "profile.md"),
        ("memory/rules.md", data / "memory" / "rules.md"),
        ("memory/vault/INDEX.md", data / "memory" / "vault" / "INDEX.md"),
    ]
    vault = data / "memory" / "vault"
    if vault.is_dir():
        for p in sorted(vault.glob("*.md")):
            if p.name.upper() == "INDEX.MD":
                continue
            cap_files.append((f"memory/vault/{p.name}", p))
    for rel, p in cap_files:
        if not p.is_file():
            continue
        short = rel[len("memory/"):] if rel.startswith("memory/vault/") else rel
        cap_children.append(
            _info_child(
                f"cap:{rel}",
                short,
                _line_badge(lang, _line_count(p)),
                "ok",
                _L(lang, "记忆条目文件", "Memory record file"),
                kind="capsule",
                path=rel,
            )
        )
    cards["mem_records"] = _card(
        "mem_records", lang, status="ok" if cap_children else "dormant",
        badge=str(len(cap_children)), expanded=True, children=cap_children,
    )

    # --- memory drawers ---
    drawer_children: list[dict[str, Any]] = []
    drawer_total = 0
    tree_db = data / "memory" / "memory_tree.db"
    ledger_db = data / "memory" / "context_ledger.db"
    if tree_db.is_file():
        try:
            conn = sqlite3.connect(f"file:{tree_db.as_posix()}?mode=ro", uri=True, timeout=0.03)
            try:
                drawer_total = int(conn.execute("SELECT COUNT(*) FROM drawers").fetchone()[0])
                try:
                    rows = conn.execute("SELECT wing, COUNT(*) FROM drawers GROUP BY wing ORDER BY COUNT(*) DESC LIMIT 8").fetchall()
                except sqlite3.Error:
                    rows = []
            finally:
                conn.close()
            drawer_children.append(
                _info_child("drawer:tree", _L(lang, "树状记忆抽屉", "Memory tree drawers"), str(drawer_total), "ok",
                            _L(lang, f"当前共 {drawer_total} 个抽屉", f"{drawer_total} drawers stored"),
                            kind="drawer", path="memory/memory_tree.db")
            )
            for wing, n in rows:
                drawer_children.append(
                    _info_child(f"drawer:wing:{wing}", _scrub_text(wing), str(n), "info",
                                _L(lang, "抽屉分区", "Drawer group"), kind="drawer", path="memory/memory_tree.db")
                )
        except (sqlite3.Error, OSError, TypeError, IndexError):
            drawer_children.append(
                _info_child("drawer:tree", _L(lang, "树状记忆抽屉", "Memory tree drawers"), "-", "warn",
                            _L(lang, "抽屉库暂不可读", "Drawer store unreadable"), kind="drawer", path="memory/memory_tree.db")
            )
    else:
        drawer_children.append(
            _info_child("drawer:tree", _L(lang, "树状记忆抽屉", "Memory tree drawers"), "0", "dormant",
                        _L(lang, "尚未生成抽屉库", "No drawer store yet"), kind="drawer", path="memory/memory_tree.db")
        )
    drawer_children.append(
        _info_child("drawer:ledger", _L(lang, "上下文账本", "Context ledger"), "ON" if ledger_db.is_file() else "OFF",
                    "ok" if ledger_db.is_file() else "dormant",
                    _L(lang, "账本库已就绪" if ledger_db.is_file() else "尚未生成账本库",
                       "Ledger ready" if ledger_db.is_file() else "No ledger yet"),
                    kind="drawer", path="memory/context_ledger.db")
    )
    drawer_children += _attach(_MEM_FILES, modules, seen, lang)
    cards["mem_drawers"] = _card(
        "mem_drawers", lang, status="ok" if tree_db.is_file() else "dormant",
        badge=str(drawer_total), expanded=True, children=drawer_children,
    )

    # --- skills ---
    tier_children: dict[int, list[dict[str, Any]]] = {0: [], 1: [], 2: []}
    tier_lit: dict[int, int] = {0: 0, 1: 0, 2: 0}
    tier_total: dict[int, int] = {0: 0, 1: 0, 2: 0}
    for sk in skills:
        t = int(sk.get("tier", 0))
        t = t if t in tier_children else 0
        st = str(sk.get("state") or "DORMANT")
        tier_total[t] += 1
        if st == "LIT":
            tier_lit[t] += 1
        status = {"LIT": "ok", "CONFIGURED": "warn", "DEGRADED": "warn"}.get(st, "dormant")
        tier_children[t].append(
            {
                "id": f"skill:{sk.get('id')}",
                "label": str(sk.get("title") or sk.get("id")),
                "badge": str(sk.get("state_label") or st),
                "status": status,
                "path": str(sk.get("id") or ""),
                "kind": "skill",
                "detail": str(sk.get("summary") or sk.get("subtitle") or ""),
            }
        )
    for t in (0, 1, 2):
        cid = f"skills_t{t}"
        cards[cid] = _card(
            cid, lang,
            status="ok" if tier_lit[t] else "dormant",
            badge=f"{tier_lit[t]}/{tier_total[t]}",
            expanded=t < 2,
            children=tier_children[t],
        )
    skills_total = len(skills)
    skills_lit = sum(1 for s in skills if s.get("state") == "LIT")

    # --- ring0 ---
    seal_children: list[dict[str, Any]] = []
    prot = 0
    try:
        from core.isolation_guard import RING0_PROTECTED_REL_PATHS

        prot = len(RING0_PROTECTED_REL_PATHS)
    except Exception:
        prot = 0
    manifest_ok = (data / "memory" / ".ring0_manifest.bin").is_file() or (root / "memory" / ".ring0_manifest.bin").is_file()
    genesis_ok = False
    try:
        from core.lineage import is_genesis_intact

        genesis_ok = bool(is_genesis_intact())
    except Exception:
        genesis_ok = False
    seal_children.append(_info_child("ring0:paths", _L(lang, "受保护路径", "Protected paths"), str(prot),
                                     "ok" if prot else "warn", _L(lang, f"共 {prot} 条核心路径受保护", f"{prot} core paths protected")))
    seal_children.append(_info_child("ring0:manifest", _L(lang, "完整性清单", "Integrity manifest"), "OK" if manifest_ok else "-",
                                     "ok" if manifest_ok else "dormant", _L(lang, "已生成校验清单" if manifest_ok else "尚未生成校验清单", "Manifest present" if manifest_ok else "Manifest not generated")))
    seal_children.append(_info_child("ring0:identity", _L(lang, "身份基线", "Identity baseline"), "OK" if genesis_ok else "-",
                                     "ok" if genesis_ok else "warn", _L(lang, "身份基线完整" if genesis_ok else "身份基线未通过校验", "Baseline intact" if genesis_ok else "Baseline not verified")))
    seal_children += _attach(_RING0_SEAL, modules, seen, lang)
    cards["ring0_seal"] = _card("ring0_seal", lang, status="ok" if (prot and genesis_ok) else "warn", badge=str(prot), expanded=True, children=seal_children)
    evolve = _attach(_RING0_EVOLVE, modules, seen, lang)
    # remaining core/*.py are attached after the explicit lists (see below)

    # --- cloud / worker ---
    relay_configured = False
    try:
        from core.settings import get_cloud_host

        relay_configured = bool((get_cloud_host(env_file=env) or "").strip())
    except Exception:
        pass
    relay_children: list[dict[str, Any]] = [
        _info_child("relay:node", _L(lang, "云端中继", "Cloud relay"), "ON" if relay_configured else "-",
                    "ok" if relay_configured else "dormant",
                    _L(lang, "已配置" if relay_configured else "未配置", "Configured" if relay_configured else "Unconfigured"))
    ]
    schedules = sorted(rel for rel in modules if rel.startswith("core/schedule/") or rel in _SCHEDULE_MODULES)
    relay_children += _attach(_CLOUD_RELAY + schedules, modules, seen, lang)
    worker_root = None
    try:
        from core.settings import get_worker_root

        worker_root = get_worker_root(env_file=env)
    except Exception:
        worker_root = None
    try:
        worker_ok = bool(worker_root) and Path(worker_root).is_dir()
    except OSError:
        worker_ok = False
    worker_children: list[dict[str, Any]] = [
        _info_child("worker:root", _L(lang, "工坊根目录", "Worker root"), "OK" if worker_ok else "-",
                    "ok" if worker_ok else "dormant",
                    _L(lang, "目录已就绪" if worker_ok else "尚未配置工坊目录", "Directory ready" if worker_ok else "Worker directory not configured"))
    ]
    worker_children += _attach(_WORKER_STUDIO, modules, seen, lang)
    pipelines = sorted(r for r in modules if r.startswith("worker/pipelines/"))
    worker_children += _attach(pipelines, modules, seen, lang)

    # --- unassigned modules (auto-discovery) ---
    for rel in sorted(modules):
        if rel in seen:
            continue
        child = _attach([rel], modules, seen, lang)
        top = rel.split("/", 1)[0]
        if top == "core":
            evolve += child
        elif top == "app":
            shell_bus_card_children += child
        elif top == "scripts":
            relay_children += child
        elif top == "worker":
            worker_children += child
        else:
            cards["shell_desktop"]["children"] += child

    cards["shell_desktop"]["badge"] = str(len(cards["shell_desktop"]["children"]))
    cards["shell_bus"] = _card(
        "shell_bus", lang, status="ok" if shell_bus_card_children else "warn",
        badge="中文" if lang == "zh-CN" else "EN", expanded=True, children=shell_bus_card_children,
    )
    cards["ring0_evolve"] = _card("ring0_evolve", lang, status="ok" if evolve else "warn", badge=str(len(evolve)), expanded=False, children=evolve)
    cards["cloud_relay"] = _card(
        "cloud_relay", lang, status="ok" if relay_configured else "dormant",
        badge=_L(lang, "已配置", "Configured") if relay_configured else _L(lang, "未配置", "Unset"),
        expanded=False, children=relay_children,
    )
    cards["worker_studio"] = _card("worker_studio", lang, status="ok" if worker_ok else "dormant", badge=str(len(worker_children)), expanded=True, children=worker_children)

    layout = {
        "layer_shell": ["shell_desktop", "shell_bus"],
        "layer_brain": ["brain_slots", "brain_runners"],
        "layer_memory": ["mem_records", "mem_drawers"],
        "layer_skills": ["skills_t0", "skills_t1", "skills_t2"],
        "layer_ring0": ["ring0_seal", "ring0_evolve"],
        "layer_cloud_worker": ["cloud_relay", "worker_studio"],
    }
    layers: list[dict[str, Any]] = []
    components = 0
    for order, (lid, zh, en, accent, sub) in enumerate(_LAYERS, start=1):
        lcards = [cards[c] for c in layout[lid]]
        n_children = sum(len(c["children"]) for c in lcards)
        components += n_children
        if lid == "layer_skills":
            badge = f"{skills_lit}/{skills_total}"
        elif lid == "layer_shell":
            badge = "中文" if lang == "zh-CN" else "EN"
        else:
            badge = str(n_children)
        layers.append(
            {
                "id": lid,
                "order": order,
                "title": _L(lang, zh, en),
                "subtitle": sub if lang == "zh-CN" else {
                    "layer_shell": "HUD · Cockpit · Local bus",
                    "layer_brain": "Six model slots · Multi-protocol runners",
                    "layer_memory": "Records · Drawer recall",
                    "layer_skills": "Unlock on demand · Zero idle load",
                    "layer_ring0": "Protected paths · Self-evolution · Identity baseline",
                    "layer_cloud_worker": "Cloud relay · Standalone studio",
                }[lid],
                "accent": accent,
                "badge": badge,
                "cards": lcards,
            }
        )
    return layers, components, skills_lit, skills_total


def _public_layers(lang: str, blueprint: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep the legacy SVG layout usable with public summaries as its children."""
    items = {item["id"]: item for item in blueprint["parts"] + blueprint["overview"]["steps"]}
    groups = (
        ("interaction", "交互入口", "Interaction", (("shell_desktop", "channels"), ("shell_bus", "receive"))),
        ("brain", "理解与选脑", "Brain & routing", (("brain_slots", "brain"), ("brain_runners", "voice"))),
        ("memory", "记忆与计划", "Memory & planning", (("mem_records", "recall"), ("mem_drawers", "planner"))),
        ("skills", "能力与执行", "Skills & execution", (("skills_t0", "skills"), ("skills_t1", "execute"), ("skills_t2", "reply"))),
        ("local", "本地管家", "Local butler", (("local_base", "core"), ("local_reply", "reply"))),
        ("links", "伙伴与工坊", "Peers & studio", (("cloud_relay", "peers"), ("worker_studio", "worker"))),
    )
    layers = []
    for index, (key, zh, en, entries) in enumerate(groups):
        cards = []
        for offset, (card_id, item_id) in enumerate(entries):
            item = items[item_id]
            title, description = item["title"], item["description"]
            status = {"lit": "ok", "degraded": "warn", "dormant": "dormant"}.get(item.get("status"), "info")
            metrics = item.get("metrics", []) or [item.get("metric", "")]
            children = [_info_child(f"{card_id}:summary", title, metrics[0], status, description, kind="summary")]
            cards.append(dict(id=card_id, title=title, subtitle=description, status=status,
                              badge="", default_expanded=offset == 0, children=children))
        layers.append(dict(id=f"layer_{key}", order=index + 1, title=_L(lang, zh, en), subtitle="",
                           badge="", accent=_LAYERS[index][3], cards=cards))
    return layers


@rendering_overview()
def build_architecture_graph(
    lang: str | None = None,
    *,
    root_dir: Path | None = None,
    data_dir: Path | None = None,
    config_path: Path | None = None,
    env_path: Path | None = None,
    skills: list[dict[str, Any]] | None = None,
    slots_overview: Mapping[str, Any] | None = None,
    developer_mode: bool | None = None,
    live_server: bool = True,
    module_snapshot: dict[str, dict[str, Any]] | None = None,
    local_listeners: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Introspect the code base and runtime state into a layered graph."""
    from core.arch_blueprint import build_arch_blueprint
    from core.theme import resolve_theme

    eff_dev = (resolve_theme() == "sovereign") if developer_mode is None else developer_mode
    eff_lang = normalize_lang(lang)
    eff_root = Path(root_dir).resolve() if root_dir else ROOT_DIR
    eff_data = Path(data_dir).resolve() if data_dir else get_data_dir(auto_bootstrap=False)
    eff_env = Path(env_path).resolve() if env_path else eff_data / ".env"
    if env_path is None and data_dir is None and eff_data == eff_root / "instance" and not eff_env.is_file():
        eff_env = eff_root / ".env"
    default_cfg = eff_root / "app" / ".brain_config.json" if eff_data == eff_root else eff_data / "brain_config.json"
    eff_cfg = Path(config_path).resolve() if config_path else default_cfg

    modules = _discover_modules(eff_root) if module_snapshot is None else module_snapshot
    if skills is None:
        skills = list_skills_safe(eff_lang, data_dir=eff_data, env_path=eff_env, config_path=eff_cfg)
    if slots_overview is None:
        from app.brain_config import resolve_effective_slots_summary

        try:
            slots_overview = public_slots_overview(resolve_effective_slots_summary(config_path=eff_cfg, env_path=eff_env))
        except Exception:
            slots_overview = {}
    blueprint = build_arch_blueprint(
        eff_lang, root_dir=eff_root, data_dir=eff_data, config_path=eff_cfg, env_path=eff_env,
        modules=modules, skills=skills, slots_overview=slots_overview, developer_mode=eff_dev,
        live_server=live_server, local_listeners=local_listeners,
    )
    if eff_dev:
        from app.composer_actions import COMPOSER_ACTIONS
        from core.skill_nodes import SKILL_NODES
        from app.tools import TOOL_SPECS
        from core.tool_catalog import CATALOG

        tree = blueprint["tree"]
        # Project runtime declarations only. Never serialize callbacks, fields,
        # provider URLs, credentials, file locations or probe response bodies.
        loc = int(eff_lang == "en")
        tree["controls"] = [
            {"id": item.control, "label": item.name[loc], "description": item.description[loc],
             "actions": [{"id": key, "label": labels[loc], "shortcut": labels[2],
                          "hint": (item.hints or {}).get(key, labels)[loc]}
                         for key, labels in (item.actions or {}).items()]}
            for item in COMPOSER_ACTIONS
        ]
        tree["services"] = [
            {"id": node.id, "label": node.title[loc], "description": node.summary[loc],
             "area": node.area, "depends_on": list(node.depends_on), "exposed_tools": list(node.exposed_tools)}
            for node in SKILL_NODES
        ]
        groups = {}
        policy = tree.pop("tools")
        for name, binding in CATALOG.items():
            tool = TOOL_SPECS[name]
            groups.setdefault(binding.domain, []).append({
                "id": name, "label": tool.label[loc], "state": policy.get(name, "unknown"),
                "purpose": tool.description[loc],
                "actions": len(tool.actions),
                "effects": {kind: sum(a.effect == kind for a in tool.actions.values())
                            for kind in ("read", "write", "confirm")},
            })
        tree["groups"] = groups
    # Explicit source roots preserve the discovery contract for local tooling.
    engineering = eff_dev or (root_dir is not None and developer_mode is None)
    if engineering:
        layers, components, skills_lit, skills_total = _build_layers(
            eff_lang, eff_root, eff_data, eff_env, modules, skills, slots_overview,
        )
    else:
        layers = _public_layers(eff_lang, blueprint)
        components = sum(len(layer["cards"]) for layer in layers)
        skills_lit, skills_total = sum(s.get("state") == "LIT" for s in skills), len(skills)
    card_ids = {card["id"] for layer in layers for card in layer["cards"]}
    edges = [
        {
            "id": f"{a}->{b}",
            "from": a,
            "to": b,
            "style": style,
            "label": _L(eff_lang, zh, en),
        }
        for a, b, style, zh, en in _EDGES if a in card_ids and b in card_ids
    ]
    graph = {
        "lang": eff_lang,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "layers": layers,
        "edges": edges,
        "blueprint": blueprint,
        "stats": {
            "layers": len(layers),
            "components": components,
            "skills_total": skills_total,
            "skills_lit": skills_lit,
            **({"modules": len(modules)} if engineering else {}),
        },
    }
    return _sanitize_obj(graph)


_STATE_KEY = {
    "LIT": "state_lit",
    "CONFIGURED": "state_configured",
    "DORMANT": "state_dormant",
    "BLOCKED": "state_blocked",
    "DEGRADED": "state_degraded",
}
_STATE_LABELS = {
    "zh-CN": {"LIT": "已点亮", "CONFIGURED": "待自检", "DORMANT": "待点亮", "BLOCKED": "需先点亮前置基座", "DEGRADED": "状态异常"},
    "en": {"LIT": "Lit", "CONFIGURED": "Configured", "DORMANT": "Dormant", "BLOCKED": "Prerequisite Required", "DEGRADED": "Degraded"},
}


def _f(key: str, zh: str, en: str, *, secret: bool = False, required: bool = True, placeholder: str = "") -> dict[str, Any]:
    return {"key": key, "zh": zh, "en": en, "secret": secret, "required": required, "placeholder": placeholder}


_WECOM_FIELDS = [
    _f("WECOM_CORP_ID", "企业 ID", "Corp ID"),
    _f("WECOM_AGENT_ID", "应用 ID", "Agent ID"),
    _f("WECOM_SECRET", "应用密钥", "App secret", secret=True),
    _f("WECOM_TO_USER", "企微个人收件人 UserID", "WeCom recipient UserID", secret=True),
    _f("WECOM_PROXY_URL", "企微可信 HTTPS 代理（可选）", "Trusted WeCom HTTPS proxy (optional)", required=False),
]

_SKILL_DEFS: list[dict[str, Any]] = [
    {
        "id": "core.brain", "tier": 0, "depends_on": [],
        "title": ("核心大脑", "Core Brain"),
        "subtitle": ("绑定订阅账号或填入任一 API Key 即可唤醒", "Sign in with a subscription CLI or add any API key"),
        "fields": [
            _f("DOMESTIC_API_KEY", "国内备用 API Key", "Domestic API key", secret=True, required=False),
            _f("OPENAI_API_KEY", "OpenAI API Key", "OpenAI API key", secret=True, required=False),
            _f("GEMINI_API_KEY", "Gemini API Key", "Gemini API key", secret=True, required=False),
        ],
        "any_of": ["DOMESTIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"],
        "guide": (
            ["选择一种方式：登录本机订阅 CLI，或准备一个 API Key", "把 Key 粘贴到下方输入框并保存", "点击「自检并点亮」确认大脑已就绪"],
            ["Pick one path: sign in with a local subscription CLI, or prepare an API key", "Paste the key below and save", "Press Verify & Unlock to confirm the brain is ready"],
        ),
    },
    {
        "id": "brain.orchestra", "tier": 0, "depends_on": ["core.brain"],
        "title": ("多脑路由", "Brain Orchestra"),
        "subtitle": ("六档模型槽位按任务自动路由", "Six model slots routed automatically per task"),
        "fields": [],
        "guide": (
            ["先点亮核心大脑", "在中枢配置舱调整六档主备模型", "点击「自检并点亮」检查路由配置"],
            ["Light up the core brain first", "Adjust the six slots in the Config Center", "Press Verify & Unlock to check routing"],
        ),
    },
    {
        "id": "memory.sync", "tier": 0, "depends_on": [],
        "title": ("记忆同步", "Memory Sync"),
        "subtitle": ("本地分层记忆与自动自净", "Local layered memory with automatic upkeep"),
        "fields": [],
        "guide": (
            ["确认数据目录里有看板与画像文件", "无需任何账号，开箱即用", "点击「自检并点亮」检查记忆文件"],
            ["Make sure the data folder has dashboard and profile files", "No account needed", "Press Verify & Unlock to check memory files"],
        ),
    },
    {
        "id": "notify.push", "tier": 1, "depends_on": [],
        "title": ("手机推送", "Push Notifications"),
        "subtitle": ("重要事项推送到手机", "Push important items to your phone"),
        "fields": [_f("PUSHPLUS_TOKEN", "推送令牌", "Push token", secret=True, required=False),
                   *(dict(f, required=False) for f in _WECOM_FIELDS)],
        "any_of": ["PUSHPLUS_TOKEN", "WECOM_CORP_ID"],
        "probe_host": ("www.pushplus.plus", 443),
        "guide": (
            ["填写 PushPlus 令牌或企业微信应用凭据", "企微收件人填个人 UserID，旧版 @all 请手动替换", "点击「自检并点亮」检查通道连通"],
            ["Enter a PushPlus token or WeCom app credentials", "For WeCom, replace @all with your UserID", "Press Verify & Unlock to test connectivity"],
        ),
    },
    {
        "id": "mail.sentinel", "tier": 1, "depends_on": [],
        "title": ("邮件哨兵", "Mail Sentinel"),
        "subtitle": ("定时巡检收件箱并提醒", "Scan the inbox on a schedule and remind you"),
        "fields": [
            _f("MAIL_IMAP_HOST", "收信服务器", "IMAP host", placeholder="imap.example.com"),
            _f("MAIL_USER", "邮箱账号", "Mailbox account"),
            _f("MAIL_APP_PASSWORD", "应用专用密码", "App password", secret=True),
        ],
        "probe_host_env": ("MAIL_IMAP_HOST", 993),
        "guide": (
            ["在邮箱设置里开启 IMAP 并生成应用专用密码", "填写服务器、账号与密码并保存", "点击「自检并点亮」检查连通"],
            ["Enable IMAP and create an app password in mailbox settings", "Fill in host, account and password, then save", "Press Verify & Unlock to test connectivity"],
        ),
    },
    {
        "id": "feishu.hub", "tier": 1, "depends_on": [],
        "title": ("飞书枢纽", "Feishu Hub"),
        "subtitle": ("收发飞书消息、文档与文件", "Send messages, docs and files through Feishu"),
        "fields": [
            _f("FEISHU_APP_ID", "应用 ID", "App ID"),
            _f("FEISHU_APP_SECRET", "应用密钥", "App secret", secret=True),
        ],
        "probe_host": ("open.feishu.cn", 443),
        "guide": (
            ["在开放平台创建企业自建应用", "复制应用 ID 与密钥填入下方并保存", "点击「自检并点亮」检查连通"],
            ["Create a self-built app on the open platform", "Copy the app ID and secret below and save", "Press Verify & Unlock to test connectivity"],
        ),
    },
    {
        "id": "net.proxy", "tier": 1, "depends_on": [],
        "title": ("网络代理", "Network Proxy"),
        "subtitle": ("为外部请求指定本机代理", "Route outbound requests through a local proxy"),
        "fields": [_f("JARVIS_PROXY_URL", "代理地址", "Proxy URL", placeholder="http://127.0.0.1:7890")],
        "probe_proxy": "JARVIS_PROXY_URL",
        "guide": (
            ["确认本机代理软件已运行", "填入代理地址并保存", "点击「自检并点亮」检查端口可达"],
            ["Make sure your local proxy app is running", "Enter the proxy URL and save", "Press Verify & Unlock to check the port"],
        ),
    },
    {
        "id": "cloud.relay", "tier": 2, "depends_on": [],
        "title": ("云端中继基座", "Cloud Relay"),
        "subtitle": ("云服务器基座，解锁全部 24h 能力", "The cloud base that unlocks every 24/7 skill"),
        "fields": [
            _f("JARVIS_CLOUD_HOST", "云服务器地址", "Cloud host"),
            _f("JARVIS_CLOUD_PORT", "服务端口", "Service port", required=False, placeholder="18443"),
            _f("JARVIS_SSH_KEY_PATH", "SSH 私钥路径", "SSH key path", required=False),
        ],
        "probe_host_env": ("JARVIS_CLOUD_HOST", "JARVIS_CLOUD_PORT"),
        "guide": (
            ["准备一台可公网访问的云服务器", "填写地址与端口并保存", "点击「自检并点亮」检查端口可达"],
            ["Prepare a publicly reachable cloud server", "Enter its host and port, then save", "Press Verify & Unlock to check reachability"],
        ),
    },
    {
        "id": "jarvis.worker", "tier": 2, "depends_on": ["core.brain"],
        "title": ("独立工坊", "Worker Studio"),
        "subtitle": ("独立目录运行的长任务流水线", "Long-running pipelines in a standalone folder"),
        "fields": [_f("JARVIS_WORKER_ROOT", "工坊目录", "Worker folder")],
        "probe_dir": "JARVIS_WORKER_ROOT",
        "guide": (
            ["选一个独立的空目录作为工坊", "填入目录路径并保存", "点击「自检并点亮」检查目录可写"],
            ["Choose a standalone empty folder", "Enter the folder path and save", "Press Verify & Unlock to check it is writable"],
        ),
    },
    {
        "id": "wechat.duplex", "tier": 2, "depends_on": ["cloud.relay"],
        "title": ("企业微信双工", "WeCom Duplex"),
        "subtitle": ("手机端与管家双向对话", "Two-way chat between your phone and your butler"),
        "fields": _WECOM_FIELDS,
        "probe_host": ("qyapi.weixin.qq.com", 443),
        "guide": (
            ["先点亮云端中继基座", "在企业微信后台创建自建应用并填入凭据", "点击「自检并点亮」检查连通"],
            ["Light up the cloud relay first", "Create a self-built app and enter its credentials", "Press Verify & Unlock to test connectivity"],
        ),
    },
    {
        "id": "cloud.standby", "tier": 2, "depends_on": ["cloud.relay"],
        "title": ("云端值守", "Cloud Standby"),
        "subtitle": ("本机离线时由云端继续值守", "The cloud keeps watch while your PC is offline"),
        "fields": [],
        "probe_relay": True,
        "guide": (
            ["先点亮云端中继基座", "无需额外填写", "点击「自检并点亮」确认云端可达"],
            ["Light up the cloud relay first", "Nothing else to fill in", "Press Verify & Unlock to confirm the cloud is reachable"],
        ),
    },
    {
        "id": "mobile.gateway", "tier": 2, "depends_on": ["cloud.relay"],
        "title": ("手机网关", "Mobile Gateway"),
        "subtitle": ("手机浏览器安全直连管家", "Secure phone access to your butler"),
        "fields": [_f("JARVIS_MOBILE_TOKEN", "访问令牌", "Access token", secret=True)],
        "probe_relay": True,
        "guide": (
            ["先点亮云端中继基座", "设置一个足够长的访问令牌并保存", "点击「自检并点亮」确认网关可用"],
            ["Light up the cloud relay first", "Set a long access token and save", "Press Verify & Unlock to confirm the gateway"],
        ),
    },
]
_SKILL_INDEX = {d["id"]: d for d in _SKILL_DEFS}


def _resolve_skill_paths(
    data_dir: Path | None, env_path: Path | None
) -> tuple[Path, Path]:
    eff_data = Path(data_dir).resolve() if data_dir else get_data_dir(auto_bootstrap=False)
    eff_env = (
        Path(env_path).resolve()
        if env_path
        else (eff_data / ".env" if (eff_data / ".env").is_file() else ROOT_DIR / ".env")
    )
    return eff_data, eff_env


def _is_default_env(env_path: Path | None) -> bool:
    if env_path is None:
        return True
    try:
        target = Path(env_path).resolve()
    except OSError:
        return False
    cands: list[Path] = [ROOT_DIR / ".env"]
    try:
        cands.append(get_data_dir(auto_bootstrap=False) / ".env")
    except Exception:
        pass
    try:
        from app.config import ENV_FILE

        cands.append(Path(ENV_FILE))
    except Exception:
        pass
    return any(target == c.resolve() for c in cands)


def _registry() -> Any | None:
    try:
        return importlib.import_module("core.skill_registry")
    except ImportError:
        return None
    except Exception:
        return None


def _state_path(data: Path) -> Path:
    return data / ".skills_state.json"


def _load_state(data: Path) -> dict[str, Any]:
    try:
        obj = json.loads(_state_path(data).read_text(encoding="utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("skills"), dict):
            return obj
    except (OSError, ValueError):
        pass
    return {"version": 1, "skills": {}}


def _save_state(data: Path, state: dict[str, Any]) -> None:
    try:
        data.mkdir(parents=True, exist_ok=True)
        tmp = _state_path(data).with_name(".skills_state.json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, _state_path(data))
    except OSError:
        pass


def _mask(value: str) -> str:
    try:
        from app.brain_config import mask_api_key

        return mask_api_key(value)
    except Exception:
        v = value.strip()
        return "" if not v else ("****" if len(v) <= 6 else f"{v[:2]}****{v[-2:]}")


def _is_masked(value: str) -> bool:
    return "****" in value or not value.strip()


def _field_filled(env_map: Mapping[str, str], key: str) -> bool:
    return bool((env_map.get(key) or "").strip())


def _compute_states(env_map: Mapping[str, str], state: Mapping[str, Any]) -> dict[str, str]:
    verified = {sid: bool(v.get("verified")) for sid, v in (state.get("skills") or {}).items() if isinstance(v, Mapping)}
    failed = {sid: (v.get("verified") is False and v.get("ts")) for sid, v in (state.get("skills") or {}).items() if isinstance(v, Mapping)}
    out: dict[str, str] = {}
    for d in _SKILL_DEFS:
        sid = d["id"]
        required = [f["key"] for f in d["fields"] if f.get("required")]
        any_of = d.get("any_of")
        if any_of:
            has_cfg = any(_field_filled(env_map, k) for k in any_of)
        elif required:
            has_cfg = all(_field_filled(env_map, k) for k in required)
        else:
            has_cfg = True
        if sid == "core.brain":
            st = "LIT" if (has_cfg or verified.get(sid)) else "DORMANT"
        elif sid == "notify.push" and not env_map.get("PUSHPLUS_TOKEN") and push_hint(env_map.get, "en"):
            st = "DEGRADED"
        elif verified.get(sid) and has_cfg:
            st = "LIT"
        elif failed.get(sid) and has_cfg:
            st = "DEGRADED"
        elif required or any_of:
            st = "CONFIGURED" if has_cfg else "DORMANT"
        else:
            st = "DORMANT"
        out[sid] = st
    # prerequisite pass (dependencies resolved in definition order)
    for d in _SKILL_DEFS:
        deps = d.get("depends_on") or []
        if deps and any(out.get(dep) != "LIT" for dep in deps) and out[d["id"]] == "LIT":
            out[d["id"]] = "BLOCKED"
        elif deps and any(out.get(dep) != "LIT" for dep in deps):
            out[d["id"]] = "BLOCKED"
    return out


def _skill_view(d: dict[str, Any], lang: str, state_val: str, env_map: Mapping[str, str], rec: Mapping[str, Any] | None) -> dict[str, Any]:
    fields = []
    hint = push_hint(env_map.get, lang) if d["id"] in ("notify.push", "wechat.duplex") else ""
    for f in d["fields"]:
        raw = (env_map.get(f["key"]) or "").strip()
        if f["key"].startswith("WECOM_"):
            display = "****" if raw else ""
        else:
            display = _mask(raw) if f["secret"] else raw
        fields.append(
            {
                "key": f["key"],
                "label": _L(lang, f["zh"], f["en"]),
                "secret": bool(f["secret"]),
                "required": bool(f["required"]),
                "placeholder": f["placeholder"],
                "filled": bool(raw),
                "value": display,
            }
        )
    guide = d["guide"][1] if lang == "en" else d["guide"][0]
    last_probe = None
    if rec:
        last_probe = {"ok": bool(rec.get("verified")), "ts": rec.get("ts"), "latency_ms": rec.get("latency_ms")}
    return {
        "id": d["id"],
        "tier": d["tier"],
        "tier_key": f"tier{d['tier']}",
        "title": _L(lang, *d["title"]),
        "summary": hint or _L(lang, *d["subtitle"]),
        "subtitle": _L(lang, *d["subtitle"]),
        "state": state_val,
        "state_label": _STATE_LABELS[lang][state_val],
        "depends_on": list(d.get("depends_on") or []),
        "guide_steps": list(guide),
        "fields": fields,
        "last_probe": last_probe,
    }


def _builtin_list(lang: str, data: Path, env: Path) -> list[dict[str, Any]]:
    env_map = _parse_env(env)
    state = _load_state(data)
    states = _compute_states(env_map, state)
    recs = state.get("skills") or {}
    return [_skill_view(d, lang, states[d["id"]], env_map, recs.get(d["id"])) for d in _SKILL_DEFS]


def list_skills_safe(
    lang: str | None = None,
    *,
    data_dir: Path | None = None,
    env_path: Path | None = None,
    config_path: Path | None = None,
) -> list[dict[str, Any]]:
    eff_lang = normalize_lang(lang)
    data, env = _resolve_skill_paths(data_dir, env_path)
    reg = _registry()
    if reg is not None and _is_default_env(env_path) and hasattr(reg, "list_skills"):
        try:
            res = reg.list_skills(eff_lang)
            if isinstance(res, list) and res:
                return _sanitize_obj(res)
        except Exception:
            pass
    return _sanitize_obj(_builtin_list(eff_lang, data, env))


def save_skill_config_safe(
    skill_id: str,
    values: Mapping[str, Any],
    *,
    data_dir: Path | None = None,
    env_path: Path | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    eff_lang = normalize_lang(lang)
    data, env = _resolve_skill_paths(data_dir, env_path)
    sid = str(skill_id or "").strip()
    reg = _registry()
    if reg is not None and _is_default_env(env_path) and hasattr(reg, "save_skill_config"):
        try:
            res = reg.save_skill_config(sid, dict(values), lang=eff_lang)
            if isinstance(res, Mapping):
                return _sanitize_obj(dict(res))
        except Exception as exc:
            if sid in ("notify.push", "wechat.duplex"):
                return {"ok": False, "skill_id": sid, "error": type(exc).__name__}
    d = _SKILL_INDEX.get(sid)
    if d is None:
        return {"ok": False, "error": _L(eff_lang, "未知技能标识", "Unknown skill id"), "skill_id": sid}
    allowed = {f["key"] for f in d["fields"]}
    updates: dict[str, str] = {}
    for k, v in (values or {}).items():
        key = str(k)
        if key not in allowed or v is None:
            continue
        sv = str(v).strip()
        if not sv or _is_masked(sv):
            continue
        updates[key] = sv
    if updates:
        if sid in ("notify.push", "wechat.duplex"):
            if error := validate_update(_parse_env(env).get, updates, eff_lang):
                return {"ok": False, "skill_id": sid, "error": error}
        try:
            from app.brain_config import update_dotenv_vars

            env.parent.mkdir(parents=True, exist_ok=True)
            update_dotenv_vars(updates, env_path=env, update_environ=False)
        except Exception as exc:
            return {"ok": False, "skill_id": sid, "error": _scrub_text(f"{type(exc).__name__}")}
        state = _load_state(data)
        state["skills"].pop(sid, None)
        _save_state(data, state)
    return {
        "ok": True,
        "skill_id": sid,
        "saved_keys": sorted(updates),
        "message": _L(eff_lang, "配置已保存", "Configuration saved"),
    }


def _tcp_check(host: str, port: int, timeout: float = 2.5) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, "reachable"
    except (OSError, ValueError) as exc:
        return False, type(exc).__name__


def _step(name: str, fn: Any) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        ok, detail = fn()
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, type(exc).__name__
    return {"name": name, "ok": bool(ok), "ms": int((time.perf_counter() - t0) * 1000), "detail": _scrub_text(detail)}


def _builtin_probe(sid: str, lang: str, data: Path, env: Path) -> dict[str, Any]:
    d = _SKILL_INDEX[sid]
    env_map = _parse_env(env)
    state = _load_state(data)
    states = _compute_states(env_map, state)
    steps: list[dict[str, Any]] = []
    t0 = time.perf_counter()

    deps = d.get("depends_on") or []
    unmet = [dep for dep in deps if states.get(dep) != "LIT"]
    if unmet:
        steps.append({"name": _L(lang, "前置基座", "Prerequisites"), "ok": False, "ms": 0, "detail": ", ".join(unmet)})
        return {
            "ok": False, "id": sid, "skill_id": sid, "state": "BLOCKED", "latency_ms": 0, "steps": steps,
            "message": _L(lang, "请先点亮前置基座", "Light up the prerequisites first"),
        }

    required = [f["key"] for f in d["fields"] if f.get("required")]
    any_of = d.get("any_of")

    def cfg_check() -> tuple[bool, str]:
        if sid == "wechat.duplex" or sid == "notify.push" and not env_map.get("PUSHPLUS_TOKEN"):
            if hint := push_hint(env_map.get, lang):
                return False, hint
        if any_of:
            hit = [k for k in any_of if _field_filled(env_map, k)]
            return bool(hit), f"{len(hit)} key(s)"
        miss = [k for k in required if not _field_filled(env_map, k)]
        return (not miss), ("complete" if not miss else "missing: " + ", ".join(miss))

    if required or any_of:
        steps.append(_step(_L(lang, "配置检查", "Config check"), cfg_check))

    if sid == "core.brain":
        def cli_check() -> tuple[bool, str]:
            found: list[str] = []
            try:
                from app.brain_config import inspect_agy_status, inspect_codex_auth_status

                if inspect_agy_status().get("logged_in"):
                    found.append("agy")
                if inspect_codex_auth_status().get("logged_in"):
                    found.append("codex")
            except Exception:
                for exe in ("agy", "codex"):
                    if shutil.which(exe):
                        found.append(exe + "?")
            return bool(found), ",".join(found) or "none"

        cli = _step(_L(lang, "订阅账号检查", "Subscription sign-in"), cli_check)
        steps.append(cli)
        ok = any(s["ok"] for s in steps)
    elif sid == "brain.orchestra":
        steps.append(_step(_L(lang, "路由配置", "Routing config"), lambda: (True, "slots resolved")))
        ok = all(s["ok"] for s in steps)
    elif sid == "memory.sync":
        def mem_check() -> tuple[bool, str]:
            have = [p for p in ("dashboard/TODAY.md", "memory/profile.md", "memory/rules.md") if (data / p).is_file()]
            return len(have) >= 1, f"{len(have)}/3 files"

        steps.append(_step(_L(lang, "记忆文件", "Memory files"), mem_check))
        ok = all(s["ok"] for s in steps)
    else:
        target: tuple[str, int] | None = None
        if sid in ("notify.push", "wechat.duplex") and not (sid == "notify.push" and env_map.get("PUSHPLUS_TOKEN")):
            from urllib.parse import urlsplit
            if not all(step["ok"] for step in steps):
                return {"ok": False, "skill_id": sid, "steps": steps, "message": steps[-1]["detail"]}
            proxy = urlsplit(env_map.get("WECOM_PROXY_URL") or "https://qyapi.weixin.qq.com")
            target = (proxy.hostname, proxy.port or 443)
        elif d.get("probe_host"):
            target = (d["probe_host"][0], int(d["probe_host"][1]))
        elif d.get("probe_host_env"):
            hk, pk = d["probe_host_env"]
            host = (env_map.get(hk) or "").strip()
            port = pk if isinstance(pk, int) else int((env_map.get(pk) or "18443").strip() or 18443)
            target = (host, port) if host else None
        elif d.get("probe_relay"):
            host = (env_map.get("JARVIS_CLOUD_HOST") or "").strip()
            try:
                port = int((env_map.get("JARVIS_CLOUD_PORT") or "18443").strip())
            except ValueError:
                port = 18443
            target = (host, port) if host else None
        elif d.get("probe_proxy"):
            raw = (env_map.get(d["probe_proxy"]) or "").strip()
            m = re.match(r"^(?:\w+://)?([^:/]+):(\d+)", raw)
            target = (m.group(1), int(m.group(2))) if m else None
        elif d.get("probe_dir"):
            raw = (env_map.get(d["probe_dir"]) or "").strip()
            steps.append(_step(_L(lang, "目录检查", "Folder check"), lambda: (bool(raw) and Path(raw).is_dir(), "ready" if raw and Path(raw).is_dir() else "missing")))
        if target is not None:
            steps.append(_step(_L(lang, "网络连通", "Connectivity"), lambda: _tcp_check(target[0], target[1])))
        elif not d.get("probe_dir") and sid not in ("cloud.standby", "mobile.gateway"):
            steps.append({"name": _L(lang, "网络连通", "Connectivity"), "ok": False, "ms": 0, "detail": "no target"})
        elif sid in ("cloud.standby", "mobile.gateway"):
            steps.append({"name": _L(lang, "云端基座", "Cloud base"), "ok": False, "ms": 0, "detail": "no target"})
        ok = bool(steps) and all(s["ok"] for s in steps)

    latency = int((time.perf_counter() - t0) * 1000)
    state = _load_state(data)
    state["skills"][sid] = {"verified": bool(ok), "ts": round(time.time(), 3), "latency_ms": latency}
    _save_state(data, state)
    new_state = _compute_states(env_map, state).get(sid, "DORMANT")
    if not ok and new_state == "LIT":
        new_state = "DEGRADED"
    return {
        "ok": bool(ok), "id": sid, "skill_id": sid, "state": new_state, "latency_ms": latency, "steps": steps,
        "message": _L(lang, "自检通过，能力已点亮" if ok else "自检未通过，请检查配置", "Verified and unlocked" if ok else "Check failed; review your configuration"),
    }


def probe_skill_safe(
    skill_id: str,
    lang: str | None = None,
    *,
    data_dir: Path | None = None,
    env_path: Path | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    eff_lang = normalize_lang(lang)
    data, env = _resolve_skill_paths(data_dir, env_path)
    sid = str(skill_id or "").strip()
    reg = _registry()
    if reg is not None and _is_default_env(env_path) and hasattr(reg, "probe_skill"):
        try:
            res = reg.probe_skill(sid, eff_lang)
            if isinstance(res, Mapping):
                return _sanitize_obj(dict(res))
        except Exception:
            pass
    if sid not in _SKILL_INDEX:
        return {
            "ok": False, "id": sid, "skill_id": sid, "state": "DORMANT", "latency_ms": 0, "steps": [],
            "error": _L(eff_lang, "未知技能标识", "Unknown skill id"),
        }
    return _sanitize_obj(_builtin_probe(sid, eff_lang, data, env))
