#!/usr/bin/env python3
"""Jarvis OS — 3D 粒子星核与实时架构总览舱生成器（绑定真实生效模型槽位，单文件零外部请求）."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import concurrent.futures
import html
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import traceback
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.brain_config import resolve_effective_slots_summary  # noqa: E402
from app.config import ENV_FILE, load_dotenv  # noqa: E402
from app.hud_orbits import cockpit_orbits  # noqa: E402
from app.tools import ATOMIC_TOOLS  # noqa: E402
from core.agy_quota import build_agy_quota_overview, get_cached_agy_quota  # noqa: E402
from core.arch_graph import (  # noqa: E402
    _discover_modules,
    _sanitize_obj as _strict_scrub,
    build_architecture_graph,
    list_skills_safe,
)
from core.cockpit_overview import cockpit_brand_name, public_slots_overview  # noqa: E402
from core.i18n import LOCALES_DIR, _load as _load_i18n_toml, get_lang, normalize_lang  # noqa: E402
from core.settings import tomllib  # noqa: E402
from core.paths import get_dashboard_dir, get_data_dir, get_vault_dir, installed_state_dir  # noqa: E402
from core.release_integrity import installed_version  # noqa: E402
from core.toolchain import rendering_overview  # noqa: E402
from core.settings import get_cloud_host, get_worker_root  # noqa: E402
from core.skill_guides import get_all_skill_guides  # noqa: E402
from core.theme import resolve_theme  # noqa: E402
from core.user_theme import render_custom_cockpit_css  # noqa: E402
from core.watergate import (  # noqa: E402
    DEFAULT_GEMINI_MONTHLY_CAP_USD,
    DEFAULT_OPENAI_MONTHLY_CAP_USD,
    _month_bounds_in_tz,
    get_pacific_tz,
)
from scripts.cockpit_inbox_api import build_onboarding_overview, next_reminder_time  # noqa: E402

OUT_HTML = installed_state_dir(ROOT_DIR) / "dashboard" / "jarvis_cockpit.html"
BUTLER_LEDGER_DB = installed_state_dir(ROOT_DIR) / "memory" / ".api_ledger.db"
_ASSETS_DIR = Path(__file__).resolve().parent / "cockpit_assets"
_STATIC_BUILD_LOCK = threading.Lock()

# 清洗内部代码文档字符串中的过度包装术语，保持总览舱客观克制的事实陈述风格
_PLAIN_TERM_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("S" "QLite F" "TS5", "本地全文检索"),
    ("F" "TS5", "全文检索"),
    ("S" "QLite WAL", "本地持久化存储"),
    ("W" "AL 无" "锁并发", "并发读写支持"),
    ("无" "锁并发", "并发读写支持"),
    ("WAL", "事务日志"),
    ("S" "QLite", "本地数据表"),
    ("单" "向控制二极管", "单向控制端口"),
    ("A" "ppContainer", "独立受限进程"),
    ("E" "valuator-Optimizer", "双模型交叉校验"),
    ("盲" "审防" "幻觉", "交叉复核"),
    ("盲" "审", "交叉复核"),
    ("防" "幻觉", "结果复核"),
    ("出" "口 DLP", "外发内容检查"),
    ("Outbound DLP (Data Loss Prevention)", "外发内容检查"),
    ("DLP", "外发检查"),
    ("P" "BKDF2-HMAC-SHA256", "单向加盐哈希"),
    ("P" "BKDF2", "单向加盐哈希"),
    ("冷" "启动预算", "读取行数"),
    ("双" "脑交响", "双模型并发推演"),
    ("A" "PI 水" "闸", "按量接口月度限额"),
    ("水" "闸", "月度限额"),
    ("认证熔" "断保护器", "认证状态保护"),
    ("物理熔" "断", "访问阻断"),
    ("软熔" "断", "自动降级"),
    ("熔" "断", "限流保护"),
    ("沙" "箱", "隔离目录"),
    ("N" "EURAL CORE", "CORE MODULES"),
    ("A" "ST 模块", "代码组件"),
    ("m" "time", "文件变更时间戳"),
    ("打" "开全息总览.vbs", "总览桌面窗口"),
    ("已" "全闭环上线", "已启用"),
    ("创" "世血脉", "开发者签名"),
    ("原" "初血脉", "原始签名"),
    ("生" "父", "原作者"),
    ("认" "主", "身份校验"),
)


_PLAIN_TERM_MAP: dict[str, str] = {src.casefold(): dst for src, dst in _PLAIN_TERM_REPLACEMENTS}
_PLAIN_TERM_RE = re.compile(
    "|".join(re.escape(src) for src, _ in sorted(_PLAIN_TERM_REPLACEMENTS, key=lambda kv: len(kv[0]), reverse=True)),
    re.IGNORECASE,
)
_LINES_245_RE = re.compile(r"\b\d+\s*/\s*245\s*行")
_WS_RE = re.compile(r"\s+")


def _plain_desc(raw_text: str) -> str:
    txt = str(_strict_scrub(raw_text or "")).strip()
    if not txt:
        return ""
    txt = _PLAIN_TERM_RE.sub(lambda m: _PLAIN_TERM_MAP[m.group(0).casefold()], txt)
    txt = _LINES_245_RE.sub("读取范围", txt)
    return _WS_RE.sub(" ", txt).strip()


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


_AGENDA_MARKUP = re.compile(
    r"(?<![\\`])(?P<ticks>`+)(?!`)(?P<code>.+?)(?<!`)(?P=ticks)(?!`)"
    r"|(?<![\\*])(?P<stars>\*{1,3})(?![\s*])(?P<emphasis>.+?)(?<![\s\\])(?P=stars)(?!\*)"
    r"|(?<![\w\\])(?P<underscores>_{1,3})(?![\s_])(?P<underline>.+?)(?<![\s\\])(?P=underscores)(?!\w)"
)
_AGENDA_ISO_DATE = re.compile(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b")
_AGENDA_SHORT_DATE = re.compile(r"(?<![\w:-])[0-9]{2}-[0-9]{2}$")


def _strip_agenda_markup(text: str) -> str:
    def unwrap(match: re.Match[str]) -> str:
        if match["code"] is not None:
            return match["code"]
        return _strip_agenda_markup(match["emphasis"] or match["underline"])

    return _AGENDA_MARKUP.sub(unwrap, text)


def _agenda_date_fields(label: str, current_year: int) -> dict[str, str]:
    fields = {"date": _plain_desc(label)}
    if not _AGENDA_ISO_DATE.fullmatch(label):
        return fields
    try:
        day = date.fromisoformat(label)
    except ValueError:
        return fields
    fields["date_iso"] = label
    if day.year == current_year:
        fields["date"] = label[5:]
    return fields


def _match_agenda_task_date(text: str) -> re.Match[str] | None:
    # A leap year accepts any valid yearless date, including February 29.
    for pattern, prefix in ((_AGENDA_ISO_DATE, ""), (_AGENDA_SHORT_DATE, "2000-")):
        for match in pattern.finditer(text):
            try:
                date.fromisoformat(prefix + match[0])
            except ValueError:
                continue
            return match
    return None


def _parse_today_highlights(today_path: Path) -> dict[str, list[dict[str, Any]]]:
    """从 `dashboard/TODAY.md` 提取近期关键节点与待办事项。"""
    deadlines: list[dict[str, Any]] = []
    todos: list[dict[str, Any]] = []
    if not today_path.is_file():
        return {"deadlines": deadlines, "todos": todos}

    current_year = date.today().year
    section = ""
    for raw_ln in today_path.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = raw_ln.strip()
        if ln.startswith("## "):
            section = ln[3:].strip().casefold()
            continue
        if not ln or ln.startswith(">"):
            continue

        if any(word in section for word in ("死线", "重点", "节点", "deadline")):
            m_dl = re.match(r"^[-*]\s*\*\*(.+?)\*\*[：:]\s*(.+)$", ln)
            if m_dl:
                label = _strip_agenda_markup(m_dl.group(1)).strip()
                deadlines.append({
                    **_agenda_date_fields(label, current_year),
                    "text": _plain_desc(_strip_agenda_markup(m_dl.group(2))),
                })
            elif ln.startswith(("- ", "* ")):
                deadlines.append({"date": "近期", "text": _plain_desc(_strip_agenda_markup(ln[2:]))})

        elif "待办" in section or "todo" in section:
            m_td = re.match(r"^(?:\d+\.|[-*])\s*\[([ xX])\]\s*(.+)$", ln)
            if m_td:
                done = m_td.group(1).lower() == "x"
                from core.todo_receipts import visible
                body = _strip_agenda_markup(visible(m_td.group(2)).strip())
                body = re.sub(r"\[tier:[^\]]+\]", "", body).strip()
                date_fields = {"date": ""}
                m_dt = _match_agenda_task_date(body)
                if m_dt:
                    date_fields = _agenda_date_fields(m_dt.group(), current_year)
                    body = (body[: m_dt.start()] + body[m_dt.end() :]).strip(" -·")
                todos.append({**date_fields, "done": done, "text": _plain_desc(body)})

    return {"deadlines": deadlines, "todos": todos}


def _discover_skills() -> list[tuple[str, str]]:
    """扫描 `.agents/skills/*/SKILL.md` 提取技能名称与用途说明。"""
    skills_dir = ROOT_DIR / ".agents" / "skills"
    found: list[tuple[str, str]] = []
    if not skills_dir.exists():
        return found

    for smd in sorted(skills_dir.glob("*/SKILL.md")):
        raw = smd.read_text(encoding="utf-8", errors="replace")
        fm_m = re.match(r"^\s*---\s*\r?\n(.*?)\r?\n---", raw, flags=re.DOTALL)
        block = fm_m.group(1) if fm_m else raw
        lines = block.splitlines()
        desc = ""
        for idx, ln in enumerate(lines):
            m = re.match(r"^description:\s*(.*)$", ln)
            if not m:
                continue
            val = m.group(1).strip()
            if val in (">-", ">", "|-", "|", ">+", "|+", ""):
                parts: list[str] = []
                for nxt in lines[idx + 1 :]:
                    if not nxt.strip():
                        if parts:
                            break
                        continue
                    if re.match(r"^[ \t]+", nxt):
                        parts.append(nxt.strip())
                    else:
                        break
                desc = " ".join(parts)
            else:
                desc = val.strip("\"'")
            break
        clean_desc = _plain_desc(desc) or "专项自动化技能模块"
        found.append((smd.parent.name, clean_desc[:140]))
    return found


def _parse_safe_float(raw: str | None, default: float) -> float:
    txt = (raw or "").strip()
    if not txt:
        return default
    try:
        val = float(txt)
        return val if val > 0.0 else default
    except ValueError:
        return default


def _read_ledger_month_spend_ro(db_path: Path) -> dict[str, float]:
    """只读读取当月按量接口开销汇总；文件或表不存在时返回 0.0。"""
    totals = {"openai": 0.0, "gemini": 0.0, "domestic": 0.0}
    if not _is_file(db_path):
        return totals

    now_utc = datetime.now(timezone.utc)
    utc_start, utc_end = _month_bounds_in_tz(now_utc, timezone.utc)
    pt_start, pt_end = _month_bounds_in_tz(now_utc, get_pacific_tz())

    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=0.03)
        try:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'api_spend' LIMIT 1"
            ).fetchone()
            if not has_tbl:
                return totals
            for prov in ("openai", "gemini", "domestic"):
                r_utc = conn.execute(
                    "SELECT COALESCE(SUM(est_usd), 0.0) FROM api_spend WHERE provider = ? AND ts_utc >= ? AND ts_utc < ?",
                    (prov, utc_start, utc_end),
                ).fetchone()
                r_pt = conn.execute(
                    "SELECT COALESCE(SUM(est_usd), 0.0) FROM api_spend WHERE provider = ? AND ts_utc >= ? AND ts_utc < ?",
                    (prov, pt_start, pt_end),
                ).fetchone()
                u_val = float(r_utc[0] or 0.0) if r_utc else 0.0
                p_val = float(r_pt[0] or 0.0) if r_pt else 0.0
                totals[prov] = round(max(0.0, u_val, p_val), 4)
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return totals


def _read_worker_numeric_stats(env_map: dict[str, str]) -> dict[str, int | float | bool]:
    """仅以只读聚合方式从工作节点数据库提取数值计数（不读取自由文本字段）。"""
    stats: dict[str, int | float | bool] = {
        "online": False,
        "wecom2_live": False,
        "queued": 0,
        "running": 0,
        "awaiting_boss": 0,
        "completed": 0,
        "month_settled_cny": 0.0,
        "month_pending_cny": 0.0,
    }

    stats["wecom2_live"] = bool(
        (env_map.get("WECOM_WORKER_AGENT_ID") and env_map.get("WECOM_WORKER_SECRET"))
        or env_map.get("WECOM_WORKER_LIVE", "").strip() == "1"
    )
    worker_root = _worker_path()
    try:
        worker_available = worker_root.is_dir()
    except OSError:
        worker_available = False
    if not worker_available and not any(
        env_map.get(key)
        for key in ("WECOM_WORKER_AGENT_ID", "WORKER_CONTROL_TOKEN")
    ):
        return stats

    ctl_port = int(env_map.get("WORKER_CTL_PORT", "47293") or "47293")
    stats["online"] = _probe_local_port(ctl_port)
    if not stats["wecom2_live"]:
        env_worker_file = worker_root / "secrets" / ".env.worker"
        cloud_tok = ""
        tunnel_port = 18444
        if _is_file(env_worker_file):
            try:
                present_keys: set[str] = set()
                for raw_ln in env_worker_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    ln = raw_ln.strip()
                    if not ln or ln.startswith("#") or "=" not in ln:
                        continue
                    k, v = ln.split("=", 1)
                    ks = k.strip()
                    vs = v.strip().strip("\"'")
                    if vs:
                        present_keys.add(ks)
                    if ks == "WORKER_CLOUD_TOKEN":
                        cloud_tok = vs
                    elif ks in ("WORKER_CLOUD_TUNNEL_PORT", "WORKER_CLOUD_LOCAL_PORT") and vs.isdigit():
                        tunnel_port = int(vs)
                if ("WECOM_WORKER_AGENT_ID" in present_keys and "WECOM_WORKER_SECRET" in present_keys) or (
                    "WECOM_WORKER_LIVE" in present_keys
                ):
                    stats["wecom2_live"] = True
            except OSError:
                pass
        if not stats["wecom2_live"] and cloud_tok and _probe_local_port(tunnel_port):
            try:
                h_req = urllib.request.Request(
                    f"http://127.0.0.1:{tunnel_port}/health",
                    headers={"Authorization": f"Bearer {cloud_tok}"},
                )
                with urllib.request.urlopen(h_req, timeout=0.05) as h_resp:
                    h_obj = json.loads(h_resp.read(4096).decode("utf-8", errors="replace"))
                if isinstance(h_obj, dict) and h_obj.get("wecom_configured") is True:
                    stats["wecom2_live"] = True
            except Exception:
                pass

    db_path = worker_root / "state" / "worker.db"
    if not _is_file(db_path):
        return stats

    month_prefix = f"{datetime.now().strftime('%Y-%m')}%"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=0.03)
        try:
            q_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status = 'awaiting_boss' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status IN ('done', 'approved') THEN 1 ELSE 0 END), 0)
                FROM jobs
                """
            ).fetchone()
            if q_row:
                stats["queued"] = int(q_row[0] or 0)
                stats["running"] = int(q_row[1] or 0)
                stats["awaiting_boss"] = int(q_row[2] or 0)
                stats["completed"] = int(q_row[3] or 0)

            l_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN settle_state = 'settled'
                        THEN (CASE WHEN UPPER(currency) = 'USD' THEN amount * 7.2 ELSE amount END) ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN settle_state IN ('quoted', 'submitted')
                        THEN (CASE WHEN UPPER(currency) = 'USD' THEN amount * 7.2 ELSE amount END) ELSE 0.0 END), 0.0)
                FROM ledger
                WHERE created_at LIKE ?
                """,
                (month_prefix,),
            ).fetchone()
            if l_row:
                stats["month_settled_cny"] = round(float(l_row[0] or 0.0), 2)
                stats["month_pending_cny"] = round(float(l_row[1] or 0.0), 2)
        finally:
            conn.close()
    except sqlite3.Error:
        pass

    return stats


def _private_names_pattern():
    # Static snapshots can be rebuilt after the owner has changed the privacy rules.
    from scripts.privacy_scan import _compile_rule_pack

    return _compile_rule_pack(None)[2]


def _probe_local_port(port: int, *, timeout: float = 0.015) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_safe_memory_tree_snapshot() -> dict[str, Any] | None:
    """读取记忆抽屉计数概览（零敏感内容）。"""
    try:
        from scripts.cockpit_server import read_memory_tree_overview

        ov = read_memory_tree_overview()
        if isinstance(ov, Mapping):
            return dict(ov)
    except Exception:
        pass
    return None


_UI_LANGS: tuple[str, ...] = ("zh-CN", "en")
_PREPARED_BUNDLES = frozenset({"archGraph", "skillMatrix", "skillGuides", "altBundle"})
_STRICT_PAYLOAD_KEYS = frozenset({"overview", "uiStrings"})


def _load_ui_strings() -> dict[str, dict[str, Any]]:
    """读取总览舱翻译，复用 i18n 按文件更新时间维护的缓存。"""
    out: dict[str, dict[str, Any]] = {}
    for lg in _UI_LANGS:
        data = _load_i18n_toml(lg, "ui.toml")
        ck = data.get("cockpit") if isinstance(data, Mapping) else None
        entry = dict(ck) if isinstance(ck, Mapping) else {}
        skills_tbl = data.get("skills") if isinstance(data, Mapping) else None
        if isinstance(skills_tbl, Mapping):
            guides = {key: value for key, value in skills_tbl.items() if key.startswith("guide_")}
            entry["skills"] = {**dict(entry.get("skills") or {}), **guides}
        out[lg] = entry
    return out


def _ui_text(ui: Mapping[str, Any], path: str, default: str = "") -> str:
    cur: Any = ui
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return default
        cur = cur[part]
    return str(cur) if isinstance(cur, str) else default


def _sanitize_plain_obj(obj: Any) -> Any:
    """递归清洗任意 JSON 结构中的全部字符串，确保夸饰术语与内部实现细节不进入页面。"""
    if isinstance(obj, str):
        return _plain_desc(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_plain_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_plain_obj(v) for v in obj]
    return obj


def _sanitize_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """整包清洗：结构化数据走严格词表（保留真实路径与模型名），其余文本走通俗化替换。"""
    out: dict[str, Any] = {}
    for key, val in payload.items():
        if key in _PREPARED_BUNDLES:
            out[key] = val
        else:
            out[key] = _strict_scrub(val) if key in _STRICT_PAYLOAD_KEYS else _sanitize_plain_obj(val)
    return out


def _lang_bundle(
    lg: str, data_dir: Path | None, config_path: Path | None, env_path: Path, slots_overview: Mapping[str, Any],
    *, developer_mode: bool, live_server: bool, module_snapshot: dict[str, dict[str, Any]],
    local_listeners: Mapping[str, bool] | None,
) -> dict[str, Any]:
    options = dict(data_dir=data_dir, config_path=config_path, env_path=env_path)
    try:
        skills = list_skills_safe(lg, **options)
    except Exception:
        skills = None
    try:
        graph = build_architecture_graph(
            lg, skills=skills, slots_overview=slots_overview, developer_mode=developer_mode, live_server=live_server,
            module_snapshot=module_snapshot, local_listeners=local_listeners, **options,
        )
    except Exception:
        traceback.print_exc()
        graph = {"lang": lg, "layers": [], "edges": [], "stats": {}, "error": "unavailable"}
    return {
        "lang": lg, "skillMatrix": skills or [], "archGraph": graph,
        "skillGuides": get_all_skill_guides(lg, live_server=live_server),
    }


def _worker_path(*parts: str) -> Path:
    """工坊目录由 `core.settings.get_worker_root` 解析；未配置时返回一个必不存在的占位路径。"""
    root = get_worker_root(env_file=ENV_FILE)
    base = Path(root) if root else ROOT_DIR / ".worker_root_unset"
    return base.joinpath(*parts)


def _read_asset(name: str) -> str:
    return (_ASSETS_DIR / name).read_text(encoding="utf-8")


@rendering_overview()
def build_cockpit_html(
    *, live_server: bool = False, lang: str | None = None, data_dir: Path | None = None,
    config_path: Path | None = None, env_path: Path | None = None, theme: str | None = None,
) -> str:
    """扫描当前仓库真实生效配置、通道状态、记忆文件与工坊数值统计，生成 3D 星核架构总览 HTML。"""
    eff_lang = normalize_lang(lang) if lang else get_lang(data_dir)
    agent_name = cockpit_brand_name(live_server=live_server, data_dir=data_dir)
    brand_name = html.escape(agent_name)
    theme = (theme or resolve_theme()) if live_server else "standard"
    ui_strings = _load_ui_strings()
    ui_cur = ui_strings.get(eff_lang, {})

    def U(path: str, **values: Any) -> str:
        label = _ui_text(ui_cur, path) or _ui_text(ui_strings.get("zh-CN", {}), path)
        return html.escape(label.format(agent_name=agent_name, **values))

    is_en = eff_lang == "en"
    local_version = installed_version(ROOT_DIR)
    version_label = "v" + html.escape(local_version) if local_version else U("topbar.version_unknown")
    env_map = load_dotenv() if env_path is None else load_dotenv(env_path)
    env = env_path or ENV_FILE
    slots_overview = public_slots_overview(resolve_effective_slots_summary(config_path=config_path, env_path=env))
    onboarding = build_onboarding_overview(data_dir, brain_lit=bool(slots_overview["any_provider_connected"]), theme=theme)
    mem_tree_snapshot = _read_safe_memory_tree_snapshot()
    dashboard_dir = get_dashboard_dir(data_dir)
    today_highlights = _parse_today_highlights(dashboard_dir / "TODAY.md")
    today_highlights["todos"].extend(_parse_today_highlights(dashboard_dir / "todos.md")["todos"])
    if not live_server:
        private_names = _private_names_pattern()
        if private_names:
            for item in today_highlights["todos"] + today_highlights["deadlines"]:
                item["text"] = private_names.sub("…", item["text"])
    next_reminder = next_reminder_time(data_dir)
    reminder_label = (U('overview.reminder_unavailable') if next_reminder is None else
                      U('overview.next_reminder', time=next_reminder) if next_reminder else U('overview.no_reminder'))

    w_stats = _read_worker_numeric_stats(env_map)
    butler_spend = _read_ledger_month_spend_ro(BUTLER_LEDGER_DB)
    worker_spend = _read_ledger_month_spend_ro(_worker_path("state", "worker.db"))

    butler_oai_cap = _parse_safe_float(env_map.get("OPENAI_MONTHLY_BUDGET_USD"), 12.0)
    butler_gem_cap = _parse_safe_float(env_map.get("GEMINI_MONTHLY_BUDGET_USD"), 28.0)
    worker_oai_cap = 28.0
    worker_gem_cap = 10.0
    env_worker_path = _worker_path("secrets", ".env.worker")
    if _is_file(env_worker_path):
        try:
            for raw_ln in env_worker_path.read_text(encoding="utf-8", errors="replace").splitlines():
                ln = raw_ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                ks = k.strip()
                vs = v.strip().strip("\"'")
                if ks == "OPENAI_MONTHLY_BUDGET_USD":
                    worker_oai_cap = _parse_safe_float(vs, 28.0)
                elif ks == "GEMINI_MONTHLY_BUDGET_USD":
                    worker_gem_cap = _parse_safe_float(vs, 10.0)
        except OSError:
            pass
    global_oai_cap = round(butler_oai_cap + worker_oai_cap, 2) or float(DEFAULT_OPENAI_MONTHLY_CAP_USD)
    global_gem_cap = round(butler_gem_cap + worker_gem_cap, 2) or float(DEFAULT_GEMINI_MONTHLY_CAP_USD)

    b_oai, w_oai = butler_spend["openai"], worker_spend["openai"]
    b_gem, w_gem = butler_spend["gemini"], worker_spend["gemini"]
    tot_oai = round(b_oai + w_oai, 4)
    tot_gem = round(b_gem + w_gem, 4)

    has_oai_key = bool(env_map.get("OPENAI_API_KEY", "").strip() or env_map.get("OPENAI_BOUNTY_API_KEY", "").strip())
    has_gem_key = bool(env_map.get("GEMINI_API_KEY", "").strip())
    oai_tripped = (b_oai >= butler_oai_cap) or (w_oai >= worker_oai_cap) or (tot_oai >= global_oai_cap)
    gem_tripped = (b_gem >= butler_gem_cap) or (w_gem >= worker_gem_cap) or (tot_gem >= global_gem_cap)
    budget_ok = not (oai_tripped or gem_tripped)

    oai_pct = min(100, int(round((tot_oai / global_oai_cap) * 100))) if global_oai_cap > 0 else 100
    gem_pct = min(100, int(round((tot_gem / global_gem_cap) * 100))) if global_gem_cap > 0 else 100

    has_cloud = bool((get_cloud_host(env_file=env) or "").strip())
    p_ipc = int(env_map.get("JARVIS_IPC_PORT", "47291") or "47291")
    p_mob = int(env_map.get("JARVIS_MOBILE_PORT", "47292") or "47292")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_probe_local_port, p_ipc)
        f2 = pool.submit(_probe_local_port, p_mob)
        hud_alive, mobile_gw_alive = f1.result(), f2.result()

    has_wecom = bool(env_map.get("WECOM_CORP_ID") and env_map.get("WECOM_SECRET"))
    has_wecom2 = bool(w_stats["wecom2_live"])
    worker_online = bool(w_stats["online"])
    w_queued = int(w_stats["queued"])
    w_running = int(w_stats["running"])
    w_await = int(w_stats["awaiting_boss"])
    w_done = int(w_stats["completed"])
    w_settled = float(w_stats["month_settled_cny"])
    w_pending = float(w_stats["month_pending_cny"])

    has_feishu = bool(env_map.get("FEISHU_APP_ID") and env_map.get("FEISHU_USER_OPEN_ID"))
    has_mail = bool(env_map.get("MAIL_USER") and env_map.get("MAIL_AUTH_CODE"))
    has_gmail = bool(env_map.get("GMAIL_USER") and env_map.get("GMAIL_APP_PASSWORD"))
    has_ds = bool(env_map.get("DOMESTIC_API_KEY"))

    vault_dir = get_vault_dir(data_dir)
    vault_count = sum(p.name.upper() != "INDEX.MD" for p in vault_dir.glob("*.md"))
    skills = _discover_skills()

    channel_states = [
        ("desktop", hud_alive), ("wecom", has_wecom), ("worker", has_wecom2),
        ("mobile", mobile_gw_alive or has_cloud), ("feishu", has_feishu), ("mail", has_mail or has_gmail),
    ]
    online_channels = sum(1 for _, on in channel_states if on)
    total_channels = len(channel_states)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    model_short = slots_overview["model_short"]
    model_display = html.escape(model_short) if model_short else U("overview.no_model")
    show_oai_budget = has_oai_key or tot_oai > 0
    brain_detail = U("overview.provider_settings" if model_short else "overview.choose_provider")
    if show_oai_budget:
        brain_detail = U("overview.remaining_quota", amount=f"${max(0, global_oai_cap - tot_oai):.2f}")
    cloud_status = U("overview.cloud_on" if has_cloud else "overview.cloud_off")
    worker_key = "worker_queue" if w_queued else "worker_idle" if worker_online else "worker_offline"
    worker_status = U(f"overview.{worker_key}", count=w_queued)
    open_todos_count = sum(1 for td in today_highlights["todos"] if not td.get("done"))

    alt_lang = "en" if eff_lang == "zh-CN" else "zh-CN"
    local_listeners = dict(desktop=hud_alive, mobile=mobile_gw_alive, worker=worker_online) if live_server else None
    bundle_options = dict(developer_mode=(theme == "sovereign"), live_server=live_server,
                          module_snapshot=_discover_modules(), local_listeners=local_listeners)
    cur_bundle = _lang_bundle(eff_lang, data_dir, config_path, env, slots_overview, **bundle_options)
    skills_lit = sum(1 for skill in cur_bundle["skillMatrix"] if skill.get("state") == "LIT")
    cockpit_payload = {
        "liveServer": bool(live_server),
        "lang": eff_lang,
        "uiStrings": ui_strings,
        "skillMatrix": cur_bundle["skillMatrix"],
        "skillGuides": cur_bundle["skillGuides"],
        "archGraph": cur_bundle["archGraph"],
        "altBundle": _lang_bundle(alt_lang, data_dir, config_path, env, slots_overview, **bundle_options),
        "scannedAt": now_str,
        "overview": slots_overview,
        "onboarding": onboarding,
        "agy_quota": build_agy_quota_overview(get_cached_agy_quota(allow_background_refresh=live_server)),
        "today": today_highlights,
        "nextReminder": next_reminder,
        "memoryTree": mem_tree_snapshot,
        "vaultCount": vault_count,
        "channels": [{"key": key, "on": on} for key, on in channel_states],
        "onlineChannels": online_channels,
        "totalChannels": total_channels,
        "apiBudget": {
            "ok": budget_ok,
            "oaiUsed": tot_oai,
            "oaiCap": global_oai_cap,
            "oaiPct": oai_pct,
            "oaiButler": b_oai,
            "oaiButlerCap": butler_oai_cap,
            "oaiWorker": w_oai,
            "oaiWorkerCap": worker_oai_cap,
            "oaiTripped": oai_tripped,
            "hasOaiKey": has_oai_key,
            "gemUsed": tot_gem,
            "gemCap": global_gem_cap,
            "gemPct": gem_pct,
            "gemButler": b_gem,
            "gemButlerCap": butler_gem_cap,
            "gemWorker": w_gem,
            "gemWorkerCap": worker_gem_cap,
            "gemTripped": gem_tripped,
            "hasGemKey": has_gem_key,
        },
        "cloud": {
            "online": has_cloud,
            "mobileAlive": mobile_gw_alive,
            "hasDeepSeek": has_ds,
            "hasMail": has_mail,
            "hasGmail": has_gmail,
        },
        "worker": {
            "online": worker_online,
            "wecom2": has_wecom2,
            "queued": w_queued,
            "running": w_running,
            "awaitingBoss": w_await,
            "completed": w_done,
            "settledCny": w_settled,
            "pendingCny": w_pending,
        },
        "tools": [{"name": t.name, "desc": _plain_desc(t.purpose)} for t in ATOMIC_TOOLS],
        "skills": [{"name": k, "desc": d} for k, d in skills],
    }
    payload_json = json.dumps(_sanitize_payload(cockpit_payload), ensure_ascii=False).replace("<", "\\u003c")

    stage_js = _read_asset("cockpit_stage.js").replace("/*__COCKPIT_PAYLOAD__*/{}", payload_json, 1)
    orbit_js = _read_asset("cockpit_orbits.js").replace(
        "/*__ORB_DESIGN__*/null", json.dumps(cockpit_orbits(), separators=(",", ":")), 1,
    )

    page = f"""<!DOCTYPE html>
<html lang="{eff_lang}" data-theme="{theme}">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{U('topbar.title')}</title>
<style>
{_read_asset('cockpit_base.css')}{_read_asset('cockpit_config.css')}{_read_asset('cockpit_ledger.css')}
{_read_asset('cockpit_architecture.css')}{_read_asset('cockpit_blueprint.css')}{_read_asset('cockpit_deployment.css')}{_read_asset('cockpit_paths.css')}{_read_asset('cockpit_radar.css')}
{(ROOT_DIR / 'scripts/cockpit_tour.css').read_text(encoding='utf-8')}
</style>
<style id="user-theme">{render_custom_cockpit_css(data_dir)}</style>
</head>
<body>
  <dialog id="releaseDialog"></dialog>
  <header class="topbar">
    <div class="brand">
      <span class="pulse-dot"></span>
      <span class="brand-title" id="brandTitle">{brand_name}</span>
      <span class="brand-console-tag" data-ui="topbar.console_tag">{U('topbar.console_tag')}</span>
      <button type="button" id="installedVersion" class="brand-version mono" data-version="{html.escape(local_version)}" onclick="showUpdate()">{version_label}</button>
    </div>
    <div class="kpi-strip">
      <button type="button" class="kpi-pill" id="brainPill" onclick="openDrawer('brain')">
        <span class="kpi-val mono{' warn' if show_oai_budget and oai_tripped else ''}" id="brainPillVal">{model_display}</span>
      </button>
      <button type="button" class="kpi-pill" id="todoPill" onclick="openDrawer('agenda')">
        <span class="kpi-label" data-ui="overview.agenda">{U('overview.agenda')}</span>
        <span class="kpi-val mono{' ok' if not open_todos_count else ''}" id="kpiTodosVal">{open_todos_count}</span>
      </button>
      <button type="button" class="arch-launch-btn" id="methodBookBtn" aria-controls="radarModal" aria-haspopup="dialog"{' hidden' if theme == 'sovereign' else ''}>
        <span data-ui="radar.methods">{U('radar.methods')}</span>
      </button>
      <button type="button" class="arch-launch-btn" id="radarBellBtn" aria-controls="radarModal" aria-haspopup="dialog"{' hidden' if theme != 'sovereign' else ''}>
        <svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 12l7-7M16.9 11A5 5 0 1 1 13 7.1"/><circle cx="12" cy="12" r="1"/></svg>
        <span data-ui="radar.bell">{U('radar.bell')}</span>
        <span id="radarUnreadBadge" class="radar-unread mono" hidden></span>
      </button>
      <button type="button" class="lang-toggle" id="langToggleBtn" onclick="toggleCockpitLang()" title="中文 / English"><span class="lt {'' if is_en else 'on'}" data-lang="zh-CN">中</span><span class="lt-sep">|</span><span class="lt {'on' if is_en else ''}" data-lang="en">EN</span></button>
      <button type="button" class="cfg-launch-btn" id="cfgLaunchBtn" onclick="openConfigCenter()" aria-label="{U('overview.settings')}" data-ui-label="overview.settings">
        <svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M4 7h3m6 0h7M4 17h7m6 0h3"/><circle cx="10" cy="7" r="3"/><circle cx="14" cy="17" r="3"/>
        </svg>
      </button>
      <button type="button" class="guide-pill" id="tour-guide" onclick="startTour()"{' hidden' if onboarding['veteran'] else ''}>{U('overview.guide')}</button>
    </div>
  </header>

  <main class="stage" id="stage">
    <canvas id="coreCanvas"></canvas>
    <canvas id="linkCanvas"></canvas>

    <button type="button" class="ignition-banner" id="ignitionBanner" data-ui="overview.no_model" onclick="ignitionOpen()"{' hidden' if onboarding['brain_lit'] else ''}>{U('overview.no_model')}</button>

    <button type="button" class="core-hotspot" onclick="openDrawer('brain')">
      <span class="core-caption mono" id="coreCaption">{U('overview.model_online', model=model_short) if model_short else model_display}</span>
    </button>

    <button type="button" class="node-card pos-brain" data-node="brain" onclick="openDrawer('brain', this)">
      <svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h1m3-4v8m5-13v18m5-15v12m4-8v4"/></svg>
      <span class="node-title" data-ui="overview.brain">{U('overview.brain')}</span>
      <span class="node-metric" id="nodeBrainMetric">{model_display}</span>
      <span class="node-sub" id="nodeBrainSub">{brain_detail}</span>
    </button>
    <button type="button" class="node-card pos-agenda" data-node="agenda" onclick="openDrawer('agenda', this)">
      <svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M8 3v4m8-4v4M3 10h18M8 15l2.5 2.5L16 13"/></svg>
      <span class="node-title" data-ui="overview.agenda">{U('overview.agenda')}</span>
      <span class="node-metric" id="nodeAgendaMetric">{U('overview.pending', count=open_todos_count)}</span>
      <span class="node-sub" id="nodeAgendaSub">{reminder_label}</span>
    </button>
    <button type="button" class="node-card pos-links" data-node="links" onclick="openDrawer('links', this)">
      <svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M10 7l2-2a5 5 0 0 1 7 7l-2 2M7 10l-2 2a5 5 0 0 0 7 7l2-2M9 15l6-6"/></svg>
      <span class="node-title" data-ui="overview.links">{U('overview.links')}</span>
      <span class="node-metric" id="nodeLinksMetric">{U('overview.online', on=online_channels, total=total_channels)}</span>
      <span class="node-sub" id="nodeLinksSub">{cloud_status} · {worker_status}</span>
    </button>
    <button type="button" class="node-card pos-kit" data-node="kit" onclick="openDrawer('kit', this)">
      <svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><path d="M14 17.5h7m-3.5-3.5v7"/></svg>
      <span class="node-title" data-ui="overview.toolkit">{U('overview.toolkit')}</span>
      <span class="node-metric" id="nodeKitMetric">{U('overview.enabled', count=skills_lit)}</span>
      <span class="node-sub" id="nodeKitSub">{U('overview.tool_count', count=len(ATOMIC_TOOLS))}</span>
    </button>

    <footer class="stage-foot mono">
      <button type="button" id="archLaunchBtn" onclick="openArchModal()" data-ui="topbar.arch_btn">{U('topbar.arch_btn')}</button>
      <button type="button" id="wakeHudBtn" onclick="wakeDesktopHud()" data-ui="overview.open_hud"{'' if live_server else ' hidden'}>{U('overview.open_hud')}</button>
      <button type="button" id="blackboxBtn" onclick="openBlackbox()" data-ui="overview.blackbox"{'' if live_server else ' hidden'}>{U('overview.blackbox')}</button>
      <span><span data-ui="topbar.updated_at">{U('topbar.updated_at')}</span> <time id="brandTimeVal">{now_str[11:16]}</time></span>
      <button type="button" id="toolActivitySummary" onclick="openDrawer('kit')" hidden></button>
    </footer>
  </main>

  <div class="drawer-mask" id="drawerMask" onclick="closeDrawer()"></div>
  <aside class="drawer" id="drawer" aria-hidden="true" inert>
    <div class="drawer-hd">
      <div>
        <div class="drawer-title" id="drawerTitle">详情</div>
        <div class="drawer-sub" id="drawerSub"></div>
      </div>
      <button class="drawer-close" onclick="closeDrawer()" title="关闭 (Esc)">×</button>
    </div>
    <div class="drawer-bd" id="drawerBody"></div>
  </aside>
{_read_asset('cockpit_config.html')}
{_read_asset('cockpit_architecture.html')}
  <dialog class="radar-modal" id="radarModal" aria-labelledby="radarTitle">
    <header class="radar-header">
      <h2 id="radarTitle" data-ui="radar.title">{U('radar.title')}</h2>
      <form method="dialog">
        <button class="cbtn" type="submit" data-ui="radar.close" autofocus>{U('radar.close')}</button>
      </form>
    </header>
    <div class="radar-toolbar">
      <div class="radar-filters">
        <button type="button" class="sub-tab on" data-radar-filter="unread" aria-pressed="true" data-ui="radar.pending">{U('radar.pending')}</button>
        <button type="button" class="sub-tab" data-radar-filter="accepted" aria-pressed="false" data-ui="radar.scheduled">{U('radar.scheduled')}</button>
        <button type="button" class="sub-tab" data-radar-filter="all" aria-pressed="false" data-ui="radar.all">{U('radar.all')}</button>
        <button type="button" class="sub-tab" data-radar-filter="proposals" aria-pressed="false" data-ui="radar.proposals">{U('radar.proposals')}</button>
      </div>
      <button type="button" class="cbtn pri" id="radarScanBtn" data-ui="radar.scan" disabled>{U('radar.scan')}</button>
    </div>
    <div class="radar-feedback" id="radarFeedback" hidden>
      <p id="radarStatus" role="status"></p>
      <button type="button" class="cbtn" id="radarUnlockBtn" data-ui="radar.unlock" hidden>{U('radar.unlock')}</button>
      <button type="button" class="cbtn" id="radarRetryBtn" data-ui="radar.retry" hidden>{U('radar.retry')}</button>
    </div>
    <div class="radar-list" id="radarList"></div>
  </dialog>

<script>
{orbit_js}{stage_js}{_read_asset('cockpit_config.js')}{_read_asset('cockpit_ledger.js')}{_read_asset('cockpit_identity.js')}
{_read_asset('cockpit_architecture.js')}{_read_asset('cockpit_blueprint.js')}{_read_asset('cockpit_neural.js')}{_read_asset('cockpit_deployment.js')}{_read_asset('cockpit_paths.js')}
{(ROOT_DIR / 'scripts/cockpit_tour.js').read_text(encoding='utf-8')}
{_read_asset('cockpit_radar.js')}
</script>
</body>
</html>
"""
    return page


def build_cockpit(*, data_dir: Path | None = None) -> Path:
    """原子写入离线静态总览快照 HTML（零敏感密钥，并与 `app/.brain_config.json` 实时对齐）。"""
    with _STATIC_BUILD_LOCK:
        extra = {"data_dir": data_dir} if data_dir is not None else {}
        page = build_cockpit_html(live_server=False, **extra)
        out = get_dashboard_dir(data_dir) / OUT_HTML.name if data_dir is not None else OUT_HTML
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp_html = out.with_name(f".{out.name}.{os.getpid()}.tmp")
        tmp_html.write_text(page, encoding="utf-8")
        os.replace(tmp_html, out)
    return out


def launch_cockpit_window() -> Path:
    """刷新静态总览快照并通过统一窗口壳 `app.cockpit_window.open_cockpit` 拉起桌面窗口。"""
    html_path = build_cockpit()
    try:
        from app.cockpit_window import open_cockpit

        open_cockpit()
        return html_path
    except Exception:
        pass

    if sys.platform == "win32":
        os.startfile(str(html_path))  # type: ignore[attr-defined]
    return html_path


def main() -> int:
    parser = argparse.ArgumentParser(description="生成并可选打开 Jarvis 桌面总览舱")
    parser.add_argument("--open", action="store_true", help="生成后立即以独立桌面窗口打开")
    parser.add_argument("--no-open", action="store_true", help="仅重新生成静态 HTML，不弹出窗口")
    args = parser.parse_args()
    if args.open and not args.no_open:
        out = launch_cockpit_window()
        print(f"COCKPIT_OPENED: {out}")
    else:
        out = build_cockpit()
        print(f"COCKPIT_GENERATED: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
