#!/usr/bin/env python3
"""Jarvis OS — 3D 粒子星核与实时架构总览舱生成器（绑定真实生效模型槽位，单文件零外部请求）."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping
import html
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.brain_config import resolve_effective_slots_summary  # noqa: E402
from app.config import ENV_FILE, load_dotenv  # noqa: E402
from app.tools import ATOMIC_TOOLS  # noqa: E402
from core.arch_graph import (  # noqa: E402
    _sanitize_obj as _strict_scrub,
    build_architecture_graph,
    list_skills_safe,
)
from core.i18n import LOCALES_DIR, get_lang, normalize_lang  # noqa: E402
from core.settings import tomllib  # noqa: E402
from core.paths import get_blackbox_dir, get_dashboard_dir, get_data_dir, get_memory_dir, get_vault_dir  # noqa: E402
from core.settings import get_cloud_host, get_cloud_port, get_worker_root  # noqa: E402
from core.watergate import (  # noqa: E402
    DEFAULT_GEMINI_MONTHLY_CAP_USD,
    DEFAULT_OPENAI_MONTHLY_CAP_USD,
    _month_bounds_in_tz,
    get_pacific_tz,
)

OUT_HTML = ROOT_DIR / "dashboard" / "jarvis_cockpit.html"
BUTLER_LEDGER_DB = ROOT_DIR / "memory" / ".api_ledger.db"

# 清洗内部代码文档字符串中的过度包装术语，保持总览舱客观克制的事实陈述风格
_PLAIN_TERM_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("SQLite FTS5", "本地全文检索"),
    ("FTS5", "全文检索"),
    ("SQLite WAL", "本地持久化存储"),
    ("WAL 无锁并发", "并发读写支持"),
    ("无锁并发", "并发读写支持"),
    ("WAL", "事务日志"),
    ("SQLite", "本地数据表"),
    ("单向控制二极管", "单向控制端口"),
    ("AppContainer", "独立受限进程"),
    ("Evaluator-Optimizer", "双模型交叉校验"),
    ("盲审防幻觉", "交叉复核"),
    ("盲审", "交叉复核"),
    ("防幻觉", "结果复核"),
    ("出口 DLP", "外发内容检查"),
    ("Outbound DLP (Data Loss Prevention)", "外发内容检查"),
    ("DLP", "外发检查"),
    ("PBKDF2-HMAC-SHA256", "单向加盐哈希"),
    ("PBKDF2", "单向加盐哈希"),
    ("冷启动预算", "启动加载行数"),
    ("双脑交响", "双模型并发推演"),
    ("API 水闸", "按量接口月度限额"),
    ("水闸", "月度限额"),
    ("认证熔断保护器", "认证状态保护"),
    ("物理熔断", "访问阻断"),
    ("软熔断", "自动降级"),
    ("熔断", "限流保护"),
    ("沙箱", "隔离目录"),
    ("NEURAL CORE", "CORE MODULES"),
    ("AST 模块", "代码组件"),
    ("mtime", "文件变更时间戳"),
    ("打开全息总览.vbs", "总览桌面窗口"),
    ("已全闭环上线", "已启用"),
    ("创世血脉", "开发者签名"),
    ("原初血脉", "原始签名"),
    ("生父", "原作者"),
    ("认主", "身份校验"),
)


def _plain_desc(raw_text: str) -> str:
    txt = str(raw_text or "").strip()
    for src, dst in _PLAIN_TERM_REPLACEMENTS:
        txt = re.sub(re.escape(src), dst, txt, flags=re.IGNORECASE)
    txt = re.sub(r"\b\d+\s*/\s*245\s*行", "启动加载范围", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8", errors="replace").splitlines()) if path.exists() else 0


def _parse_today_highlights(today_path: Path) -> dict[str, list[dict[str, Any]]]:
    """从 `dashboard/TODAY.md` 提取近期关键节点与待办事项。"""
    deadlines: list[dict[str, Any]] = []
    todos: list[dict[str, Any]] = []
    if not today_path.is_file():
        return {"deadlines": deadlines, "todos": todos}

    section = ""
    for raw_ln in today_path.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = raw_ln.strip()
        if ln.startswith("## "):
            section = ln[3:].strip()
            continue
        if not ln or ln.startswith(">"):
            continue

        if "死线" in section or "重点" in section or "节点" in section:
            m_dl = re.match(r"^[-*]\s*\*\*(.+?)\*\*[：:]\s*(.+)$", ln)
            if m_dl:
                deadlines.append(
                    {
                        "date": _plain_desc(m_dl.group(1).strip()),
                        "text": _plain_desc(m_dl.group(2).strip()),
                    }
                )
            elif ln.startswith(("- ", "* ")):
                deadlines.append({"date": "近期", "text": _plain_desc(ln[2:].strip())})

        elif "待办" in section:
            m_td = re.match(r"^(?:\d+\.|[-*])\s*\[([ xX])\]\s*(.+)$", ln)
            if m_td:
                done = m_td.group(1).lower() == "x"
                body = m_td.group(2).strip()
                body = re.sub(r"\[tier:[^\]]+\]", "", body).strip()
                date_tag = ""
                m_dt = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", body)
                if m_dt:
                    date_tag = m_dt.group(1)[5:]
                    body = (body[: m_dt.start()] + body[m_dt.end() :]).strip(" -·")
                todos.append(
                    {
                        "done": done,
                        "text": _plain_desc(body),
                        "date": date_tag,
                    }
                )

    return {"deadlines": deadlines[:8], "todos": todos[:12]}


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


def _discover_script_modules() -> list[tuple[str, str]]:
    """提取 `core/`、`app/`、`scripts/`、`worker/` 下各模块的职责说明。"""
    mods: list[tuple[str, str]] = []
    for sub in ("core", "app", "scripts", "worker", "worker/pipelines"):
        d = ROOT_DIR / Path(sub)
        if not d.exists():
            continue
        for py in sorted(d.glob("*.py")):
            if py.name.startswith("_"):
                continue
            doc_line = ""
            try:
                tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
                doc = ast.get_docstring(tree) or ""
                for ln in doc.splitlines():
                    s = ln.strip()
                    if s:
                        doc_line = re.sub(r"^Jarvis(?:\s+OS|-Worker)?\s*[—\-:：]\s*", "", s)
                        break
            except Exception:
                doc_line = ""
            mods.append((f"{sub}/{py.name}", (_plain_desc(doc_line) or "功能模块")[:88]))
    return mods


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
    if not db_path.is_file():
        return totals

    now_utc = datetime.now(timezone.utc)
    utc_start, utc_end = _month_bounds_in_tz(now_utc, timezone.utc)
    pt_start, pt_end = _month_bounds_in_tz(now_utc, get_pacific_tz())

    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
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

    ctl_port = int(env_map.get("WORKER_CTL_PORT", "47293") or "47293")
    try:
        with socket.create_connection(("127.0.0.1", ctl_port), timeout=0.18):
            stats["online"] = True
    except OSError:
        stats["online"] = False

    if (env_map.get("WECOM_WORKER_AGENT_ID") and env_map.get("WECOM_WORKER_SECRET")) or (
        env_map.get("WECOM_WORKER_LIVE", "").strip() == "1"
    ):
        stats["wecom2_live"] = True
    else:
        env_worker_file = _worker_path("secrets", ".env.worker")
        cloud_tok = ""
        tunnel_port = 18444
        if env_worker_file.is_file():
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
        if not stats["wecom2_live"] and cloud_tok:
            try:
                h_req = urllib.request.Request(
                    f"http://127.0.0.1:{tunnel_port}/health",
                    headers={"Authorization": f"Bearer {cloud_tok}"},
                )
                with urllib.request.urlopen(h_req, timeout=0.8) as h_resp:
                    h_obj = json.loads(h_resp.read(4096).decode("utf-8", errors="replace"))
                if isinstance(h_obj, dict) and h_obj.get("wecom_configured") is True:
                    stats["wecom2_live"] = True
            except Exception:
                pass

    db_path = _worker_path("state", "worker.db")
    if not db_path.is_file():
        return stats

    month_prefix = f"{datetime.now().strftime('%Y-%m')}%"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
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


def _probe_local_port(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.12):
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


_CFG_CENTER_CSS = """
  /* === 顶部模型与账号配置按钮 === */
  .cfg-launch-btn {
    display: flex; align-items: center; gap: 7px;
    padding: 6px 15px; border-radius: 999px;
    background: linear-gradient(135deg, rgba(14, 116, 144, 0.55), rgba(30, 64, 175, 0.55));
    border: 1px solid rgba(56, 189, 248, 0.68);
    color: #e0f2fe; font-size: 12.5px; font-weight: 700; letter-spacing: 0.4px;
    cursor: pointer; box-shadow: 0 0 18px rgba(56, 189, 248, 0.25);
    transition: all .2s ease;
  }
  .cfg-launch-btn:hover {
    background: linear-gradient(135deg, rgba(2, 132, 199, 0.82), rgba(37, 99, 235, 0.82));
    border-color: #bae6fd; transform: translateY(-1px);
    box-shadow: 0 0 24px rgba(56, 189, 248, 0.48);
  }

  /* === 弹窗通用遮罩 === */
  .cfg-mask {
    position: fixed; inset: 0; z-index: 60;
    background: rgba(2, 6, 16, 0.72);
    backdrop-filter: blur(10px);
    display: none; align-items: center; justify-content: center;
    padding: 18px; user-select: text;
  }
  .cfg-mask.open { display: flex; }

  .auth-box {
    width: min(440px, 94vw);
    background: rgba(8, 20, 38, 0.96);
    border: 1px solid rgba(56, 189, 248, 0.40);
    border-radius: 18px; padding: 24px 26px 22px;
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.78), 0 0 32px rgba(56, 189, 248, 0.14);
  }
  .auth-title { font-size: 16.5px; font-weight: 700; color: var(--cyan); margin-bottom: 6px; }
  .auth-sub { font-size: 12.5px; color: var(--mut); line-height: 1.55; margin-bottom: 16px; }

  .cfg-panel {
    width: min(1140px, 96vw); height: min(810px, 92vh);
    background: rgba(7, 17, 33, 0.96);
    border: 1px solid rgba(125, 211, 252, 0.36);
    border-radius: 20px;
    box-shadow: 0 28px 80px rgba(0, 0, 0, 0.82), 0 0 42px rgba(14, 116, 180, 0.22);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .cfg-hd {
    padding: 15px 22px;
    border-bottom: 1px solid rgba(125, 211, 252, 0.16);
    background: rgba(5, 12, 24, 0.72);
    display: flex; align-items: center; justify-content: space-between; gap: 14px;
  }
  .cfg-tabs { display: flex; gap: 8px; }
  .cfg-tab {
    padding: 7px 16px; border-radius: 99px; font-size: 13px; font-weight: 700;
    background: rgba(12, 28, 52, 0.8); color: var(--mut);
    border: 1px solid rgba(125, 211, 252, 0.18); cursor: pointer; transition: .18s;
  }
  .cfg-tab:hover { color: var(--fg); border-color: var(--bd-hi); }
  .cfg-tab.on {
    background: linear-gradient(135deg, rgba(2, 132, 199, 0.48), rgba(30, 64, 175, 0.48));
    color: #fff; border-color: var(--acc);
    box-shadow: 0 0 16px rgba(56, 189, 248, 0.26);
  }
  .cfg-body { flex: 1; overflow-y: auto; padding: 18px 22px 26px; }
  .cfg-body::-webkit-scrollbar { width: 7px; }
  .cfg-body::-webkit-scrollbar-thumb { background: rgba(125, 211, 252, 0.26); border-radius: 99px; }

  .cfg-toast {
    padding: 9px 16px; font-size: 12.5px; font-weight: 600;
    border-bottom: 1px solid rgba(125, 211, 252, 0.16);
    display: none; align-items: center; justify-content: space-between;
  }
  .cfg-toast.ok { display: flex; background: rgba(6, 78, 59, 0.65); color: #a7f3d0; }
  .cfg-toast.err { display: flex; background: rgba(127, 29, 29, 0.72); color: #fecaca; }

  .cfg-grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 13px; margin-bottom: 16px; }
  .cfg-grid-3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
  @media (max-width: 920px) {
    .cfg-grid-2, .cfg-grid-3 { grid-template-columns: 1fr; }
  }
  .cfg-card {
    background: rgba(11, 25, 46, 0.82);
    border: 1px solid rgba(125, 211, 252, 0.18);
    border-radius: 14px; padding: 14px 16px;
    display: flex; flex-direction: column; gap: 9px;
  }
  .cfg-card.hi { border-color: rgba(56, 189, 248, 0.48); background: rgba(14, 32, 58, 0.9); }
  .cfg-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  .cfg-lbl { font-size: 11.5px; color: var(--mut); margin-bottom: 3px; display: block; }
  .cfg-inp, .cfg-sel {
    width: 100%; padding: 7px 10px; border-radius: 9px;
    background: #06101f; color: var(--fg);
    border: 1px solid rgba(125, 211, 252, 0.24);
    font-size: 12.5px; outline: none;
  }
  .cfg-sel option { background: #071326; color: #f0f7ff; }
  .cfg-inp:focus, .cfg-sel:focus { border-color: var(--acc); }

  .cbtn {
    padding: 6px 12px; border-radius: 9px; font-size: 12px; font-weight: 600;
    border: 1px solid rgba(125, 211, 252, 0.28);
    background: rgba(16, 38, 68, 0.88); color: var(--pri);
    cursor: pointer; transition: .16s; display: inline-flex; align-items: center; gap: 5px;
  }
  .cbtn:hover { border-color: var(--bd-hi); color: #fff; background: rgba(24, 54, 94, 0.95); }
  .cbtn.pri {
    background: linear-gradient(135deg, #0284c7, #2563eb);
    border-color: #7dd3fc; color: #fff;
  }
  .cbtn.pri:hover { filter: brightness(1.1); }
  .cbtn.ok {
    background: rgba(5, 150, 105, 0.28); border-color: rgba(52, 211, 153, 0.55); color: #6ee7b7;
  }
  .cbtn.danger {
    background: rgba(153, 27, 27, 0.26); border-color: rgba(248, 113, 113, 0.45); color: #fca5a5;
  }
  .cbtn:disabled { opacity: 0.5; cursor: wait; }

  .test-res { font-size: 11.5px; line-height: 1.45; padding: 6px 10px; border-radius: 8px; display: none; }
  .test-res.ok { display: block; background: rgba(6, 78, 59, 0.45); color: #6ee7b7; border: 1px solid rgba(52, 211, 153, 0.3); }
  .test-res.err { display: block; background: rgba(127, 29, 29, 0.45); color: #fca5a5; border: 1px solid rgba(248, 113, 113, 0.3); }
  .test-res.info { display: block; background: rgba(14, 58, 98, 0.55); color: #bae6fd; border: 1px solid rgba(56, 189, 248, 0.3); }

  .mdl-pills { display: flex; flex-wrap: wrap; gap: 5px; max-height: 64px; overflow-y: auto; }
  .mdl-pill {
    font-family: "Cascadia Mono", Consolas, monospace; font-size: 10.5px;
    padding: 2px 7px; border-radius: 6px;
    background: rgba(6, 16, 32, 0.88); color: #bae6fd;
    border: 1px solid rgba(125, 211, 252, 0.18);
  }
  .slot-tier-row {
    display: grid; grid-template-columns: 62px 1.15fr 1.35fr 84px 28px;
    gap: 6px; align-items: center;
  }
  @media (max-width: 640px) {
    .slot-tier-row { grid-template-columns: 1fr; }
  }
  .qr-frame {
    width: 176px; height: 176px; padding: 8px; border-radius: 12px;
    background: #ffffff; margin: 8px auto;
    display: flex; align-items: center; justify-content: center;
  }
  .qr-frame svg { width: 100%; height: 100%; display: block; }
"""

_CFG_CENTER_HTML = """
  <!-- 本机管理密码验证窗 -->
  <div class="cfg-mask" id="authMask">
    <div class="auth-box" id="authBox"></div>
  </div>

  <!-- 动态按需挂载的二级小窗（平时隐藏，无常驻 DOM 内容） -->
  <div class="cfg-mask" id="devVerifyMask">
    <div class="auth-box" id="devVerifyBox" style="width:min(460px,94vw);"></div>
  </div>

  <!-- 模型与账号配置中心 -->
  <div class="cfg-mask" id="cfgMask">
    <div class="cfg-panel">
      <div class="cfg-hd">
        <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;">
          <div>
            <div style="font-size:16px;font-weight:700;color:var(--cyan);">J.A.R.V.I.S. 中枢配置舱</div>
            <div style="font-size:11.5px;color:var(--mut);margin-top:2px;">127.0.0.1 本机回环服务 · 订阅换号 / 第三方 API / 六档模型分配（保存立即生效）</div>
          </div>
          <div class="cfg-tabs">
            <button class="cfg-tab on" id="tabBtnProviders" onclick="switchCfgTab('providers')">账号与 API 渠道</button>
            <button class="cfg-tab" id="tabBtnRouting" onclick="switchCfgTab('routing')">六档模型分配</button>
            <button class="cfg-tab" id="tabBtnSecurity" onclick="switchCfgTab('security')">管理密码</button>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <button class="cbtn danger" onclick="lockAndCloseCfg()" title="清除解锁会话并关闭">锁定退出</button>
          <button class="drawer-close" onclick="closeCfgModal()" title="关闭窗口 (Esc)">×</button>
        </div>
      </div>
      <div class="cfg-toast" id="cfgToast"></div>
      <div class="cfg-body" id="cfgBody"></div>
    </div>
  </div>
"""

_CFG_CENTER_JS = r"""
/* === 3. 模型与账号配置中心 + 实时概览热同步 + 无痕彩蛋校验 === */
const authMask = document.getElementById('authMask');
const authBox = document.getElementById('authBox');
const devVerifyMask = document.getElementById('devVerifyMask');
const devVerifyBox = document.getElementById('devVerifyBox');
const cfgMask = document.getElementById('cfgMask');
const cfgBody = document.getElementById('cfgBody');
const cfgToast = document.getElementById('cfgToast');

let CFG_STATE = null;
let activeCfgTab = 'providers';
let editingCustom = null;
let draftRoutingSlots = {};
let toastTimer = null;
let oauthPollTimer = null;
let pendingUnlockCallback = null;

const UI_TERM_MAP = [
  [/\u7194\u65ad\u9700\u91cd\u767b/g, '需重新登录'],
  [/\u7194\u65ad/g, '限流保护'],
  [/\u6c34\u95f8/g, '备用额度'],
  [/pbkdf\x32/gi, '单向哈希']
];
function cleanUiTerm(s) {
  let out = String(s ?? '');
  for (const [re, dst] of UI_TERM_MAP) out = out.replace(re, dst);
  return out;
}

// 服务端在线模式下启用轻量心跳、关窗自动退出与页面加载实时模型对齐
if (DATA.liveServer && location.protocol.startsWith('http')) {
  const sendPing = () => fetch('/api/ping', { method: 'POST', keepalive: true }).catch(() => {});
  setInterval(sendPing, 15000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) sendPing(); });
  window.addEventListener('pagehide', () => {
    if (navigator.sendBeacon) navigator.sendBeacon('/api/window-closed', '1');
  });
  hydrateLiveOverview();
}

async function hydrateLiveOverview() {
  try {
    const resp = await fetch('/api/overview', {
      method: 'GET',
      credentials: 'same-origin',
      headers: { 'X-Cockpit-Req': '1' }
    });
    if (!resp.ok) return;
    const body = await resp.json();
    if (body && body.ok && body.overview) {
      applyOverviewSnapshot(body.overview);
    }
  } catch (_) {}
}

function applyOverviewSnapshot(ov) {
  if (ov && isLive()) tourOverview(ov);
  if (!ov || typeof ov !== 'object') return;
  DATA.overview = {
    ...DATA.overview,
    any_provider_connected: ov.any_provider_connected ?? DATA.overview.any_provider_connected,
    connected_providers: ov.connected_providers ?? DATA.overview.connected_providers,
    active_preset: ov.active_preset || DATA.overview.active_preset,
    has_custom_routing: Boolean(ov.has_custom_routing),
    custom_provider_count: Number(ov.custom_provider_count ?? DATA.overview.custom_provider_count ?? 0),
    custom_aliases: Array.isArray(ov.custom_aliases) ? ov.custom_aliases : (DATA.overview.custom_aliases || []),
    slots: Array.isArray(ov.slots) ? ov.slots : (DATA.overview.slots || [])
  };
  if (ov.memory_tree) {
    DATA.memoryTree = ov.memory_tree;
  }
  refreshStageRouterSummary();
  if (activeDrawerKind === 'router') {
    const prevSim = document.getElementById('simBox')?.value || '';
    renderRouterDrawerBody(prevSim);
  } else if (activeDrawerKind === 'memory') {
    renderMemoryTreeExtra(DATA.memoryTree);
  }
}

function applyNewCfgState(newState) {
  if (!newState) return;
  CFG_STATE = newState;
  syncDraftSlotsFromState();
  if (newState.overview) {
    applyOverviewSnapshot({
      ...newState.overview,
      memory_tree: newState.memory_tree || DATA.memoryTree
    });
    if (newState.overview.any_provider_connected && isLive()) refreshSkills();
  }
}

function showCfgToast(msg, ok = true) {
  if (!cfgToast) return;
  cfgToast.className = 'cfg-toast ' + (ok ? 'ok' : 'err');
  cfgToast.innerHTML = `<span>${ok ? '✓ ' : '⚠ '}${esc(msg)}</span><button class="cbtn" style="padding:2px 8px;font-size:11px;" onclick="cfgToast.style.display='none'">关闭</button>`;
  cfgToast.style.display = 'flex';
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { cfgToast.style.display = 'none'; }, 6000);
}

async function wakeDesktopHud() {
  try {
    const { ok, data } = await apiCall('/api/hud/wake', 'POST', {});
    if (!ok) throw new Error(data.error || 'HUD launch failed');
  } catch (err) { showCfgToast(err.message, false); }
}

async function apiCall(path, method = 'GET', bodyObj = null) {
  const opts = {
    method,
    credentials: 'same-origin',
    headers: { 'X-Cockpit-Req': '1' }
  };
  if (bodyObj !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(bodyObj);
  }
  const resp = await fetch(path, opts);
  let data = {};
  try { data = await resp.json(); } catch (_) {}
  if (resp.status === 401 && path.startsWith('/api/skills/') && path !== '/api/skills/list') {
    await ensureUnlockedThen(async () => { await refreshSkills(); });
    throw new Error(data.error || '会话已锁定，请重新验证管理密码');
  }
  if (resp.status === 401 && (path.startsWith('/api/config/') || path.startsWith('/api/lineage/'))) {
    cfgMask.classList.remove('open');
    devVerifyMask.classList.remove('open');
    await ensureUnlockedThen(path.startsWith('/api/lineage/') ? openDevVerifyModal : loadConfigStateAndOpen);
    throw new Error(data.error || '会话已锁定，请重新验证管理密码');
  }
  return { status: resp.status, ok: resp.ok && data.ok !== false, data };
}

async function ensureUnlockedThen(actionFn) {
  if (!DATA.liveServer || location.protocol === 'file:') {
    authBox.innerHTML = `
      <div class="auth-title">请通过总览桌面入口打开</div>
      <div class="auth-sub">
        当前浏览的是离线静态快照（<code>file://</code>），不包含任何密钥与写入接口。<br/><br/>
        请在桌面悬浮窗点击「<b>总览</b>」按钮（或运行 <code>py -3 jarvis_ctl.py cockpit</code>）进入实时管理模式。
      </div>
      <div style="display:flex;justify-content:flex-end;">
        <button class="cbtn pri" onclick="authMask.classList.remove('open')">知道了</button>
      </div>`;
    authMask.classList.add('open');
    return;
  }

  try {
    const { data } = await apiCall('/api/auth/status');
    if (data.overview) applyOverviewSnapshot(data.overview);
    if (data.unlocked) {
      await actionFn();
      return;
    }
    pendingUnlockCallback = actionFn;
    renderAuthModal(Boolean(data.initialized), Number(data.locked_sec || 0));
  } catch (err) {
    authBox.innerHTML = `
      <div class="auth-title">本机配置服务未响应</div>
      <div class="auth-sub">请从桌面悬浮窗重新点击「总览」启动本机微服务。（${esc(err.message)}）</div>
      <div style="display:flex;justify-content:flex-end;"><button class="cbtn" onclick="authMask.classList.remove('open')">关闭</button></div>`;
    authMask.classList.add('open');
  }
}

async function openConfigCenter(targetTab = null) {
  closeDrawer();
  if (targetTab) activeCfgTab = targetTab;
  await ensureUnlockedThen(loadConfigStateAndOpen);
}

function renderAuthModal(initialized, lockedSec = 0) {
  if (!initialized) {
    authBox.innerHTML = `
      <div class="auth-title">首次使用 · 设置本机管理密码</div>
      <div class="auth-sub">该密码仅以单向哈希保存在当前电脑本地（不上传云端、不入版本库），用于保护账号切换、API 密钥与模型路由设置。</div>
      <label class="cfg-lbl">设置管理密码（至少 4 位）</label>
      <input type="password" id="setupPw1" class="cfg-inp" placeholder="输入管理密码…" style="margin-bottom:10px;"/>
      <label class="cfg-lbl">再次确认密码</label>
      <input type="password" id="setupPw2" class="cfg-inp" placeholder="再次输入确认…" style="margin-bottom:12px;" onkeydown="if(event.key==='Enter')submitSetupPw()"/>
      <div class="test-res err" id="authErrBox" style="margin-bottom:10px;"></div>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button class="cbtn" onclick="pendingUnlockCallback=null;authMask.classList.remove('open')">取消</button>
        <button class="cbtn pri" onclick="submitSetupPw()">保存并继续</button>
      </div>`;
    authMask.classList.add('open');
    setTimeout(() => document.getElementById('setupPw1')?.focus(), 50);
  } else {
    const lockHint = lockedSec > 0 ? `<div class="test-res err" style="display:block;margin-bottom:10px;">错误次数过多，请等待 ${lockedSec} 秒后再试</div>` : '';
    authBox.innerHTML = `
      <div class="auth-title">验证本机管理密码</div>
      <div class="auth-sub">请输入本机管理密码以继续操作。</div>
      ${lockHint}
      <input type="password" id="loginPwInput" class="cfg-inp" placeholder="输入管理密码并按回车…" style="margin-bottom:12px;" onkeydown="if(event.key==='Enter')submitLoginPw()"/>
      <div class="test-res err" id="authErrBox" style="margin-bottom:10px;"></div>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button class="cbtn" onclick="pendingUnlockCallback=null;authMask.classList.remove('open')">取消</button>
        <button class="cbtn pri" onclick="submitLoginPw()">确认解锁 →</button>
      </div>`;
    authMask.classList.add('open');
    setTimeout(() => document.getElementById('loginPwInput')?.focus(), 50);
  }
}

async function submitSetupPw() {
  const p1 = (document.getElementById('setupPw1')?.value || '').trim();
  const p2 = (document.getElementById('setupPw2')?.value || '').trim();
  const errEl = document.getElementById('authErrBox');
  if (p1.length < 4) { errEl.textContent = '密码至少需要 4 位字符'; errEl.style.display = 'block'; return; }
  if (p1 !== p2) { errEl.textContent = '两次输入的密码不一致'; errEl.style.display = 'block'; return; }
  const { ok, data } = await apiCall('/api/auth/setup', 'POST', { password: p1 });
  if (!ok) { errEl.textContent = data.error || '设置失败'; errEl.style.display = 'block'; return; }
  authMask.classList.remove('open');
  const cb = pendingUnlockCallback;
  pendingUnlockCallback = null;
  if (cb) await cb();
  else await loadConfigStateAndOpen();
}

async function submitLoginPw() {
  const pw = document.getElementById('loginPwInput')?.value || '';
  const errEl = document.getElementById('authErrBox');
  const { ok, data } = await apiCall('/api/auth/login', 'POST', { password: pw });
  if (!ok) { errEl.textContent = data.error || '密码验证未通过'; errEl.style.display = 'block'; return; }
  authMask.classList.remove('open');
  const cb = pendingUnlockCallback;
  pendingUnlockCallback = null;
  if (cb) await cb();
  else await loadConfigStateAndOpen();
}

/* ---------------- 左上角 J.A.R.V.I.S. 无痕 7 连击隐藏校验窗 ---------------- */
const brandTitleEl = document.getElementById('brandTitle');
let brandClickTimes = [];
let devVerifyState = {
  enrolled: false,
  verified: false,
  statusLabel: '',
  enrollChallenge: '',
  rebindExpanded: false,
  pendingQrSvg: '',
  pendingSecret: '',
  feedbackOk: true,
  feedbackMsg: ''
};

if (brandTitleEl) {
  brandTitleEl.addEventListener('click', () => {
    const now = performance.now();
    brandClickTimes = brandClickTimes.filter(t => (now - t) <= 2500);
    brandClickTimes.push(now);
    if (brandClickTimes.length >= 7) {
      brandClickTimes = [];
      closeDrawer();
      ensureUnlockedThen(openDevVerifyModal);
    }
  });
}

async function openDevVerifyModal() {
  try {
    const { ok, data } = await apiCall('/api/lineage/status');
    if (ok) {
      devVerifyState.enrolled = Boolean(data.enrolled || data.totp_bound);
      devVerifyState.verified = Boolean(data.verified || data.creator_verified);
      devVerifyState.statusLabel = data.status_label || (devVerifyState.enrolled ? '已绑定动态口令验证器' : '未绑定动态口令验证器');
      devVerifyState.enrollChallenge = data.enroll_challenge || '';
      creatorResonance = devVerifyState.verified;
    }
  } catch (_) {}
  devVerifyState.feedbackMsg = '';
  renderDevVerifyModal();
  devVerifyMask.classList.add('open');
}

async function refreshDevChallenge() {
  try {
    const { ok, data } = await apiCall('/api/lineage/challenge', 'POST', {});
    if (ok && data.challenge) {
      devVerifyState.enrollChallenge = data.challenge;
      renderDevVerifyModal();
    }
  } catch (_) {}
}

function closeDevVerifyModal() {
  devVerifyState.pendingQrSvg = '';
  devVerifyState.pendingSecret = '';
  devVerifyState.rebindExpanded = false;
  devVerifyMask.classList.remove('open');
}

function renderDevVerifyModal() {
  if (!devVerifyBox) return;
  const stBadgeCls = devVerifyState.enrolled ? 'ok' : 'warn';
  const stBadgeTxt = devVerifyState.statusLabel || (devVerifyState.enrolled ? '已绑定动态口令验证器' : '未绑定动态口令验证器');
  const fbHtml = devVerifyState.feedbackMsg
    ? `<div class="test-res ${devVerifyState.feedbackOk ? 'ok' : 'err'}" style="display:block;margin-bottom:10px;">${esc(devVerifyState.feedbackMsg)}</div>`
    : '';

  let bodyHtml = '';
  if (devVerifyState.pendingQrSvg) {
    bodyHtml = `
      <div class="d-desc" style="margin-bottom:6px;">请使用手机 Authenticator 扫描下方二维码，并输入生成的 6 位动态码完成绑定：</div>
      <div class="qr-frame">${devVerifyState.pendingQrSvg}</div>
      <div class="mono" style="font-size:11px;color:var(--mut);text-align:center;margin-bottom:10px;word-break:break-all;">手动密钥：${esc(devVerifyState.pendingSecret)}</div>
      <div style="display:flex;gap:8px;">
        <input class="cfg-inp mono" id="dvConfirmCode" maxlength="6" placeholder="输入 6 位动态码…" onkeydown="if(event.key==='Enter')submitDevConfirm()"/>
        <button class="cbtn pri" style="white-space:nowrap;" onclick="submitDevConfirm()">确认绑定</button>
      </div>`;
  } else if (devVerifyState.enrolled) {
    const rebindSection = devVerifyState.rebindExpanded ? `
      <div style="margin-top:12px;padding-top:10px;border-top:1px dashed rgba(125,211,252,0.18);">
        <label class="cfg-lbl">更换验证器设备（输入原验证器当前 6 位动态码或 jseal1: 根钥印章）</label>
        <div style="display:flex;gap:8px;">
          <input class="cfg-inp mono" id="dvRebindCurCode" maxlength="200" placeholder="当前 6 位动态码或 jseal1:…"/>
          <button class="cbtn" style="white-space:nowrap;" onclick="startDevEnroll(true)">生成新二维码</button>
        </div>
      </div>` : `
      <div style="margin-top:10px;display:flex;justify-content:space-between;align-items:center;">
        <button class="cbtn" style="font-size:11.5px;padding:4px 10px;" onclick="devVerifyState.rebindExpanded=true;renderDevVerifyModal()">更换验证器设备</button>
        <span style="font-size:11px;color:var(--mut);">持续至撤销或进程退出</span>
      </div>`;

    bodyHtml = `
      <label class="cfg-lbl">输入手机验证器上的 6 位动态码</label>
      <div style="display:flex;gap:8px;">
        <input class="cfg-inp mono" id="dvVerifyCode" maxlength="200" placeholder="6 位动态码…" onkeydown="if(event.key==='Enter')submitDevVerify()"/>
        <button class="cbtn ok" style="white-space:nowrap;" onclick="submitDevVerify()">校验动态码</button>
      </div>
      ${rebindSection}`;
  } else {
    const chal = devVerifyState.enrollChallenge || '';
    const cmdStr = chal ? `py -3 jarvis_ctl.py lineage --authorize-enroll ${chal}` : 'py -3 jarvis_ctl.py lineage --authorize-enroll';
    bodyHtml = `
      <div class="d-desc" style="margin-bottom:8px;">首次绑定须凭原作者离线 Ed25519 根私钥签发授权印章（防止非本人设备抢绑）：</div>
      <div class="d-card" style="padding:8px 10px;margin-bottom:10px;">
        <div class="cfg-row" style="margin-bottom:4px;">
          <span style="font-size:11px;color:var(--mut);">一次性绑定挑战码（5 分钟有效）</span>
          <button class="cbtn" style="padding:2px 8px;font-size:11px;" onclick="refreshDevChallenge()">刷新挑战</button>
        </div>
        <div class="mono" style="font-size:11px;color:var(--pri);word-break:break-all;">${esc(cmdStr)}</div>
      </div>
      <label class="cfg-lbl">粘贴原作者根私钥签发的 jseal1: 授权印章</label>
      <div style="display:flex;gap:8px;">
        <input class="cfg-inp mono" id="dvRootSealInput" placeholder="jseal1:chal:…" onkeydown="if(event.key==='Enter')startDevEnroll(false)"/>
        <button class="cbtn pri" style="white-space:nowrap;" onclick="startDevEnroll(false)">核验并生成二维码</button>
      </div>`;
  }

  devVerifyBox.innerHTML = `
    <div class="cfg-row" style="margin-bottom:6px;">
      <div class="auth-title" style="margin:0;">身份校验（2FA）</div>
      <span class="tag ${stBadgeCls}">${esc(stBadgeTxt)}</span>
    </div>
    <div class="auth-sub" style="margin-bottom:12px;">仅用于原作者归属印记与老搭档交流语态共鸣；每个实例的当前使用者（Boss）始终保有最高控制与定制权。</div>
    ${fbHtml}
    ${bodyHtml}
    <div style="display:flex;justify-content:flex-end;margin-top:14px;">
      <button class="cbtn" onclick="closeDevVerifyModal()">关闭</button>
    </div>`;
}

async function startDevEnroll(isRebind) {
  const curCode = isRebind ? (document.getElementById('dvRebindCurCode')?.value || '').trim() : '';
  const authSeal = isRebind ? '' : (document.getElementById('dvRootSealInput')?.value || '').trim();
  const { ok, data } = await apiCall('/api/lineage/enroll', 'POST', { current_code: curCode, auth_seal: authSeal });
  if (!ok) {
    devVerifyState.feedbackOk = false;
    devVerifyState.feedbackMsg = data.error || '无法生成绑定二维码';
    renderDevVerifyModal();
    return;
  }
  devVerifyState.pendingQrSvg = data.qr_svg || '';
  devVerifyState.pendingSecret = data.secret_b32 || '';
  devVerifyState.feedbackMsg = '';
  renderDevVerifyModal();
}

async function submitDevConfirm() {
  const code = (document.getElementById('dvConfirmCode')?.value || '').trim();
  const { ok, data } = await apiCall('/api/lineage/confirm', 'POST', { code });
  if (!ok) {
    devVerifyState.feedbackOk = false;
    devVerifyState.feedbackMsg = data.error || '动态码校验未通过';
    renderDevVerifyModal();
    return;
  }
  devVerifyState.pendingQrSvg = '';
  devVerifyState.pendingSecret = '';
  devVerifyState.rebindExpanded = false;
  devVerifyState.enrolled = true;
  devVerifyState.verified = true;
  devVerifyState.statusLabel = '已绑定动态口令验证器 · 当前会话已校验';
  devVerifyState.feedbackOk = true;
  devVerifyState.feedbackMsg = data.message || '动态口令验证器绑定成功';
  creatorResonance = true;
  renderDevVerifyModal();
}

async function submitDevVerify() {
  const code = (document.getElementById('dvVerifyCode')?.value || '').trim();
  const { ok, data } = await apiCall('/api/lineage/verify', 'POST', { code });
  devVerifyState.feedbackOk = ok;
  devVerifyState.feedbackMsg = ok ? (data.message || '开发者身份校验通过') : (data.error || '动态码校验未通过');
  if (ok) {
    devVerifyState.verified = true;
    devVerifyState.statusLabel = '已绑定动态口令验证器 · 当前会话已校验';
    creatorResonance = true;
  }
  renderDevVerifyModal();
}

/* ---------------- 配置中心主体逻辑 ---------------- */
async function loadConfigStateAndOpen() {
  const { ok, data } = await apiCall('/api/config/state');
  if (!ok) return;
  applyNewCfgState(data.state);
  cfgMask.classList.add('open');
  switchCfgTab(activeCfgTab);
}

function syncDraftSlotsFromState() {
  draftRoutingSlots = JSON.parse(JSON.stringify((CFG_STATE && CFG_STATE.effective_slots) || {}));
}

function closeCfgModal() {
  cfgMask.classList.remove('open');
  if (oauthPollTimer) { clearInterval(oauthPollTimer); oauthPollTimer = null; }
}

async function lockAndCloseCfg() {
  await apiCall('/api/auth/logout', 'POST', {});
  CFG_STATE = null;
  closeCfgModal();
}

function switchCfgTab(tab) {
  activeCfgTab = tab;
  document.getElementById('tabBtnProviders')?.classList.toggle('on', tab === 'providers');
  document.getElementById('tabBtnRouting')?.classList.toggle('on', tab === 'routing');
  document.getElementById('tabBtnSecurity')?.classList.toggle('on', tab === 'security');
  if (tab === 'providers') renderProvidersTab();
  else if (tab === 'routing') renderRoutingTab();
  else renderSecurityTab();
}

function renderResultBox(id, res) {
  const el = document.getElementById(id);
  if (!el) return;
  if (res.ok) {
    el.className = 'test-res ok';
    el.textContent = `✓ ${cleanUiTerm(res.detail || ('连通正常 (' + res.latency_ms + ' ms)'))}`;
  } else {
    el.className = 'test-res err';
    el.textContent = `✕ ${cleanUiTerm(res.error || '连接失败')}`;
  }
}

async function runQuickTest(btnEl, resultBoxId, payload) {
  const orig = btnEl.innerHTML;
  btnEl.disabled = true;
  btnEl.innerHTML = '测试中…';
  try {
    const { data } = await apiCall('/api/config/provider/test', 'POST', payload);
    renderResultBox(resultBoxId, data);
  } catch (e) {
    renderResultBox(resultBoxId, { ok: false, error: e.message });
  } finally {
    btnEl.disabled = false;
    btnEl.innerHTML = orig;
  }
}

function startOauthProgressPolling() {
  if (oauthPollTimer) clearInterval(oauthPollTimer);
  oauthPollTimer = setInterval(async () => {
    if (!cfgMask.classList.contains('open')) {
      clearInterval(oauthPollTimer); oauthPollTimer = null; return;
    }
    try {
      const { ok, data } = await apiCall('/api/config/oauth/status');
      if (!ok) return;
      if (data.state) {
        data.state.oauth_flows = data.flows || {};
        applyNewCfgState(data.state);
      }
      const flows = data.flows || {};
      const anyRunning = Object.values(flows).some(f => f && f.status === 'running');
      if (activeCfgTab === 'providers') renderProvidersTab();
      if (!anyRunning) {
        clearInterval(oauthPollTimer); oauthPollTimer = null;
      }
    } catch (_) {}
  }, 2500);
}

async function triggerOauthAction(target, btnEl) {
  const orig = btnEl.innerHTML;
  btnEl.disabled = true;
  btnEl.innerHTML = '请稍候…';
  try {
    const { ok, data } = await apiCall('/api/config/oauth/launch', 'POST', { target });
    if (data.state) applyNewCfgState(data.state);
    showCfgToast(cleanUiTerm(data.message || data.error || '操作已提交'), ok);
    if (activeCfgTab === 'providers') renderProvidersTab();
    if (ok && data.status === 'running') startOauthProgressPolling();
  } catch (e) {
    showCfgToast(e.message, false);
  } finally {
    btnEl.disabled = false;
    btnEl.innerHTML = orig;
  }
}

/* ---------------- Tab 1: 账号与 API 渠道 ---------------- */
function renderProvidersTab() {
  if (!CFG_STATE) return;
  const bpMap = {};
  (CFG_STATE.builtin_providers || []).forEach(p => bpMap[p.id] = p);
  const agy = bpMap.agy || {};
  const codex = bpMap.codex || {};
  const dom = bpMap.domestic || {};
  const oai = bpMap.watergate_openai || {};
  const gem = bpMap.watergate_gemini || {};
  const customs = CFG_STATE.custom_providers || [];
  const flows = CFG_STATE.oauth_flows || {};
  const apiReady = [dom, oai, gem, ...customs].some(p => p.connected);

  const renderOauthCard = (p, targetKey, friendlyName, installUrl) => {
    const fl = flows[targetKey];
    const flowHtml = fl && fl.message
      ? `<div class="test-res ${fl.status === 'error' ? 'err' : (fl.status === 'done' ? 'ok' : 'info')}" style="display:block;">${esc(cleanUiTerm(fl.message))}</div>`
      : '';
    return `
      <details class="cfg-card" ${p.healthy || fl?.message ? 'open' : ''}>
        <summary style="cursor:pointer">
          <span class="d-name">${esc(friendlyName)}</span>
          <span class="tag ${p.healthy ? 'ok' : ''}">${p.healthy ? '已就绪 · 已登录' : esc(p.badge || '待检查')}</span>
        </summary>
        <div class="d-desc">${esc(cleanUiTerm(p.detail || ''))}</div>
        <div class="mdl-pills">${(p.models || []).map(m => `<span class="mdl-pill">${esc(m)}</span>`).join('')}</div>
        <div class="cfg-row" style="margin-top:auto;padding-top:4px;">
          <div style="display:flex;gap:7px;flex-wrap:wrap;">
            ${!p.installed ? `<a class="cbtn" href="${installUrl}" target="_blank" rel="noopener noreferrer">安装 CLI</a>` : ''}
            <button class="cbtn pri" onclick="triggerOauthAction('${targetKey}', this)">${p.healthy ? '切换账号 / 重登' : '登录账号'}</button>
            ${p.healthy ? `<button class="cbtn ok" onclick="runQuickTest(this, 'tres_${targetKey}', {provider_id:'${targetKey}'})">连通测试</button>` : ''}
            ${targetKey === 'agy' && p.healthy ? '<button class="cbtn" onclick="triggerOauthAction(\'refresh_models\', this)">刷新模型</button>' : ''}
          </div>
        </div>
        ${flowHtml}
        <div class="test-res" id="tres_${targetKey}"></div>
      </details>`;
  };

  let editorHtml = '';
  if (editingCustom !== null) {
    const ec = editingCustom;
    const tplBtns = (CFG_STATE.templates || []).map(t =>
      `<button class="chip-btn" onclick="applyProviderTemplate('${esc(t.template_id)}')">${esc(t.name)}</button>`
    ).join('');
    const modelsStr = (ec.models || []).join(', ');
    editorHtml = `
      <div class="cfg-card hi" style="margin-bottom:16px;">
        <div class="cfg-row">
          <span class="d-name" style="color:var(--cyan);font-size:14px;">${ec._isEdit ? '编辑自定义 API 渠道' : '新增第三方 API 渠道（点下方模板自动填好地址与协议）'}</span>
          <button class="cbtn" onclick="editingCustom=null;renderProvidersTab()">收起</button>
        </div>
        <div class="chip-row" style="margin:2px 0 4px;">${tplBtns}</div>
        <div class="cfg-grid-3" style="margin-bottom:6px;">
          <div>
            <label class="cfg-lbl">渠道名称（如：硅基流动 / OpenRouter）</label>
            <input class="cfg-inp" id="ec_name" value="${esc(ec.name || '')}" placeholder="例如：硅基流动"/>
          </div>
          <div>
            <label class="cfg-lbl">对话唤醒简称（逗号分隔，发“切到 简称”即可切换）</label>
            <input class="cfg-inp" id="ec_aliases" value="${esc((ec.aliases || []).join(', '))}" placeholder="例如：硅基, sf"/>
          </div>
          <div>
            <label class="cfg-lbl">接口协议格式</label>
            <select class="cfg-sel" id="ec_protocol">
              <option value="openai" ${ec.protocol==='openai'?'selected':''}>OpenAI 兼容 (/chat/completions)</option>
              <option value="anthropic" ${ec.protocol==='anthropic'?'selected':''}>Anthropic Claude 原生 (/v1/messages)</option>
              <option value="gemini" ${ec.protocol==='gemini'?'selected':''}>Google Gemini 原生 (:generateContent)</option>
            </select>
          </div>
        </div>
        <div class="cfg-grid-3" style="margin-bottom:6px;">
          <div>
            <label class="cfg-lbl">接口地址 Base URL</label>
            <input class="cfg-inp mono" id="ec_base_url" value="${esc(ec.base_url || '')}" placeholder="https://api.siliconflow.cn/v1"/>
          </div>
          <div>
            <label class="cfg-lbl">API Key ${ec.has_key ? `(已存 ${esc(ec.api_key_masked)}，留空保持不变)` : ''}</label>
            <input type="password" class="cfg-inp mono" id="ec_api_key" value="" placeholder="${ec.has_key ? '留空沿用原密钥，输入新值即覆盖' : '粘贴 sk-... 密钥'}"/>
          </div>
          <div>
            <label class="cfg-lbl">网络代理策略</label>
            <select class="cfg-sel" id="ec_proxy">
              <option value="auto" ${(ec.use_proxy||'auto')==='auto'?'selected':''}>自动分流（按目标域名选择直连或本机代理）</option>
              <option value="direct" ${ec.use_proxy==='direct'?'selected':''}>强制直连</option>
              <option value="proxy" ${ec.use_proxy==='proxy'?'selected':''}>强制走本机代理 (:7890)</option>
            </select>
          </div>
        </div>
        <div class="cfg-grid-2" style="margin-bottom:6px;">
          <div>
            <div class="cfg-row" style="margin-bottom:3px;">
              <label class="cfg-lbl" style="margin:0;">可用模型 ID 列表（逗号分隔）</label>
              <button class="cbtn" style="padding:2px 9px;font-size:11px;" onclick="pullDraftModels(this)">拉取模型列表</button>
            </div>
            <input class="cfg-inp mono" id="ec_models" value="${esc(modelsStr)}" placeholder="deepseek-ai/DeepSeek-V3, deepseek-ai/DeepSeek-R1"/>
            <div class="mdl-pills" id="ec_fetched_pills" style="margin-top:5px;"></div>
          </div>
          <div>
            <label class="cfg-lbl">默认模型（留空默认取列表第 1 个）</label>
            <input class="cfg-inp mono" id="ec_default_model" value="${esc(ec.default_model || '')}" placeholder="例如：deepseek-ai/DeepSeek-V3"/>
          </div>
        </div>
        <div class="cfg-row" style="padding-top:4px;">
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="cbtn ok" onclick="testCustomDraft(this)">连通测试</button>
            <button class="cbtn pri" onclick="saveCustomDraft(this)">保存并启用</button>
            <button class="cbtn" onclick="editingCustom=null;renderProvidersTab()">取消</button>
          </div>
        </div>
        <div class="test-res" id="tres_custom_draft"></div>
      </div>`;
  }

  const customCardsHtml = customs.length ? customs.map((cp, idx) => `
    <div class="cfg-card" style="opacity:${cp.enabled ? '1' : '0.62'}">
      <div class="cfg-row">
        <div style="display:flex;align-items:center;gap:7px;">
          <span class="d-name">${esc(cp.name)}</span>
          <span class="tag blue">${esc(cp.protocol.toUpperCase())}</span>
        </div>
        <span class="tag ${cp.enabled ? 'ok' : 'warn'}">${cp.enabled ? '已启用' : '已停用'}</span>
      </div>
      <div class="mono" style="font-size:11px;color:var(--mut);word-break:break-all;">${esc(cp.base_url)} · Key: ${cp.has_key ? esc(cp.api_key_masked) : '未配'}</div>
      <div class="mdl-pills">${(cp.models || []).map(m => `<span class="mdl-pill">${esc(m)}</span>`).join('')}</div>
      <div class="d-desc" style="margin:0;font-size:11.5px;color:var(--pri);">对话切换口令：「切到 ${esc((cp.aliases && cp.aliases[0]) || cp.name)}」</div>
      <div class="cfg-row" style="margin-top:auto;padding-top:4px;">
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="cbtn ok" onclick="runQuickTest(this, 'tres_cp_${idx}', {provider_id:'${esc(cp.id)}'})">连通测试</button>
          <button class="cbtn" onclick="openEditCustom(${idx})">编辑</button>
          <button class="cbtn" onclick="toggleCustomProvider('${esc(cp.id)}', ${!cp.enabled})">${cp.enabled ? '停用' : '启用'}</button>
          <button class="cbtn danger" onclick="deleteCustomProvider('${esc(cp.id)}', '${esc(cp.name)}')">删除</button>
        </div>
      </div>
      <div class="test-res" id="tres_cp_${idx}"></div>
    </div>`).join('') : `<div class="d-card"><div class="d-desc">尚未添加第三方 API 渠道。点击右上角「<b>+ 新增 API 渠道</b>」可接入硅基流动、OpenRouter、阿里云百炼、Kimi 或任意兼容接口。</div></div>`;

  cfgBody.innerHTML = `
    <div class="sec-title" style="margin-top:0;">第一步：连接你的 AI 大脑（任选任意一种方式即可点亮）</div>
    <details class="cfg-card" ${editingCustom !== null || apiReady ? 'open' : ''}>
    <summary style="cursor:pointer"><b>API Key 快速接入</b>（推荐新手 · 支持 DeepSeek / OpenAI / Gemini / 硅基流动 / OpenRouter 等）${apiReady ? '<span class="tag ok">已就绪</span>' : ''}</summary>
    <div class="cfg-grid-3">
      <div class="cfg-card">
        <div class="cfg-row">
          <span class="d-name">直连备用 API</span>
          <span class="tag ${dom.has_key ? 'ok' : 'warn'}">${dom.has_key ? esc(dom.api_key_masked) : '未配密钥'}</span>
        </div>
        <div>
          <label class="cfg-lbl">接口地址 Base URL</label>
          <input class="cfg-inp mono" id="bi_dom_url" value="${esc(dom.base_url || 'https://api.deepseek.com/v1')}"/>
        </div>
        <div>
          <label class="cfg-lbl">API Key（留空保持不变）</label>
          <input type="password" class="cfg-inp mono" id="bi_dom_key" placeholder="${dom.has_key ? '已存 ' + esc(dom.api_key_masked) : '输入 DOMESTIC_API_KEY'}"/>
        </div>
        <div>
          <label class="cfg-lbl">默认模型</label>
          <input class="cfg-inp mono" id="bi_dom_model" value="${esc(dom.default_model || 'deepseek-chat')}"/>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto;">
          <button class="cbtn ok" onclick="testBuiltinDom(this)">连通测试</button>
          <button class="cbtn pri" onclick="saveBuiltinDom(this)">保存</button>
          <button class="cbtn" onclick="syncDomToEcs(this)" title="同步至云端节点供本机关机时顶班使用">同步至云端</button>
        </div>
        <div class="test-res" id="tres_bi_dom"></div>
      </div>

      <div class="cfg-card">
        <div class="cfg-row">
          <span class="d-name">OpenAI 官方按量备用</span>
          <span class="tag ${oai.has_key ? 'ok' : 'warn'}">${oai.has_key ? esc(oai.api_key_masked) : '未配密钥'}</span>
        </div>
        <div>
          <label class="cfg-lbl">接口地址 Base URL</label>
          <input class="cfg-inp mono" id="bi_oai_url" value="${esc(oai.base_url || 'https://api.openai.com/v1')}"/>
        </div>
        <div>
          <label class="cfg-lbl">API Key（留空保持不变）</label>
          <input type="password" class="cfg-inp mono" id="bi_oai_key" placeholder="${oai.has_key ? '已存 ' + esc(oai.api_key_masked) : '输入 OPENAI_API_KEY'}"/>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1.2fr;gap:6px;">
          <div>
            <label class="cfg-lbl">主管家月上限 ($)</label>
            <input type="number" step="0.5" class="cfg-inp mono" id="bi_oai_cap" value="${esc(oai.monthly_cap_usd ?? 12)}"/>
          </div>
          <div>
            <label class="cfg-lbl">默认模型</label>
            <input class="cfg-inp mono" id="bi_oai_go" value="${esc(oai.go_model || 'gpt-6.2-sol')}"/>
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto;">
          <button class="cbtn ok" onclick="testBuiltinOai(this)">连通测试</button>
          <button class="cbtn pri" onclick="saveBuiltinOai(this)">保存</button>
        </div>
        <div class="test-res" id="tres_bi_oai"></div>
      </div>

      <div class="cfg-card">
        <div class="cfg-row">
          <span class="d-name">Gemini 官方按量备用</span>
          <span class="tag ${gem.has_key ? 'ok' : 'warn'}">${gem.has_key ? esc(gem.api_key_masked) : '未配密钥'}</span>
        </div>
        <div>
          <label class="cfg-lbl">接口地址 Base URL</label>
          <input class="cfg-inp mono" id="bi_gem_url" value="${esc(gem.base_url || 'https://generativelanguage.googleapis.com/v1beta')}"/>
        </div>
        <div>
          <label class="cfg-lbl">API Key（留空保持不变）</label>
          <input type="password" class="cfg-inp mono" id="bi_gem_key" placeholder="${gem.has_key ? '已存 ' + esc(gem.api_key_masked) : '输入 GEMINI_API_KEY'}"/>
        </div>
        <div>
          <label class="cfg-lbl">主管家月上限 ($ USD)</label>
          <input type="number" step="0.5" class="cfg-inp mono" id="bi_gem_cap" value="${esc(gem.monthly_cap_usd ?? 28)}"/>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto;">
          <button class="cbtn ok" onclick="testBuiltinGem(this)">连通测试</button>
          <button class="cbtn pri" onclick="saveBuiltinGem(this)">保存</button>
        </div>
        <div class="test-res" id="tres_bi_gem"></div>
      </div>
    </div>

    <div class="cfg-row" style="margin:14px 0 8px;">
      <span class="sec-title" style="margin:0;">自定义第三方 API 渠道</span>
      <button class="cbtn pri" onclick="openNewCustom()">+ 新增 API 渠道</button>
    </div>
    ${editorHtml}
    <div class="cfg-grid-2">${customCardsHtml}</div>
    </details>
    ${renderOauthCard(codex, 'codex', 'OpenAI Codex (ChatGPT 订阅 CLI)', 'https://developers.openai.com/codex/cli/')}
    ${renderOauthCard(agy, 'agy', 'Google Antigravity (Gemini / Claude 订阅 CLI)', 'https://antigravity.google/')}
  `;
}

function testBuiltinDom(btn) {
  const k = document.getElementById('bi_dom_key')?.value.trim();
  runQuickTest(btn, 'tres_bi_dom', {
    provider_id: 'domestic',
    base_url: document.getElementById('bi_dom_url')?.value.trim(),
    api_key: k || '__KEEP__',
    model: document.getElementById('bi_dom_model')?.value.trim()
  });
}
async function saveBuiltinDom(btn) {
  const k = document.getElementById('bi_dom_key')?.value.trim();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', {
      action: 'save_builtin', id: 'domestic',
      base_url: document.getElementById('bi_dom_url')?.value.trim(),
      default_model: document.getElementById('bi_dom_model')?.value.trim(),
      api_key: k || '__KEEP__'
    });
    if (data.state) applyNewCfgState(data.state);
    showCfgToast(ok ? '直连备用 API 已保存' : data.error, ok);
    renderProvidersTab();
  } finally { btn.disabled = false; }
}
async function syncDomToEcs(btn) {
  const orig = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = '同步中…';
  try {
    const { ok, data } = await apiCall('/api/config/sync-ecs', 'POST', {});
    showCfgToast(data.message || data.error, ok);
  } catch (e) { showCfgToast(e.message, false); }
  finally { btn.disabled = false; btn.innerHTML = orig; }
}

function testBuiltinOai(btn) {
  const k = document.getElementById('bi_oai_key')?.value.trim();
  runQuickTest(btn, 'tres_bi_oai', {
    provider_id: 'watergate_openai',
    base_url: document.getElementById('bi_oai_url')?.value.trim(),
    api_key: k || '__KEEP__',
    model: document.getElementById('bi_oai_go')?.value.trim()
  });
}
async function saveBuiltinOai(btn) {
  const k = document.getElementById('bi_oai_key')?.value.trim();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', {
      action: 'save_builtin', id: 'watergate_openai',
      base_url: document.getElementById('bi_oai_url')?.value.trim(),
      monthly_cap_usd: Number(document.getElementById('bi_oai_cap')?.value || 12),
      go_model: document.getElementById('bi_oai_go')?.value.trim(),
      api_key: k || '__KEEP__'
    });
    if (data.state) applyNewCfgState(data.state);
    showCfgToast(ok ? 'OpenAI 备用配置已保存' : data.error, ok);
    renderProvidersTab();
  } finally { btn.disabled = false; }
}

function testBuiltinGem(btn) {
  const k = document.getElementById('bi_gem_key')?.value.trim();
  runQuickTest(btn, 'tres_bi_gem', {
    provider_id: 'watergate_gemini',
    base_url: document.getElementById('bi_gem_url')?.value.trim(),
    api_key: k || '__KEEP__',
    model: 'gemini-2.5-flash'
  });
}
async function saveBuiltinGem(btn) {
  const k = document.getElementById('bi_gem_key')?.value.trim();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', {
      action: 'save_builtin', id: 'watergate_gemini',
      base_url: document.getElementById('bi_gem_url')?.value.trim(),
      monthly_cap_usd: Number(document.getElementById('bi_gem_cap')?.value || 28),
      api_key: k || '__KEEP__'
    });
    if (data.state) applyNewCfgState(data.state);
    showCfgToast(ok ? 'Gemini 备用配置已保存' : data.error, ok);
    renderProvidersTab();
  } finally { btn.disabled = false; }
}

function openNewCustom() {
  const firstTpl = (CFG_STATE.templates || [])[0] || {};
  editingCustom = {
    _isEdit: false, id: '', name: firstTpl.name || '', aliases: firstTpl.aliases || [],
    protocol: firstTpl.protocol || 'openai', base_url: firstTpl.base_url || 'https://',
    use_proxy: firstTpl.use_proxy || 'auto', models: firstTpl.models || [],
    default_model: (firstTpl.models && firstTpl.models[0]) || '', has_key: false
  };
  renderProvidersTab();
}
function openEditCustom(idx) {
  const cp = (CFG_STATE.custom_providers || [])[idx];
  if (!cp) return;
  editingCustom = { ...JSON.parse(JSON.stringify(cp)), _isEdit: true };
  renderProvidersTab();
}
function applyProviderTemplate(tplId) {
  const tpl = (CFG_STATE.templates || []).find(t => t.template_id === tplId);
  if (!tpl || !editingCustom) return;
  editingCustom.id = editingCustom._isEdit ? editingCustom.id : tpl.id;
  editingCustom.name = tpl.name;
  editingCustom.aliases = tpl.aliases || [];
  editingCustom.protocol = tpl.protocol;
  editingCustom.base_url = tpl.base_url;
  editingCustom.use_proxy = tpl.use_proxy || 'auto';
  editingCustom.models = tpl.models || [];
  editingCustom.default_model = (tpl.models && tpl.models[0]) || '';
  renderProvidersTab();
}
function collectCustomForm() {
  const k = document.getElementById('ec_api_key')?.value.trim();
  const modelsRaw = document.getElementById('ec_models')?.value || '';
  const models = modelsRaw.split(/[,，\n;]+/).map(s => s.trim()).filter(Boolean);
  return {
    id: editingCustom?.id || '',
    name: document.getElementById('ec_name')?.value.trim() || '自定义 API',
    aliases: (document.getElementById('ec_aliases')?.value || '').split(/[,，\s;]+/).map(s => s.trim()).filter(Boolean),
    protocol: document.getElementById('ec_protocol')?.value || 'openai',
    base_url: document.getElementById('ec_base_url')?.value.trim() || '',
    use_proxy: document.getElementById('ec_proxy')?.value || 'auto',
    api_key: k ? k : '__KEEP__',
    models,
    default_model: document.getElementById('ec_default_model')?.value.trim() || (models[0] || ''),
    enabled: editingCustom?.enabled !== false
  };
}
function testCustomDraft(btn) {
  const form = collectCustomForm();
  runQuickTest(btn, 'tres_custom_draft', { ...form, provider_id: form.id || 'draft', model: form.default_model });
}
async function pullDraftModels(btn) {
  const form = collectCustomForm();
  const orig = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = '拉取中…';
  try {
    const { ok, data } = await apiCall('/api/config/provider/models', 'POST', { ...form, provider_id: form.id || 'draft' });
    if (!ok) { renderResultBox('tres_custom_draft', { ok: false, error: data.error }); return; }
    const fetched = data.models || [];
    const curInput = document.getElementById('ec_models');
    if (curInput && !curInput.value.trim()) {
      curInput.value = fetched.slice(0, 6).join(', ');
      const defInp = document.getElementById('ec_default_model');
      if (defInp && !defInp.value.trim() && fetched[0]) defInp.value = fetched[0];
    }
    const pillBox = document.getElementById('ec_fetched_pills');
    if (pillBox) {
      pillBox.innerHTML = fetched.slice(0, 40).map(m =>
        `<span class="mdl-pill" style="cursor:pointer;" title="点击加入可用模型" onclick="addFetchedModelPill('${esc(m)}')">+ ${esc(m)}</span>`
      ).join('');
    }
    showCfgToast(`已获取 ${fetched.length} 个模型，点击下方标签可快速添加`, true);
  } catch (e) {
    renderResultBox('tres_custom_draft', { ok: false, error: e.message });
  } finally { btn.disabled = false; btn.innerHTML = orig; }
}
function addFetchedModelPill(m) {
  const inp = document.getElementById('ec_models');
  if (!inp) return;
  const list = inp.value.split(/[,，\n;]+/).map(s => s.trim()).filter(Boolean);
  if (!list.includes(m)) list.push(m);
  inp.value = list.join(', ');
  const defInp = document.getElementById('ec_default_model');
  if (defInp && !defInp.value.trim()) defInp.value = m;
}
async function saveCustomDraft(btn) {
  const form = collectCustomForm();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', { action: 'upsert_custom', ...form });
    if (!ok) { showCfgToast(data.error || '保存失败', false); return; }
    applyNewCfgState(data.state);
    editingCustom = null;
    showCfgToast(`渠道「${form.name}」已保存`, true);
    renderProvidersTab();
  } finally { btn.disabled = false; }
}
async function toggleCustomProvider(id, enabled) {
  const { ok, data } = await apiCall('/api/config/provider/save', 'POST', { action: 'toggle_custom', id, enabled });
  if (ok && data.state) { applyNewCfgState(data.state); renderProvidersTab(); }
}
async function deleteCustomProvider(id, name) {
  if (!confirm(`确定删除自定义渠道「${name}」吗？`)) return;
  const { ok, data } = await apiCall('/api/config/provider/save', 'POST', { action: 'delete_custom', id });
  if (ok && data.state) { applyNewCfgState(data.state); showCfgToast(`已删除 ${name}`, true); renderProvidersTab(); }
}

/* ---------------- Tab 2: 六档模型分配（严格同步模型真实档位，零虚标） ---------------- */
function extractAgyBakedEffort(modelName) {
  const m = String(modelName || '').match(/\(\s*(xhigh|high|medium|low)\s*\)\s*$|-(xhigh|high|medium|low)\s*$/i);
  if (!m) return null;
  return (m[1] || m[2] || '').toLowerCase();
}

function getProviderCatalogForRouting() {
  const list = [];
  (CFG_STATE.builtin_providers || []).filter(p => (p.connected ?? p.healthy) && p.models?.length).forEach(p => {
    list.push({ id: p.id, name: cleanUiTerm(p.name), models: p.models || [] });
  });
  (CFG_STATE.custom_providers || []).filter(c => c.enabled && c.has_key && c.models?.length).forEach(c => {
    list.push({ id: `custom:${c.id}`, name: `${c.name}`, models: c.models || [] });
  });
  return list;
}

function renderRoutingTab() {
  if (!CFG_STATE) return;
  const catalog = getProviderCatalogForRouting();
  if (!catalog.length) {
    cfgBody.innerHTML = '<div class="d-card">连接上方任一账号或 API Key 后，系统将自动为您分配六档模型（也可随时微调）。</div>';
    return;
  }
  const catMap = {};
  catalog.forEach(p => catMap[p.id] = p);

  const presetLabels = {
    system_default: '系统默认自动对齐',
    default_dual_oauth: '双订阅常规方案',
    dec08_post_gpt: '停 GPT 后 · 全 Gemini + API 方案',
    pure_api: '纯 API 独立方案',
    custom: '自定义手动分配'
  };
  const curPresetLbl = presetLabels[CFG_STATE.active_preset] || CFG_STATE.active_preset;

  const renderTierSelector = (slotKey, tierKey, labelTxt, allowNone) => {
    const slotObj = draftRoutingSlots[slotKey] || {};
    const cur = slotObj[tierKey] || {};
    const curPid = cur.provider_id || (allowNone ? 'none' : '');
    const provModels = (catMap[curPid]?.models || []).slice();

    const provOpts = [
      ...(!catMap[curPid] && curPid !== 'none' ? ['<option value="" selected disabled>未连接 · 请选择</option>'] : []),
      ...(allowNone ? [`<option value="none" ${curPid==='none'?'selected':''}>— 不设${labelTxt} —</option>`] : []),
      ...catalog.map(p => `<option value="${esc(p.id)}" ${p.id===curPid?'selected':''}>${esc(p.name)}</option>`)
    ].join('');

    const disabledAttr = !catMap[curPid] ? 'disabled' : '';
    const mdlOpts = curPid === 'none'
      ? '<option value="">—</option>'
      : provModels.map(m => `<option value="${esc(m)}" ${m===cur.model?'selected':''}>${esc(m)}</option>`).join('');

    const bakedEff = curPid === 'agy' ? extractAgyBakedEffort(cur.model) : null;
    const eff = bakedEff || cur.effort || 'medium';
    return `
      <div class="slot-tier-row">
        <span style="font-size:11.5px;font-weight:700;color:${tierKey==='primary'?'var(--cyan)':'var(--mut)'};">${labelTxt}</span>
        <select class="cfg-sel" onchange="onSlotProvChange('${slotKey}','${tierKey}',this.value)">${provOpts}</select>
        <select class="cfg-sel mono" ${disabledAttr} onchange="onSlotModelChange('${slotKey}','${tierKey}',this.value)">${mdlOpts}</select>
        <select class="cfg-sel" ${disabledAttr} onchange="onSlotEffortChange('${slotKey}','${tierKey}',this.value)">
          <option value="low" ${eff==='low'?'selected':''}>思考: 低</option>
          <option value="medium" ${eff==='medium'?'selected':''}>思考: 中</option>
          <option value="high" ${eff==='high'?'selected':''}>思考: 高</option>
          <option value="xhigh" ${eff==='xhigh'?'selected':''}>思考: 极高</option>
        </select>
        <button class="cbtn" style="padding:5px 7px;" ${disabledAttr} title="手动输入模型 ID" onclick="promptCustomSlotModel('${slotKey}','${tierKey}')">✎</button>
      </div>`;
  };

  const slotCards = (CFG_STATE.slot_definitions || []).map(sd => `
    <div class="cfg-card">
      <div class="cfg-row">
        <div>
          <div class="d-name" style="font-size:14px;color:var(--cyan);">${esc(sd.title)}</div>
          <div class="d-desc" style="margin-top:2px;">${esc(sd.subtitle)}</div>
        </div>
        <button class="cbtn ok" onclick="testSlotPrimary('${esc(sd.slot)}', this)">实测本档</button>
      </div>
      ${renderTierSelector(sd.slot, 'primary', '主力模型', false)}
      ${renderTierSelector(sd.slot, 'fallback_1', '备选 1', true)}
      ${renderTierSelector(sd.slot, 'fallback_2', '备选 2', true)}
      <div class="test-res" id="tres_slot_${esc(sd.slot)}"></div>
    </div>`).join('');

  cfgBody.innerHTML = `
    <div class="cfg-card hi" style="margin-bottom:14px;">
      <div class="cfg-row">
        <div>
          <span style="font-size:12.5px;color:var(--mut);">当前生效方案：</span>
          <b style="font-size:13.5px;color:var(--ok);">${esc(curPresetLbl)}</b>
        </div>
        <div style="display:flex;gap:7px;flex-wrap:wrap;">
          <button class="cbtn" onclick="applyRoutingPreset('default_dual_oauth')">双订阅常规档</button>
          <button class="cbtn pri" onclick="applyRoutingPreset('dec08_post_gpt')">全 Gemini + API 档</button>
          <button class="cbtn" onclick="applyRoutingPreset('pure_api')">纯 API 档</button>
          <button class="cbtn" onclick="applyRoutingPreset('system_default')">恢复系统默认</button>
        </div>
      </div>
    </div>
    <div class="cfg-grid-2">${slotCards}</div>
    <div style="display:flex;justify-content:flex-end;gap:10px;padding-top:4px;">
      <button class="cbtn pri" style="padding:10px 24px;font-size:13.5px;" onclick="saveCustomRoutingSlots(this)">保存六档模型分配（立即同步生效）</button>
    </div>
  `;
}

function onSlotProvChange(slotKey, tierKey, newPid) {
  if (!draftRoutingSlots[slotKey]) draftRoutingSlots[slotKey] = {};
  if (newPid === 'none') {
    draftRoutingSlots[slotKey][tierKey] = null;
  } else {
    const cat = getProviderCatalogForRouting().find(p => p.id === newPid);
    const firstModel = (cat && cat.models && cat.models[0]) || '';
    const baked = newPid === 'agy' ? extractAgyBakedEffort(firstModel) : null;
    const prevEff = baked || draftRoutingSlots[slotKey][tierKey]?.effort || 'medium';
    draftRoutingSlots[slotKey][tierKey] = { provider_id: newPid, model: firstModel, effort: prevEff };
  }
  renderRoutingTab();
}
function onSlotModelChange(slotKey, tierKey, newModel) {
  const item = draftRoutingSlots[slotKey]?.[tierKey];
  if (!item) return;
  item.model = newModel;
  if (item.provider_id === 'agy') {
    const baked = extractAgyBakedEffort(newModel);
    if (baked) item.effort = baked;
    renderRoutingTab();
  }
}
function onSlotEffortChange(slotKey, tierKey, newEff) {
  const item = draftRoutingSlots[slotKey]?.[tierKey];
  if (!item) return;
  item.effort = newEff;
  if (item.provider_id === 'agy' && item.model) {
    const effCap = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'XHigh' }[newEff] || 'Medium';
    const candidate = item.model.replace(/\(\s*(xhigh|high|medium|low)\s*\)\s*$/i, `(${effCap})`);
    const cat = getProviderCatalogForRouting().find(p => p.id === 'agy');
    if (cat && (cat.models || []).includes(candidate)) {
      item.model = candidate;
    } else {
      const baked = extractAgyBakedEffort(item.model);
      if (baked) item.effort = baked;
    }
    renderRoutingTab();
  }
}
function promptCustomSlotModel(slotKey, tierKey) {
  const cur = draftRoutingSlots[slotKey]?.[tierKey];
  if (!cur) return;
  const typed = prompt('请输入该渠道要调用的模型 ID：', cur.model || '');
  if (typed !== null && typed.trim()) {
    cur.model = typed.trim();
    if (cur.provider_id === 'agy') {
      const baked = extractAgyBakedEffort(cur.model);
      if (baked) cur.effort = baked;
    }
    renderRoutingTab();
  }
}
function testSlotPrimary(slotKey, btn) {
  const pri = draftRoutingSlots[slotKey]?.primary;
  if (!pri || !pri.provider_id) return;
  const pid = pri.provider_id.startsWith('custom:') ? pri.provider_id.slice(7) : pri.provider_id;
  runQuickTest(btn, `tres_slot_${slotKey}`, { provider_id: pid, model: pri.model });
}
async function applyRoutingPreset(presetName) {
  const { ok, data } = await apiCall('/api/config/routing/save', 'POST', { preset: presetName });
  if (ok && data.state) {
    applyNewCfgState(data.state);
    showCfgToast(data.message || '预设已应用并生效', true);
    renderRoutingTab();
  } else {
    showCfgToast(data.error || '切换预设失败', false);
  }
}
async function saveCustomRoutingSlots(btn) {
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/routing/save', 'POST', {
      active_preset: 'custom',
      routing_slots: draftRoutingSlots
    });
    if (ok && data.state) {
      applyNewCfgState(data.state);
      showCfgToast(data.message || '六档模型分配已保存并同步更新', true);
      renderRoutingTab();
    } else {
      showCfgToast(data.error || '保存失败', false);
    }
  } finally { btn.disabled = false; }
}

/* ---------------- Tab 3: 管理密码 ---------------- */
function renderSecurityTab() {
  cfgBody.innerHTML = `
    <div class="cfg-grid-2">
      <div class="cfg-card">
        <div class="d-name" style="font-size:14px;color:var(--cyan);">修改本机管理密码</div>
        <div>
          <label class="cfg-lbl">当前管理密码</label>
          <input type="password" class="cfg-inp" id="sec_cur_pw" placeholder="输入当前密码…"/>
        </div>
        <div>
          <label class="cfg-lbl">新管理密码（至少 4 位）</label>
          <input type="password" class="cfg-inp" id="sec_new_pw1" placeholder="输入新密码…"/>
        </div>
        <div>
          <label class="cfg-lbl">确认新密码</label>
          <input type="password" class="cfg-inp" id="sec_new_pw2" placeholder="再次输入新密码…"/>
        </div>
        <div style="padding-top:4px;">
          <button class="cbtn pri" onclick="submitChangePw(this)">更新管理密码</button>
        </div>
      </div>

      <div class="cfg-card">
        <div class="d-name" style="font-size:14px;color:var(--cyan);">本机访问与密钥保护规则</div>
        <div class="d-desc" style="line-height:1.7;">
          1. <b>本地回环绑定</b>：配置服务仅监听 <code>127.0.0.1:47295</code>，不向局域网或公网暴露端口。<br/>
          2. <b>全链路密钥脱敏</b>：静态 <code>jarvis_cockpit.html</code> 不包含任何密钥，查询接口仅返回掩码。<br/>
          3. <b>防暴力试错</b>：密码哈希存储于 <code>app/.cockpit_auth.json</code>，连续输错 5 次锁定 5 分钟。<br/>
          4. <b>关窗自动回收</b>：关闭总览窗口约 12 秒后，本机微服务端进程自动退出。
        </div>
        <div style="margin-top:auto;padding-top:8px;">
          <button class="cbtn danger" onclick="lockAndCloseCfg()">立即锁定并退出</button>
        </div>
      </div>
    </div>`;
}

async function submitChangePw(btn) {
  const cur = document.getElementById('sec_cur_pw')?.value || '';
  const n1 = (document.getElementById('sec_new_pw1')?.value || '').trim();
  const n2 = (document.getElementById('sec_new_pw2')?.value || '').trim();
  if (n1.length < 4) { showCfgToast('新密码至少需要 4 位字符', false); return; }
  if (n1 !== n2) { showCfgToast('两次输入的新密码不一致', false); return; }
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/auth/change-password', 'POST', { current_password: cur, new_password: n1 });
    showCfgToast(data.message || data.error, ok);
    if (ok) renderSecurityTab();
  } finally { btn.disabled = false; }
}
"""


_UI_LANGS: tuple[str, ...] = ("zh-CN", "en")
_STRICT_PAYLOAD_KEYS = frozenset({"overview", "archGraph", "skillMatrix", "uiStrings", "altBundle"})


def _load_ui_strings() -> dict[str, dict[str, Any]]:
    """读取 `locales/<lang>/ui.toml` 的 `cockpit` 表，供总览舱双语热切换使用。"""
    out: dict[str, dict[str, Any]] = {}
    for lg in _UI_LANGS:
        try:
            with (LOCALES_DIR / lg / "ui.toml").open("rb") as fh:
                data = tomllib.load(fh)
            ck = data.get("cockpit")
            out[lg] = dict(ck) if isinstance(ck, Mapping) else {}
        except (OSError, tomllib.TOMLDecodeError):
            out[lg] = {}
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
        out[key] = _strict_scrub(val) if key in _STRICT_PAYLOAD_KEYS else _sanitize_plain_obj(val)
    return out


def _lang_bundle(lg: str) -> dict[str, Any]:
    try:
        skills = list_skills_safe(lg)
    except Exception:
        skills = []
    try:
        graph = build_architecture_graph(lg)
    except Exception:
        graph = {"lang": lg, "layers": [], "edges": [], "stats": {}}
    return {"lang": lg, "skillMatrix": skills, "archGraph": graph}


_ARCH_CSS = """
  /* === 顶栏：架构蓝图按钮 + 中 | EN 切换 === */
  .arch-launch-btn {
    display: flex; align-items: center; gap: 7px;
    padding: 6px 14px; border-radius: 999px; cursor: pointer;
    background: rgba(12, 28, 52, 0.82); border: 1px solid rgba(125, 211, 252, 0.42);
    color: #e0f2fe; font-size: 12.5px; font-weight: 700; letter-spacing: 0.3px;
    transition: all .2s ease; white-space: nowrap;
  }
  .arch-launch-btn:hover { border-color: #bae6fd; background: rgba(22, 52, 92, 0.92); transform: translateY(-1px); }
  .lang-toggle {
    display: flex; align-items: center; gap: 2px; padding: 3px 4px; border-radius: 999px; cursor: pointer;
    background: rgba(8, 18, 36, 0.82); border: 1px solid rgba(125, 211, 252, 0.30);
    font-size: 11.5px; font-weight: 700; color: var(--mut);
  }
  .lang-toggle .lt { padding: 3px 9px; border-radius: 999px; transition: all .2s; }
  .lang-toggle .lt.on { background: linear-gradient(135deg, #0ea5e9, #2563eb); color: #fff; }
  .lang-toggle .lt-sep { opacity: .35; }

  /* === 中央星核下方的温和点火提示 === */
  .ignition-banner {
    position: absolute; left: 50%; top: 12px; transform: translateX(-50%); z-index: 6;
    display: none; align-items: center; gap: 14px; padding: 8px 10px 8px 18px; border-radius: 999px;
    background: rgba(40, 28, 6, 0.74); border: 1px solid rgba(251, 191, 36, 0.45);
    color: #fde68a; font-size: 12.5px; backdrop-filter: blur(10px);
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.45);
  }
  .ignition-banner button {
    padding: 5px 14px; border-radius: 999px; cursor: pointer; font-weight: 700; font-size: 12px;
    background: linear-gradient(135deg, #f59e0b, #d97706); border: none; color: #1f1300;
  }
  .pos-skills { left: 3.5%; top: 47%; }

  /* === 能力矩阵抽屉 === */
  .sk-card { background: rgba(12, 27, 50, 0.72); border: 1px solid rgba(125, 211, 252, 0.16); border-radius: 12px; margin-bottom: 9px; overflow: hidden; }
  .sk-card.lit { border-color: rgba(52, 211, 153, 0.38); }
  .sk-card.focus { border-color: var(--acc); box-shadow: 0 0 16px rgba(56, 189, 248, 0.28); }
  .sk-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 11px 14px; cursor: pointer; }
  .sk-head:hover { background: rgba(20, 44, 78, 0.5); }
  .sk-name { font-size: 13px; font-weight: 700; color: var(--fg); }
  .sk-sub { font-size: 11.5px; color: var(--mut); margin-top: 3px; line-height: 1.45; }
  .sk-body { padding: 4px 14px 14px; border-top: 1px dashed rgba(125, 211, 252, 0.14); }
  .sk-guide { margin: 10px 0 8px 18px; font-size: 12px; color: var(--fg); opacity: .9; line-height: 1.7; }
  .sk-lbl { display: block; font-size: 11.5px; color: var(--mut); margin: 8px 0 4px; }
  .sk-inp {
    width: 100%; padding: 8px 11px; border-radius: 9px; outline: none;
    background: rgba(5, 12, 24, 0.9); border: 1px solid var(--bd); color: var(--fg);
    font-size: 12.5px; font-family: "Cascadia Mono", Consolas, monospace; user-select: text;
  }
  .sk-inp:focus { border-color: var(--acc); }
  .sk-actions { display: flex; gap: 8px; margin-top: 12px; }
  .sk-btn {
    padding: 6px 14px; border-radius: 999px; cursor: pointer; font-size: 12px; font-weight: 700;
    background: rgba(18, 42, 74, 0.85); color: var(--pri); border: 1px solid var(--bd);
  }
  .sk-btn:hover { border-color: var(--bd-hi); color: #fff; }
  .sk-btn.pri { background: linear-gradient(135deg, #0ea5e9, #2563eb); color: #fff; border-color: transparent; }
  .sk-res { margin-top: 10px; padding: 9px 11px; border-radius: 9px; background: rgba(5, 12, 24, 0.82); border: 1px solid rgba(125, 211, 252, 0.14); font-size: 11.5px; line-height: 1.7; }
  .sk-res .okc { color: var(--ok); } .sk-res .errc { color: var(--warn); }
  .tag.dim { background: rgba(126, 160, 196, 0.12); color: var(--mut); border: 1px solid rgba(126, 160, 196, 0.28); }

  /* === 实时架构蓝图弹窗（纯矢量 SVG） === */
  .arch-mask { position: fixed; inset: 0; z-index: 58; display: none; background: rgba(2, 6, 16, 0.80); backdrop-filter: blur(10px); padding: 14px; }
  .arch-mask.open { display: flex; }
  .arch-shell {
    flex: 1; display: flex; flex-direction: column; min-width: 0; border-radius: 18px; overflow: hidden;
    background: rgba(6, 15, 30, 0.94); border: 1px solid rgba(125, 211, 252, 0.30);
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.7);
  }
  .arch-hd { display: flex; align-items: center; justify-content: space-between; gap: 14px; padding: 12px 18px; border-bottom: 1px solid rgba(125, 211, 252, 0.14); flex-wrap: wrap; }
  .arch-title { font-size: 16px; font-weight: 700; color: var(--cyan); }
  .arch-sub { font-size: 11.5px; color: var(--mut); margin-top: 3px; }
  .arch-hd-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .arch-badge { font-size: 11px; padding: 3px 10px; border-radius: 99px; color: var(--ok); border: 1px solid rgba(52, 211, 153, 0.4); background: rgba(52, 211, 153, 0.10); font-weight: 700; }
  .arch-stats { font-size: 11.5px; color: var(--pri); }
  .arch-btn { padding: 5px 12px; border-radius: 99px; cursor: pointer; font-size: 12px; background: rgba(18, 42, 74, 0.85); color: var(--pri); border: 1px solid var(--bd); }
  .arch-btn:hover { border-color: var(--bd-hi); color: #fff; }
  .arch-viewport { position: relative; flex: 1; overflow: hidden; cursor: grab; background: radial-gradient(circle at 50% 40%, rgba(14, 40, 74, 0.45), rgba(4, 9, 20, 0.2)); }
  .arch-viewport.drag { cursor: grabbing; }
  #archSvg { width: 100%; height: 100%; display: block; user-select: none; }
  .arch-inspector { padding: 10px 18px; min-height: 44px; border-top: 1px solid rgba(125, 211, 252, 0.14); font-size: 12px; color: var(--mut); line-height: 1.6; user-select: text; }
  .arch-inspector b { color: var(--cyan); }
  .arch-inspector .mono { color: var(--pri); }
  .arch-card-rect { fill: rgba(10, 24, 46, 0.92); stroke: rgba(125, 211, 252, 0.28); stroke-width: 1; }
  .arch-toggle { cursor: pointer; }
  .arch-toggle rect { fill: rgba(18, 42, 74, 0.95); stroke: rgba(125, 211, 252, 0.45); }
  .arch-toggle:hover rect { fill: rgba(30, 72, 120, 0.98); }
  .arch-toggle text { fill: #e0f2fe; font-size: 15px; font-weight: 700; text-anchor: middle; pointer-events: none; }
  .arch-hit { fill: transparent; cursor: pointer; }
  .arch-child-hit { fill: transparent; cursor: pointer; }
  .arch-child-hit:hover { fill: rgba(56, 189, 248, 0.10); }
  .arch-child-hit.sel { fill: rgba(56, 189, 248, 0.22); stroke: rgba(125, 211, 252, 0.6); }
  .arch-t-title { fill: #f0f7ff; font-size: 13px; font-weight: 700; pointer-events: none; }
  .arch-t-sub { fill: #7ea0c4; font-size: 10.5px; pointer-events: none; }
  .arch-t-badge { fill: #7dd3fc; font-size: 11px; font-weight: 700; font-family: "Cascadia Mono", Consolas, monospace; text-anchor: end; pointer-events: none; }
  .arch-t-child { fill: #d6e8fa; font-size: 11px; font-family: "Cascadia Mono", Consolas, monospace; pointer-events: none; }
  .arch-t-layer { font-size: 15px; font-weight: 700; pointer-events: none; }
  .arch-edge { fill: none; stroke-width: 1.8; opacity: .82; }
  .arch-edge.dashed { stroke-dasharray: 7 5; opacity: .7; }
  .arch-edge-label { fill: #bcd9f2; font-size: 10.5px; text-anchor: middle; pointer-events: none; }
"""

_ARCH_HTML = """
  <div class="arch-mask" id="archMask">
    <div class="arch-shell">
      <div class="arch-hd">
        <div>
          <div class="arch-title" data-ui="arch.title">J.A.R.V.I.S. 实时系统架构蓝图</div>
          <div class="arch-sub" data-ui="arch.subtitle">纯矢量只读拓扑</div>
        </div>
        <div class="arch-hd-right">
          <span class="arch-badge" data-ui="arch.readonly_badge">只读实时矢量图</span>
          <span class="arch-stats mono" id="archStats"></span>
          <button class="arch-btn" data-ui="arch.expand_all" onclick="archExpandAll()">展开全部</button>
          <button class="arch-btn" data-ui="arch.collapse_all" onclick="archCollapseAll()">收起全部</button>
          <button class="arch-btn" data-ui="arch.fit_view" onclick="archFitView()">适应窗口</button>
          <button class="arch-btn" data-ui="arch.rescan" onclick="reloadArchGraph()">重新扫描</button>
          <button class="drawer-close" onclick="closeArchModal()" title="Esc">×</button>
        </div>
      </div>
      <div class="arch-viewport" id="archViewport">
        <svg id="archSvg" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <marker id="archArrowSolid" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse">
              <path d="M0,0 L10,5 L0,10 z" fill="#7dd3fc"/>
            </marker>
            <marker id="archArrowDashed" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse">
              <path d="M0,0 L10,5 L0,10 z" fill="#fbbf24"/>
            </marker>
            <filter id="archGlow" x="-30%" y="-30%" width="160%" height="160%">
              <feGaussianBlur stdDeviation="2.4" result="b"/>
              <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
            </filter>
          </defs>
          <g id="archScene" transform="translate(20,20) scale(0.6)">
            <g id="archLayersGroup"></g>
            <g id="archEdgesGroup"></g>
            <g id="archCardsGroup"></g>
          </g>
        </svg>
      </div>
      <div class="arch-inspector" id="archInspectorBar"></div>
    </div>
  </div>
"""

_ARCH_JS = r"""
/* === 4. 双语热切换 · 能力矩阵 · 实时架构蓝图 === */
const BUNDLES = {};
BUNDLES[DATA.lang || 'zh-CN'] = { skillMatrix: DATA.skillMatrix || [], archGraph: DATA.archGraph || { layers: [], edges: [], stats: {} } };
if (DATA.altBundle && DATA.altBundle.lang) {
  BUNDLES[DATA.altBundle.lang] = { skillMatrix: DATA.altBundle.skillMatrix || [], archGraph: DATA.altBundle.archGraph || { layers: [], edges: [], stats: {} } };
}

const X_I18N = {
  'zh-CN': {
    node_entries: '多端入口', node_router: '模型路由分配', node_cloud: '云地协同链路',
    node_memory: '记忆与日常账本', node_worker: '独立工作节点', node_skills: '能力矩阵',
    stage_hint: '点击中央星核或各节点卡片查阅实时架构与配置 · Esc 关闭面板',
    sk_guide: '三步点亮', sk_inputs: '配置项', sk_dep: '需先点亮', sk_running: '自检中…',
    sk_saved: '配置已保存', sk_total: '总耗时', sk_empty: '暂无能力数据', sk_masked: '已保存，留空或保持脱敏值即不修改',
    sk_locked: '请先验证本机管理密码', arch_stats: '{l} 层 · {c} 组件 · {sl}/{st} 技能',
    arch_items: '{n} 项', arch_path: '路径', arch_kind: '类型', arch_status: '状态', arch_empty: '暂无架构数据',
    arch_loading: '正在扫描…'
  },
  'en': {
    node_entries: 'Entry Points', node_router: 'Model Routing', node_cloud: 'Cloud-Edge Link',
    node_memory: 'Memory & Ledger', node_worker: 'Worker Studio', node_skills: 'Capabilities',
    stage_hint: 'Click the star core or any node card to inspect live architecture and settings · Esc to close',
    sk_guide: 'Three steps', sk_inputs: 'Settings', sk_dep: 'Unlock first', sk_running: 'Verifying…',
    sk_saved: 'Saved', sk_total: 'Total', sk_empty: 'No capability data', sk_masked: 'Saved. Leave blank or keep the masked value to keep it',
    sk_locked: 'Please verify the local admin password first', arch_stats: '{l} layers · {c} components · {sl}/{st} skills',
    arch_items: '{n} items', arch_path: 'Path', arch_kind: 'Kind', arch_status: 'Status', arch_empty: 'No architecture data',
    arch_loading: 'Scanning…'
  }
};

function fmtX(s, vars) { return String(s).replace(/\{(\w+)\}/g, (_, k) => (vars && vars[k] !== undefined ? vars[k] : '')); }
function tx(key, vars) {
  const d = X_I18N[CUR_LANG] || X_I18N['zh-CN'];
  const v = d[key] !== undefined ? d[key] : (X_I18N['zh-CN'][key] !== undefined ? X_I18N['zh-CN'][key] : key);
  return vars ? fmtX(v, vars) : v;
}
function uiT(path) {
  const walk = (root) => {
    let cur = root;
    for (const p of String(path).split('.')) {
      if (!cur || typeof cur !== 'object' || !(p in cur)) return '';
      cur = cur[p];
    }
    return typeof cur === 'string' ? cur : '';
  };
  const ui = DATA.uiStrings || {};
  return walk(ui[CUR_LANG]) || walk(ui['zh-CN']) || '';
}
function isLive() { return Boolean(DATA.liveServer) && location.protocol.startsWith('http'); }

function adoptLangBundle() {
  const b = BUNDLES[CUR_LANG];
  if (b) { DATA.skillMatrix = b.skillMatrix; DATA.archGraph = b.archGraph; }
}

function applyLang() {
  document.documentElement.lang = CUR_LANG;
  document.querySelectorAll('[data-ui]').forEach(el => {
    const v = uiT(el.dataset.ui);
    if (v) el.textContent = (el.dataset.pre || '') + v;
  });
  document.querySelectorAll('[data-x]').forEach(el => { el.textContent = tx(el.dataset.x); });
  const en = CUR_LANG === 'en';
  const todos = ((DATA.today && DATA.today.todos) || []).filter(t => !t.done).length;
  const setT = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  setT('wakeHudBtn', en ? '🚀 Open HUD' : '🚀 唤起助手');
  setT('kpiTodosVal', en ? `${todos}` : `${todos} 项`);
  setT('kpiCatalogVal', en ? `${DATA.tools.length} tools · ${DATA.skills.length} skills` : `${DATA.tools.length} 工具 · ${DATA.skills.length} 技能`);
  setT('brandTimeVal', DATA.scannedAt);
  setT('coreCaption', en ? `${DATA.modules.length} modules · ${DATA.tools.length} tools · ${DATA.skills.length} skills` : `${DATA.modules.length} 组件 · ${DATA.tools.length} 工具 · ${DATA.skills.length} 技能`);
  setT('nodeEntriesMetric', en ? `${DATA.onlineChannels}/${DATA.totalChannels} channels online` : `${DATA.onlineChannels}/${DATA.totalChannels} 通道在线`);
  const ms = DATA.memoryStats || {};
  setT('nodeMemoryMetric', en ? `Boot load ${ms.total} lines · ${(DATA.vault || []).length} capsules` : `启动加载 ${ms.total} 行 · ${(DATA.vault || []).length} 胶囊`);
  const wk = DATA.worker || {};
  setT('nodeWorkerMetric', en ? `Queue ${wk.queued} · Settled ¥${Math.round(wk.settledCny || 0)}` : `队列 ${wk.queued} · 月结 ¥${Math.round(wk.settledCny || 0)}`);
  refreshStageRouterSummary();
  document.querySelectorAll('#langToggleBtn .lt').forEach(el => el.classList.toggle('on', el.dataset.lang === CUR_LANG));
  updateSkillsNode();
  updateIgnition();
  const archMaskEl = document.getElementById('archMask');
  if (archMaskEl && archMaskEl.classList.contains('open')) { archGraphCur = DATA.archGraph; renderArch(); }
}

function rerenderOpenPanels() {
  if (activeDrawerKind === 'skills') renderSkillsDrawer();
  else if (activeDrawerKind) { const k = activeDrawerKind; openDrawer(k); }
}

async function toggleCockpitLang() {
  CUR_LANG = CUR_LANG === 'en' ? 'zh-CN' : 'en';
  adoptLangBundle();
  translateTour();
  applyLang();
  rerenderOpenPanels();
  if (isLive()) {
    try { await apiCall('/api/i18n/lang', 'POST', { lang: CUR_LANG }); } catch (_) {}
    await refreshSkills();
    if (document.getElementById('archMask').classList.contains('open')) await fetchArchGraph();
  }
}

/* ---------------- 能力矩阵 ---------------- */
let skExpanded = new Set();
let skResults = {};
let skFocus = null;

function skillsLitCount() { return (DATA.skillMatrix || []).filter(s => s.state === 'LIT').length; }

function updateSkillsNode() {
  const el = document.getElementById('nodeSkillsMetric');
  if (!el) return;
  const total = (DATA.skillMatrix || []).length || 12;
  el.textContent = `${skillsLitCount()}/${total} ${uiT('skills.state_lit')}`;
  const led = document.getElementById('skillsLed');
  if (led) led.classList.toggle('warn', skillsLitCount() === 0);
}

function updateIgnition() {
  const b = document.getElementById('ignitionBanner');
  if (!b) return;
  const brain = (DATA.skillMatrix || []).find(s => s.id === 'core.brain');
  const lit = Boolean(brain && brain.state === 'LIT');
  b.style.display = lit ? 'none' : 'flex';
  const t = document.getElementById('ignitionText');
  const c = document.getElementById('ignitionCta');
  if (t) t.textContent = uiT('skills.ignition_banner');
  if (c) c.textContent = uiT('skills.ignition_cta');
}

function ignitionOpen() {
  skFocus = 'core.brain';
  skExpanded.add('core.brain');
  openDrawer('skills', document.querySelector('.node-card[data-node="skills"]'));
}

function skStateClass(st) {
  if (st === 'LIT') return 'ok';
  if (st === 'CONFIGURED') return 'blue';
  if (st === 'DEGRADED' || st === 'BLOCKED') return 'warn';
  return 'dim';
}

function skResultHtml(id) {
  const r = skResults[id];
  if (!r) return '';
  if (r.running) return `<div class="sk-res">${esc(tx('sk_running'))}</div>`;
  if (r.kind === 'save') {
    return `<div class="sk-res"><span class="${r.ok ? 'okc' : 'errc'}">${r.ok ? '✓' : '⚠'} ${esc(r.message)}</span></div>`;
  }
  const rows = (r.steps || []).map(s =>
    `<div><span class="${s.ok ? 'okc' : 'errc'}">${s.ok ? '✓' : '✗'}</span> ${esc(s.name)} <span class="mono" style="color:var(--pri)">${Number(s.ms || 0)} ms</span> <span style="opacity:.7">${esc(s.detail || '')}</span></div>`
  ).join('');
  const head = `<div><span class="${r.ok ? 'okc' : 'errc'}">${r.ok ? '✓' : '⚠'} ${esc(r.message || '')}</span> · ${esc(tx('sk_total'))} <span class="mono">${Number(r.latency_ms || 0)} ms</span></div>`;
  return `<div class="sk-res">${head}${rows}</div>`;
}

function skillCardHtml(s) {
  const open = skExpanded.has(s.id);
  const sid = esc(s.id);
  const stLabel = s.state_label || uiT('skills.state_' + String(s.state || '').toLowerCase());
  let body = '';
  if (open) {
    const dep = (s.state === 'BLOCKED' && (s.depends_on || []).length)
      ? `<div class="d-desc" style="color:var(--warn)">${esc(tx('sk_dep'))}: ${esc((s.depends_on || []).join(', '))}</div>` : '';
    const guide = (s.guide_steps || []).length
      ? `<div class="sk-lbl">${esc(tx('sk_guide'))}</div><ol class="sk-guide">${(s.guide_steps || []).map(g => `<li>${esc(g)}</li>`).join('')}</ol>` : '';
    const fields = (s.fields || []).map(f =>
      `<label class="sk-lbl">${esc(f.label)}${f.required ? ' *' : ''}</label>` +
      `<input class="sk-inp" type="${f.secret ? 'password' : 'text'}" data-skill="${sid}" data-key="${esc(f.key)}" value="${esc(f.value_masked ?? f.value ?? '')}" placeholder="${esc(f.placeholder || '')}" autocomplete="off" onfocus="if(this.value.indexOf('****')>=0)this.select()"/>`
    ).join('');
    const saveBtn = (s.fields || []).length ? `<button class="sk-btn" onclick="saveSkill('${sid}')">${esc(uiT('skills.save_btn'))}</button>` : '';
    body = `<div class="sk-body">${dep}${guide}${fields}` +
      `<div class="sk-actions">${saveBtn}<button class="sk-btn pri" onclick="probeSkill('${sid}')">${esc(uiT('skills.verify_btn'))}</button></div>` +
      `<div id="skRes_${sid}">${skResultHtml(s.id)}</div></div>`;
  }
  return `<div class="sk-card ${s.state === 'LIT' ? 'lit' : ''} ${skFocus === s.id ? 'focus' : ''}" id="skCard_${sid}">` +
    `<div class="sk-head" onclick="toggleSkill('${sid}')"><div><div class="sk-name">${esc(s.title)}</div><div class="sk-sub">${esc(s.summary || s.subtitle)}</div></div>` +
    `<span class="tag ${skStateClass(s.state)}">${esc(stLabel)}</span></div>${body}</div>`;
}

function renderSkillsDrawer() {
  const sm = DATA.skillMatrix || [];
  const keepScroll = drawerBody.scrollTop;
  drawerTitle.textContent = uiT('skills.drawer_title');
  drawerSub.textContent = `${uiT('skills.drawer_sub')} · ${skillsLitCount()}/${sm.length}`;
  if (!sm.length) { drawerBody.innerHTML = `<div class="d-desc">${esc(tx('sk_empty'))}</div>`; return; }
  drawerBody.innerHTML = [0, 1, 2].map(t =>
    `<div class="sec-title">${esc(uiT('skills.tier' + t))}</div>` + sm.filter(s => Number(s.tier) === t).map(skillCardHtml).join('')
  ).join('');
  if (skFocus) {
    const el = document.getElementById('skCard_' + skFocus);
    if (el) el.scrollIntoView({ block: 'center' });
    skFocus = null;
  } else {
    drawerBody.scrollTop = keepScroll;
  }
}

function toggleSkill(id) {
  if (skExpanded.has(id)) skExpanded.delete(id); else skExpanded.add(id);
  renderSkillsDrawer();
}

function applySkillList(list) {
  if (!Array.isArray(list)) return;
  DATA.skillMatrix = list;
  BUNDLES[CUR_LANG] = { ...(BUNDLES[CUR_LANG] || {}), skillMatrix: list, archGraph: DATA.archGraph };
  updateSkillsNode();
  updateIgnition();
  if (activeDrawerKind === 'skills') renderSkillsDrawer();
}

async function refreshSkills() {
  if (!isLive()) return;
  try {
    const { ok, data } = await apiCall(`/api/skills/list?lang=${encodeURIComponent(CUR_LANG)}`);
    if (ok && Array.isArray(data.skills)) applySkillList(data.skills);
  } catch (_) {}
}

function collectSkillValues(id) {
  const vals = {};
  document.querySelectorAll('.sk-inp').forEach(el => { if (el.dataset.skill === id) vals[el.dataset.key] = el.value; });
  return vals;
}

function setSkResult(id, res) {
  skResults[id] = res;
  const box = document.getElementById('skRes_' + id);
  if (box) box.innerHTML = skResultHtml(id);
}

async function saveSkill(id) {
  await ensureUnlockedThen(async () => {
    setSkResult(id, { running: true });
    try {
      const { ok, data } = await apiCall('/api/skills/save', 'POST', { skill_id: id, values: collectSkillValues(id), lang: CUR_LANG });
      skResults[id] = { kind: 'save', ok, message: ok ? tx('sk_saved') : (data.error || '') };
      if (Array.isArray(data.skills)) applySkillList(data.skills); else setSkResult(id, skResults[id]);
    } catch (err) {
      setSkResult(id, { kind: 'save', ok: false, message: String((err && err.message) || err) });
    }
  });
}

async function probeSkill(id) {
  await ensureUnlockedThen(async () => {
    setSkResult(id, { running: true });
    try {
      const { data } = await apiCall('/api/skills/probe', 'POST', { skill_id: id, values: collectSkillValues(id), lang: CUR_LANG });
      skResults[id] = { kind: 'probe', ok: Boolean(data.ok), message: data.message || data.error || '', steps: data.steps || [], latency_ms: data.latency_ms || 0, state: data.state };
      if (Array.isArray(data.skills)) applySkillList(data.skills); else setSkResult(id, skResults[id]);
    } catch (err) {
      setSkResult(id, { kind: 'probe', ok: false, message: String((err && err.message) || err), steps: [] });
    }
  });
}

/* ---------------- 实时架构蓝图（纯矢量 SVG） ---------------- */
const ARCH = { W: 560, PAD: 18, HEAD: 58, CH: 52, ROWH: 25, CGAP: 12, COLGAP: 170, ROWGAP: 70 };
ARCH.CARDW = ARCH.W - ARCH.PAD * 2;
let archGraphCur = null;
let archExpandedCards = null;
let archView = { x: 20, y: 20, k: 0.6 };
let archLayoutCache = null;
let archSelChild = null;
let archDragMoved = false;
const archMaskEl = document.getElementById('archMask');
const archVp = document.getElementById('archViewport');
const archSceneEl = document.getElementById('archScene');
const archInspector = document.getElementById('archInspectorBar');

function archClip(s, n) { s = String(s ?? ''); return s.length > n ? s.slice(0, n - 1) + '…' : s; }
function archAllCards(g) { const out = []; ((g && g.layers) || []).forEach(l => (l.cards || []).forEach(c => out.push(c))); return out; }
function archEnsureExpanded(g) {
  if (archExpandedCards === null) archExpandedCards = new Set(archAllCards(g).filter(c => c.default_expanded).map(c => c.id));
}
function archCardH(c) { return ARCH.CH + (archExpandedCards.has(c.id) && (c.children || []).length ? c.children.length * ARCH.ROWH + 12 : 0); }
function archStatusColor(st) {
  return ({ ok: '#34d399', warn: '#fbbf24', dormant: '#64748b', info: '#7dd3fc' })[st] || '#64748b';
}

function archComputeLayout(g) {
  const layers = [...g.layers].sort((a, b) => a.order - b.order);
  const heights = layers.map(l => ARCH.HEAD + l.cards.reduce((s, c) => s + archCardH(c) + ARCH.CGAP, 0) + ARCH.PAD - ARCH.CGAP);
  const rows = Math.ceil(layers.length / 2);
  const rowTop = [], rowH = [];
  let y = 0;
  for (let r = 0; r < rows; r++) {
    const h = Math.max(heights[r * 2] || 0, heights[r * 2 + 1] || 0);
    rowTop.push(y); rowH.push(h); y += h + ARCH.ROWGAP;
  }
  const P = { layers: {}, cards: {}, width: 2 * ARCH.W + ARCH.COLGAP, height: Math.max(1, y - ARCH.ROWGAP) };
  layers.forEach((l, i) => {
    const col = i % 2, row = Math.floor(i / 2);
    const lx = col * (ARCH.W + ARCH.COLGAP);
    P.layers[l.id] = { x: lx, y: rowTop[row], w: ARCH.W, h: rowH[row], col, row, layer: l };
    let cy = rowTop[row] + ARCH.HEAD;
    l.cards.forEach(c => {
      const h = archCardH(c);
      P.cards[c.id] = { x: lx + ARCH.PAD, y: cy, w: ARCH.CARDW, h, col, card: c, layer: l };
      cy += h + ARCH.CGAP;
    });
  });
  return P;
}

function archComputeEdges(g, P) {
  const ports = {};
  const prep = [];
  (g.edges || []).forEach(e => {
    const a = P.cards[e.from], b = P.cards[e.to];
    if (!a || !b) return;
    let sa, sb, loop = false;
    if (a.col === b.col) { sa = sb = (a.col === 0 ? 'R' : 'L'); loop = true; }
    else { sa = a.col < b.col ? 'R' : 'L'; sb = sa === 'R' ? 'L' : 'R'; }
    const ka = e.from + ':' + sa, kb = e.to + ':' + sb;
    (ports[ka] = ports[ka] || []).push(e.id);
    (ports[kb] = ports[kb] || []).push(e.id);
    prep.push({ e, a, b, sa, sb, loop, ka, kb });
  });
  const portY = (card, key, id) => {
    const arr = ports[key];
    return card.y + ARCH.CH / 2 + (arr.indexOf(id) - (arr.length - 1) / 2) * 9;
  };
  const loopCount = [0, 0];
  return prep.map(p => {
    const x1 = p.sa === 'R' ? p.a.x + p.a.w : p.a.x;
    const x2 = p.sb === 'R' ? p.b.x + p.b.w : p.b.x;
    const y1 = portY(p.a, p.ka, p.e.id), y2 = portY(p.b, p.kb, p.e.id);
    let c1x, c2x;
    if (p.loop) {
      const out = p.sa === 'R' ? 1 : -1;
      const bulge = 48 + 20 * (loopCount[p.a.col]++);
      c1x = x1 + out * bulge; c2x = x2 + out * bulge;
    } else {
      const dir = x2 >= x1 ? 1 : -1;
      const k = Math.max(70, Math.abs(x2 - x1) * 0.45);
      c1x = x1 + dir * k; c2x = x2 - dir * k;
    }
    return {
      id: p.e.id, style: p.e.style, label: p.e.label || '',
      d: `M${x1.toFixed(1)},${y1.toFixed(1)} C${c1x.toFixed(1)},${y1.toFixed(1)} ${c2x.toFixed(1)},${y2.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)}`,
      mx: (x1 + 3 * c1x + 3 * c2x + x2) / 8, my: (y1 + 3 * y1 + 3 * y2 + y2) / 8
    };
  });
}

function renderArch() {
  const g = archGraphCur;
  const layersG = document.getElementById('archLayersGroup');
  const edgesG = document.getElementById('archEdgesGroup');
  const cardsG = document.getElementById('archCardsGroup');
  if (!g || !(g.layers || []).length) {
    layersG.innerHTML = ''; edgesG.innerHTML = ''; cardsG.innerHTML = '';
    archInspector.textContent = tx('arch_empty');
    return;
  }
  archEnsureExpanded(g);
  const P = archComputeLayout(g);
  archLayoutCache = P;

  let lh = '';
  Object.values(P.layers).forEach(L => {
    const acc = L.layer.accent || '#38bdf8';
    lh += `<rect x="${L.x}" y="${L.y}" width="${L.w}" height="${L.h}" rx="16" fill="${esc(acc)}" fill-opacity="0.06" stroke="${esc(acc)}" stroke-opacity="0.42" stroke-width="1.2"/>`;
    lh += `<text class="arch-t-layer" x="${L.x + 20}" y="${L.y + 27}" fill="${esc(acc)}">${esc(L.layer.title)}</text>`;
    lh += `<text class="arch-t-sub" x="${L.x + 20}" y="${L.y + 45}">${esc(archClip(L.layer.subtitle, 70))}</text>`;
    lh += `<text class="arch-t-badge" x="${L.x + L.w - 20}" y="${L.y + 27}" fill="${esc(acc)}">${esc(L.layer.badge)}</text>`;
  });
  layersG.innerHTML = lh;

  const edges = archComputeEdges(g, P);
  let eh = '';
  edges.forEach(e => {
    const dashed = e.style === 'dashed';
    const col = dashed ? '#fbbf24' : '#7dd3fc';
    eh += `<path class="arch-edge ${dashed ? 'dashed' : 'solid'}" d="${e.d}" stroke="${col}" marker-end="url(#${dashed ? 'archArrowDashed' : 'archArrowSolid'})"/>`;
    if (e.label) {
      const w = Math.max(34, e.label.length * 6.6 + 16);
      eh += `<rect x="${(e.mx - w / 2).toFixed(1)}" y="${(e.my - 9).toFixed(1)}" width="${w.toFixed(1)}" height="18" rx="9" fill="rgba(6,15,30,0.92)" stroke="${col}" stroke-opacity="0.5"/>`;
      eh += `<text class="arch-edge-label" x="${e.mx.toFixed(1)}" y="${(e.my + 3.6).toFixed(1)}">${esc(e.label)}</text>`;
    }
  });
  edgesG.innerHTML = eh;

  let ch = '';
  Object.values(P.cards).forEach(Cd => {
    const c = Cd.card;
    const open = archExpandedCards.has(c.id);
    const kids = c.children || [];
    ch += `<g class="arch-card" data-card-id="${esc(c.id)}">`;
    ch += `<rect class="arch-card-rect" x="${Cd.x}" y="${Cd.y}" width="${Cd.w}" height="${Cd.h}" rx="12"/>`;
    ch += `<circle cx="${Cd.x + 18}" cy="${Cd.y + 25}" r="5" fill="${archStatusColor(c.status)}" filter="url(#archGlow)"/>`;
    ch += `<text class="arch-t-title" x="${Cd.x + 34}" y="${Cd.y + 22}">${esc(archClip(c.title, 34))}</text>`;
    ch += `<text class="arch-t-sub" x="${Cd.x + 34}" y="${Cd.y + 40}">${esc(archClip(c.subtitle, 62))}</text>`;
    ch += `<text class="arch-t-badge" x="${Cd.x + Cd.w - 54}" y="${Cd.y + 22}">${esc(archClip(c.badge, 20))}</text>`;
    if (kids.length) {
      ch += `<text class="arch-t-badge" style="fill:#7ea0c4;font-weight:400" x="${Cd.x + Cd.w - 54}" y="${Cd.y + 40}">${esc(tx('arch_items', { n: kids.length }))}</text>`;
      ch += `<rect class="arch-hit" data-card-toggle="${esc(c.id)}" x="${Cd.x}" y="${Cd.y}" width="${Cd.w}" height="${ARCH.CH}" rx="12"/>`;
      ch += `<g class="arch-toggle" data-card-toggle="${esc(c.id)}"><rect x="${Cd.x + Cd.w - 40}" y="${Cd.y + 13}" width="26" height="24" rx="7"/><text x="${Cd.x + Cd.w - 27}" y="${Cd.y + 30}">${open ? '−' : '+'}</text></g>`;
    }
    if (open) {
      kids.forEach((k, i) => {
        const ry = Cd.y + ARCH.CH + 6 + i * ARCH.ROWH;
        const sel = archSelChild === k.id;
        ch += `<rect class="arch-child-hit ${sel ? 'sel' : ''}" data-child="${esc(k.id)}" x="${Cd.x + 8}" y="${ry}" width="${Cd.w - 16}" height="${ARCH.ROWH - 3}" rx="6"/>`;
        ch += `<g class="arch-child"><circle cx="${Cd.x + 22}" cy="${ry + 11}" r="3.4" fill="${archStatusColor(k.status)}" pointer-events="none"/>`;
        ch += `<text class="arch-t-child" x="${Cd.x + 34}" y="${ry + 15}">${esc(archClip(k.label, 46))}</text>`;
        ch += `<text class="arch-t-badge" style="font-weight:400" x="${Cd.x + Cd.w - 18}" y="${ry + 15}">${esc(archClip(k.badge, 22))}</text></g>`;
      });
    }
    ch += `</g>`;
  });
  cardsG.innerHTML = ch;

  const st = g.stats || {};
  const stats = document.getElementById('archStats');
  if (stats) stats.textContent = tx('arch_stats', { l: g.layers.length, c: st.components ?? 0, sl: st.skills_lit ?? 0, st: st.skills_total ?? 0 });
  renderArchInspector();
}

function archFindChild(id) {
  for (const c of archAllCards(archGraphCur)) {
    for (const k of (c.children || [])) if (k.id === id) return { card: c, child: k };
  }
  return null;
}

function renderArchInspector() {
  const hit = archSelChild ? archFindChild(archSelChild) : null;
  if (!hit) { archInspector.textContent = uiT('arch.inspector_hint'); return; }
  const k = hit.child;
  archInspector.innerHTML =
    `<b>${esc(k.label)}</b> · ${esc(tx('arch_kind'))} <span class="mono">${esc(k.kind)}</span> · ${esc(tx('arch_status'))} <span class="mono">${esc(k.status)}</span> · <span class="mono">${esc(k.badge)}</span><br/>` +
    `${esc(tx('arch_path'))}: <span class="mono">${esc(k.path || hit.card.title)}</span> — ${esc(k.detail || '')}`;
}

function applyArchView() {
  archSceneEl.setAttribute('transform', `translate(${archView.x.toFixed(1)},${archView.y.toFixed(1)}) scale(${archView.k.toFixed(4)})`);
}

function archFitView() {
  const P = archLayoutCache;
  if (!P) return;
  const vw = archVp.clientWidth, vh = archVp.clientHeight;
  if (!vw || !vh) return;
  const pad = 36;
  const k = Math.max(0.12, Math.min((vw - pad * 2) / P.width, (vh - pad * 2) / P.height, 1.1));
  archView = { k, x: (vw - P.width * k) / 2, y: Math.max(pad / 2, (vh - P.height * k) / 2) };
  applyArchView();
}

function toggleArchCard(id) {
  if (archExpandedCards.has(id)) archExpandedCards.delete(id); else archExpandedCards.add(id);
  renderArch();
}
function archExpandAll() { archExpandedCards = new Set(archAllCards(archGraphCur).map(c => c.id)); renderArch(); }
function archCollapseAll() { archExpandedCards = new Set(); renderArch(); }

async function fetchArchGraph() {
  if (!isLive()) return false;
  try {
    const { ok, data } = await apiCall(`/api/architecture?lang=${encodeURIComponent(CUR_LANG)}`);
    if (ok && data.graph) {
      DATA.archGraph = data.graph;
      BUNDLES[CUR_LANG] = { ...(BUNDLES[CUR_LANG] || {}), archGraph: data.graph, skillMatrix: DATA.skillMatrix };
      archGraphCur = data.graph;
      return true;
    }
  } catch (_) {}
  return false;
}

async function reloadArchGraph() {
  archInspector.textContent = tx('arch_loading');
  if (!(await fetchArchGraph())) { adoptLangBundle(); archGraphCur = DATA.archGraph; }
  renderArch();
}

async function openArchModal() {
  closeDrawer();
  archMaskEl.classList.add('open');
  archSelChild = null;
  archGraphCur = DATA.archGraph;
  renderArch();
  archFitView();
  if (isLive()) {
    archInspector.textContent = tx('arch_loading');
    await fetchArchGraph();
    renderArch();
    archFitView();
  }
}
function closeArchModal() { archMaskEl.classList.remove('open'); }

document.getElementById('archSvg').addEventListener('click', (ev) => {
  if (archDragMoved) return;
  const tgl = ev.target.closest('[data-card-toggle]');
  if (tgl) { toggleArchCard(tgl.getAttribute('data-card-toggle')); return; }
  const kid = ev.target.closest('[data-child]');
  if (kid) { archSelChild = kid.getAttribute('data-child'); renderArch(); }
});

archVp.addEventListener('wheel', (ev) => {
  ev.preventDefault();
  const r = archVp.getBoundingClientRect();
  const mx = ev.clientX - r.left, my = ev.clientY - r.top;
  const nk = Math.min(2.6, Math.max(0.12, archView.k * Math.exp(-ev.deltaY * 0.0012)));
  archView.x = mx - (mx - archView.x) * (nk / archView.k);
  archView.y = my - (my - archView.y) * (nk / archView.k);
  archView.k = nk;
  applyArchView();
}, { passive: false });

(function bindArchPan() {
  let drag = null;
  archVp.addEventListener('mousedown', (ev) => {
    if (ev.button !== 0) return;
    drag = { sx: ev.clientX, sy: ev.clientY, ox: archView.x, oy: archView.y };
    archDragMoved = false;
  });
  window.addEventListener('mousemove', (ev) => {
    if (!drag) return;
    const dx = ev.clientX - drag.sx, dy = ev.clientY - drag.sy;
    if (Math.abs(dx) + Math.abs(dy) > 4) { archDragMoved = true; archVp.classList.add('drag'); }
    if (archDragMoved) { archView.x = drag.ox + dx; archView.y = drag.oy + dy; applyArchView(); }
  });
  window.addEventListener('mouseup', () => {
    if (!drag) return;
    drag = null;
    archVp.classList.remove('drag');
    setTimeout(() => { archDragMoved = false; }, 0);
  });
})();

window.addEventListener('resize', () => { if (archMaskEl.classList.contains('open')) archFitView(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && archMaskEl.classList.contains('open')) closeArchModal(); });

adoptLangBundle();
applyLang();
if (isLive()) { refreshSkills(); }
"""


def _worker_path(*parts: str) -> Path:
    """工坊目录由 `core.settings.get_worker_root` 解析；未配置时返回一个必不存在的占位路径。"""
    root = get_worker_root(env_file=ENV_FILE)
    base = Path(root) if root else ROOT_DIR / ".worker_root_unset"
    return base.joinpath(*parts)


def build_cockpit_html(*, live_server: bool = False, lang: str | None = None) -> str:
    """扫描当前仓库真实生效配置、通道状态、记忆文件与工坊数值统计，生成 3D 星核架构总览 HTML。"""
    eff_lang = normalize_lang(lang) if lang else get_lang()
    ui_strings = _load_ui_strings()
    ui_cur = ui_strings.get(eff_lang, {})

    def U(path: str) -> str:
        return html.escape(_ui_text(ui_cur, path) or _ui_text(ui_strings.get("zh-CN", {}), path))

    is_en = eff_lang == "en"
    env_map = load_dotenv()
    slots_overview = resolve_effective_slots_summary(env_path=ENV_FILE)
    mem_tree_snapshot = _read_safe_memory_tree_snapshot()
    today_highlights = _parse_today_highlights(get_dashboard_dir() / "TODAY.md")

    w_stats = _read_worker_numeric_stats(env_map)
    butler_spend = _read_ledger_month_spend_ro(BUTLER_LEDGER_DB)
    worker_spend = _read_ledger_month_spend_ro(_worker_path("state", "worker.db"))

    butler_oai_cap = _parse_safe_float(env_map.get("OPENAI_MONTHLY_BUDGET_USD"), 12.0)
    butler_gem_cap = _parse_safe_float(env_map.get("GEMINI_MONTHLY_BUDGET_USD"), 28.0)
    worker_oai_cap = 28.0
    worker_gem_cap = 10.0
    env_worker_path = _worker_path("secrets", ".env.worker")
    if env_worker_path.is_file():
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

    cloud_host = (get_cloud_host(env_file=ENV_FILE) or "").strip()
    cloud_port = str(get_cloud_port(env_file=ENV_FILE))
    has_cloud = bool(cloud_host)
    hud_alive = _probe_local_port(int(env_map.get("JARVIS_IPC_PORT", "47291") or "47291"))
    mobile_gw_alive = _probe_local_port(int(env_map.get("JARVIS_MOBILE_PORT", "47292") or "47292"))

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

    l1_lines = _line_count(get_dashboard_dir() / "TODAY.md")
    l2a_lines = (
        _line_count(get_memory_dir() / "profile.md")
        + _line_count(get_memory_dir() / "rules.md")
        + _line_count(get_memory_dir() / "persona_model.md")
    )
    idx_lines = _line_count(get_vault_dir() / "INDEX.md")
    cold_total = l1_lines + l2a_lines + idx_lines

    vault_dir = get_vault_dir()
    vault_files = sorted(p for p in vault_dir.glob("*.md") if p.name.upper() != "INDEX.MD") if vault_dir.exists() else []
    vault_stats = [{"name": p.name, "lines": _line_count(p)} for p in vault_files]

    inbox_p = get_memory_dir() / "inbox.md"
    inbox_pending = (
        sum(1 for ln in inbox_p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip().startswith("- [Dream待审→"))
        if inbox_p.exists()
        else 0
    )

    today_bb = get_blackbox_dir() / f"{datetime.now().strftime('%Y-%m-%d')}.md"
    today_events = (
        sum(1 for ln in today_bb.read_text(encoding="utf-8", errors="replace").splitlines() if ln.startswith("## "))
        if today_bb.exists()
        else 0
    )

    skills = _discover_skills()
    modules = _discover_script_modules()

    channel_states = [
        ("桌面悬浮窗 HUD", hud_alive or True, "app/jarvis_hud.py · 桌面快捷唤醒、全屏静音检测与截屏上下文输入"),
        ("企业微信主通道", has_wecom, "个人微信直达 · 日常对话、文件传输与 08:30 晨报推送"),
        ("企业微信工坊通道", has_wecom2, "独立 AgentID 通道，与主管家会话隔离"),
        ("iPhone 快捷指令", mobile_gw_alive or has_cloud, f"本机 :47292 / 云端 {cloud_host or '未配'}:{cloud_port} · 长耗时任务自动转微信回复"),
        ("飞书文档通道", has_feishu, "scripts/feishu_hub.py · 云文档创建、云盘归档与消息发送"),
        ("双邮箱巡检", has_mail or has_gmail, f"163({'已配' if has_mail else '未配'}) + Gmail({'已配' if has_gmail else '未配'}) · 邮件摘要与定时巡检"),
    ]
    online_channels = sum(1 for _, on, _ in channel_states if on)
    total_channels = len(channel_states)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cloud_display = cloud_host if cloud_host else "本机直连"

    # 提取当前真实生效主力模型短标签供外层节点卡片直接展示
    slot_map = {s["slot"]: s for s in slots_overview["slots"]}
    summary_targets = [slot_map.get(key, {}).get("primary") or {} for key in ("fast", "workload")]
    router_node_summary = "Unbound · Click to connect" if is_en else "待点火 · 未绑定模型"
    if slots_overview.get("any_provider_connected") and all(t.get("short_tag") for t in summary_targets):
        router_node_summary = " · ".join(
            ("Disconnected" if is_en else "未连接") if t.get("unconnected") else t["short_tag"]
            for t in summary_targets
        ) + (" · 6 slots" if is_en else " · 6 档")

    open_todos_count = sum(1 for td in today_highlights["todos"] if not td.get("done"))
    cold_ok = cold_total <= 245

    alt_lang = "en" if eff_lang == "zh-CN" else "zh-CN"
    cur_bundle = _lang_bundle(eff_lang)
    cockpit_payload = {
        "liveServer": bool(live_server),
        "lang": eff_lang,
        "uiStrings": ui_strings,
        "skillMatrix": cur_bundle["skillMatrix"],
        "archGraph": cur_bundle["archGraph"],
        "altBundle": _lang_bundle(alt_lang),
        "scannedAt": now_str,
        "overview": slots_overview,
        "today": today_highlights,
        "memoryTree": mem_tree_snapshot,
        "memoryStats": {"total": cold_total, "cap": 245, "l1": l1_lines, "l2a": l2a_lines, "idx": idx_lines},
        "vault": vault_stats,
        "inboxPending": inbox_pending,
        "todayEvents": today_events,
        "channels": [{"name": n, "on": on, "detail": d} for n, on, d in channel_states],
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
            "host": cloud_display,
            "port": cloud_port,
            "mobilePort": 47292,
            "mobileAlive": mobile_gw_alive,
            "hasDeepSeek": has_ds,
            "domesticModel": env_map.get("DOMESTIC_MODEL", "deepseek-chat"),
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
        "modules": [{"name": m, "desc": d} for m, d in modules],
    }
    payload_json = json.dumps(_sanitize_payload(cockpit_payload), ensure_ascii=False).replace("</", "<\\/")

    page = f"""<!DOCTYPE html>
<html lang="{eff_lang}">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>J.A.R.V.I.S.</title>
<style>
  :root {{
    --bg: #040914;
    --bg-deep: #071122;
    --glass: rgba(10, 22, 42, 0.72);
    --glass-hi: rgba(16, 36, 66, 0.86);
    --bd: rgba(125, 211, 252, 0.18);
    --bd-hi: rgba(125, 211, 252, 0.56);
    --pri: #7dd3fc;
    --acc: #38bdf8;
    --cyan: #e0f2fe;
    --ok: #34d399;
    --warn: #fbbf24;
    --violet: #a78bfa;
    --fg: #f0f7ff;
    --mut: #7ea0c4;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%; height: 100%; overflow: hidden;
    background: radial-gradient(circle at 50% 48%, #0d213d 0%, #061020 52%, var(--bg) 100%);
    color: var(--fg);
    font-family: "Microsoft YaHei UI", "Segoe UI", system-ui, sans-serif;
    user-select: none;
  }}
  .mono {{ font-family: "Cascadia Mono", Consolas, monospace; }}

  /* === 顶部状态条 === */
  .topbar {{
    position: relative; z-index: 10;
    height: 58px; padding: 0 24px;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    border-bottom: 1px solid rgba(125, 211, 252, 0.12);
    background: linear-gradient(180deg, rgba(6, 14, 28, 0.92), rgba(6, 14, 28, 0.45));
    backdrop-filter: blur(12px);
  }}
  .brand {{ display: flex; align-items: center; gap: 12px; min-width: 0; }}
  .pulse-dot {{
    width: 9px; height: 9px; border-radius: 50%;
    background: var(--ok);
    box-shadow: 0 0 12px var(--ok), 0 0 24px rgba(52, 211, 153, 0.45);
    animation: beat 2.6s ease-in-out infinite;
  }}
  @keyframes beat {{ 0%,100% {{ transform: scale(1); opacity: 1; }} 50% {{ transform: scale(1.22); opacity: 0.72; }} }}
  .brand-title {{
    font-size: 15px; font-weight: 700; letter-spacing: 2px; color: var(--cyan);
    cursor: default; user-select: none;
  }}
  .brand-time {{ font-size: 11.5px; color: var(--mut); white-space: nowrap; }}

  .kpi-strip {{ display: flex; align-items: center; gap: 9px; flex-wrap: nowrap; }}
  .kpi-pill {{
    display: flex; align-items: center; gap: 8px;
    padding: 6px 13px; border-radius: 999px;
    background: rgba(12, 26, 48, 0.78);
    border: 1px solid var(--bd);
    cursor: pointer; transition: border-color .2s, background .2s, transform .2s;
  }}
  .kpi-pill:hover {{ border-color: var(--bd-hi); background: rgba(20, 44, 78, 0.88); transform: translateY(-1px); }}
  .kpi-label {{ font-size: 11.5px; color: var(--mut); }}
  .kpi-val {{ font-size: 12px; font-weight: 700; color: var(--pri); }}
  .kpi-val.ok {{ color: var(--ok); }}
  .kpi-val.warn {{ color: var(--warn); }}

  /* === 主舞台：居中 3D 粒子星核 + 5 大架构节点 === */
  .stage {{
    position: relative;
    width: 100%; height: calc(100vh - 58px);
    overflow: hidden;
  }}
  #coreCanvas {{
    position: absolute; inset: 0;
    width: 100%; height: 100%;
    display: block; z-index: 1;
  }}
  #linkCanvas {{
    position: absolute; inset: 0;
    width: 100%; height: 100%;
    display: block; z-index: 2; pointer-events: none;
  }}

  /* 中央星核热区（点击查阅全仓工具、技能与代码模块） */
  .core-hotspot {{
    position: absolute; left: 50%; top: 50%;
    width: 240px; height: 240px; transform: translate(-50%, -50%);
    border-radius: 50%; z-index: 4; cursor: pointer;
    display: flex; flex-direction: column; align-items: center; justify-content: flex-end;
    padding-bottom: 18px;
  }}
  .core-caption {{
    font-size: 11px; letter-spacing: 1.4px; color: rgba(224, 242, 254, 0.68);
    padding: 3px 10px; border-radius: 99px;
    background: rgba(6, 15, 30, 0.55); border: 1px solid rgba(125, 211, 252, 0.16);
    opacity: 0; transition: opacity .25s; white-space: nowrap;
  }}
  .core-hotspot:hover .core-caption {{ opacity: 1; }}

  /* 五大环形架构节点卡片 */
  .node-card {{
    position: absolute; z-index: 5;
    width: 242px; padding: 14px 16px;
    border-radius: 16px;
    background: var(--glass);
    border: 1px solid var(--bd);
    backdrop-filter: blur(16px);
    box-shadow: 0 12px 32px rgba(2, 6, 18, 0.55), inset 0 1px 0 rgba(224, 242, 254, 0.08);
    cursor: pointer;
    transition: border-color .22s, background .22s, transform .22s, box-shadow .22s;
  }}
  .node-card:hover, .node-card.active {{
    border-color: var(--bd-hi);
    background: var(--glass-hi);
    transform: translateY(-3px);
    box-shadow: 0 16px 38px rgba(14, 116, 180, 0.28), inset 0 1px 0 rgba(224, 242, 254, 0.18);
  }}
  .node-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }}
  .node-title-wrap {{ display: flex; align-items: center; gap: 9px; }}
  .node-ico {{
    width: 28px; height: 28px; border-radius: 9px;
    display: grid; place-items: center;
    background: rgba(56, 189, 248, 0.12);
    border: 1px solid rgba(125, 211, 252, 0.25);
    color: var(--pri); flex-shrink: 0;
  }}
  .node-title {{ font-size: 14px; font-weight: 700; color: var(--fg); letter-spacing: 0.4px; }}
  .status-led {{
    width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0;
    background: var(--ok); box-shadow: 0 0 10px var(--ok);
  }}
  .status-led.warn {{ background: var(--warn); box-shadow: 0 0 10px var(--warn); }}
  .node-metric {{ font-size: 12.5px; color: var(--pri); font-weight: 600; letter-spacing: 0.2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}

  /* 五节点环形坐标 */
  .pos-entries {{ left: 4.5%; top: 13%; }}
  .pos-router  {{ right: 4.5%; top: 13%; }}
  .pos-cloud   {{ left: 4.5%; bottom: 9%; }}
  .pos-memory  {{ right: 3.5%; top: 47%; }}
  .pos-worker  {{ right: 4.5%; bottom: 9%; }}

  .stage-hint {{
    position: absolute; left: 50%; bottom: 10px; transform: translateX(-50%);
    z-index: 3; font-size: 11px; color: rgba(126, 160, 196, 0.58);
    letter-spacing: 0.8px; pointer-events: none;
  }}

  /* === 右侧毛玻璃架构详情抽屉 === */
  .drawer-mask {{
    position: fixed; inset: 0; z-index: 30;
    background: rgba(3, 8, 18, 0.48);
    backdrop-filter: blur(4px);
    opacity: 0; pointer-events: none; transition: opacity .24s ease;
  }}
  .drawer-mask.open {{ opacity: 1; pointer-events: auto; }}
  .drawer {{
    position: fixed; top: 14px; right: 14px; bottom: 14px;
    width: min(580px, calc(100vw - 28px)); z-index: 35;
    border-radius: 18px;
    background: rgba(8, 19, 36, 0.88);
    border: 1px solid rgba(125, 211, 252, 0.30);
    backdrop-filter: blur(22px);
    box-shadow: -16px 0 48px rgba(0, 0, 0, 0.65);
    display: flex; flex-direction: column;
    transform: translateX(calc(100% + 28px));
    transition: transform .26s cubic-bezier(0.22, 1, 0.36, 1);
    user-select: text;
  }}
  .drawer.open {{ transform: translateX(0); }}
  .drawer-hd {{
    padding: 18px 22px 14px;
    border-bottom: 1px solid rgba(125, 211, 252, 0.14);
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
  }}
  .drawer-title {{ font-size: 16px; font-weight: 700; color: var(--cyan); }}
  .drawer-sub {{ font-size: 12px; color: var(--mut); margin-top: 3px; }}
  .drawer-close {{
    width: 30px; height: 30px; border-radius: 99px;
    background: rgba(18, 38, 66, 0.8); border: 1px solid var(--bd);
    color: var(--mut); font-size: 16px; cursor: pointer;
    display: grid; place-items: center; transition: .18s;
  }}
  .drawer-close:hover {{ color: #fff; border-color: var(--bd-hi); background: rgba(30, 62, 104, 0.9); }}
  .drawer-bd {{ padding: 16px 22px 22px; overflow-y: auto; flex: 1; }}
  .drawer-bd::-webkit-scrollbar {{ width: 6px; }}
  .drawer-bd::-webkit-scrollbar-thumb {{ background: rgba(125, 211, 252, 0.25); border-radius: 99px; }}

  .sec-title {{
    font-size: 11.5px; font-weight: 700; letter-spacing: 1px; color: var(--pri);
    margin: 14px 0 8px; text-transform: uppercase;
  }}
  .sec-title:first-child {{ margin-top: 0; }}
  .d-card {{
    background: rgba(12, 27, 50, 0.72);
    border: 1px solid rgba(125, 211, 252, 0.16);
    border-radius: 12px; padding: 11px 14px; margin-bottom: 9px;
  }}
  .d-row {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; }}
  .d-name {{ font-size: 13px; font-weight: 600; color: var(--fg); }}
  .d-desc {{ font-size: 12px; color: var(--mut); margin-top: 4px; line-height: 1.5; }}
  .tag {{
    font-family: "Cascadia Mono", Consolas, monospace; font-size: 10.5px;
    padding: 2px 8px; border-radius: 99px; font-weight: 700; flex-shrink: 0;
  }}
  .tag.ok {{ background: rgba(52, 211, 153, 0.14); color: var(--ok); border: 1px solid rgba(52, 211, 153, 0.35); }}
  .tag.warn {{ background: rgba(251, 191, 36, 0.14); color: var(--warn); border: 1px solid rgba(251, 191, 36, 0.35); }}
  .tag.blue {{ background: rgba(56, 189, 248, 0.14); color: var(--pri); border: 1px solid rgba(56, 189, 248, 0.35); }}

  .bar-row {{ display: grid; grid-template-columns: 126px 1fr 76px; align-items: center; gap: 10px; margin: 8px 0; font-size: 12px; }}
  .bar-track {{ height: 7px; border-radius: 99px; background: rgba(5, 12, 24, 0.9); border: 1px solid rgba(125, 211, 252, 0.16); overflow: hidden; }}
  .bar-fill {{ height: 100%; background: linear-gradient(90deg, #0284c7, #7dd3fc); border-radius: 99px; }}
  .bar-fill.warn {{ background: linear-gradient(90deg, #d97706, #fbbf24); }}

  .sim-input {{
    width: 100%; padding: 9px 12px; border-radius: 10px;
    background: rgba(5, 12, 24, 0.9); border: 1px solid var(--bd);
    color: var(--fg); font-size: 12.5px; outline: none; margin-bottom: 8px;
  }}
  .sim-input:focus {{ border-color: var(--acc); }}
  .chip-row {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }}
  .chip-btn {{
    background: rgba(18, 42, 74, 0.85); color: var(--pri);
    border: 1px solid var(--bd); border-radius: 99px;
    padding: 4px 10px; font-size: 11.5px; cursor: pointer;
  }}
  .chip-btn:hover {{ border-color: var(--bd-hi); color: #fff; }}
  .tier-mini {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 8px; }}
  @media (max-width: 560px) {{ .tier-mini {{ grid-template-columns: 1fr; }} }}
  .tier-box {{
    padding: 9px 11px; border-radius: 10px;
    background: rgba(8, 19, 36, 0.85); border: 1px solid rgba(125, 211, 252, 0.14);
  }}
  .tier-box.on {{ border-color: var(--acc); background: rgba(18, 50, 86, 0.92); box-shadow: 0 0 14px rgba(56, 189, 248, 0.22); }}

  .sub-tabs {{ display: flex; gap: 7px; margin-bottom: 10px; }}
  .sub-tab {{
    padding: 5px 12px; border-radius: 99px; font-size: 12px; cursor: pointer;
    background: rgba(12, 27, 50, 0.8); color: var(--mut); border: 1px solid var(--bd);
  }}
  .sub-tab.on {{ background: rgba(22, 58, 96, 0.95); color: #fff; border-color: var(--acc); }}
  .item-row {{ padding: 8px 0; border-bottom: 1px dashed rgba(125, 211, 252, 0.14); }}
  .item-key {{ font-family: "Cascadia Mono", Consolas, monospace; font-size: 12px; color: var(--pri); font-weight: 700; }}
  .item-val {{ font-size: 12px; color: var(--fg); opacity: 0.86; margin-top: 2px; line-height: 1.45; }}

  .metric-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 10px; }}
  .metric-cell {{
    background: rgba(10, 23, 44, 0.86); border: 1px solid rgba(125, 211, 252, 0.15);
    border-radius: 10px; padding: 9px 8px; text-align: center;
  }}
  .metric-num {{ font-size: 16px; font-weight: 700; color: var(--cyan); }}
  .metric-lbl {{ font-size: 11px; color: var(--mut); margin-top: 2px; }}
{_CFG_CENTER_CSS}
{_ARCH_CSS}
{(ROOT_DIR / 'scripts/cockpit_tour.css').read_text(encoding='utf-8')}
</style>
</head>
<body>
  <dialog id="releaseDialog"></dialog>
  <header class="topbar">
    <div class="brand">
      <span class="pulse-dot"></span>
      <span class="brand-title" id="brandTitle">J.A.R.V.I.S.</span>
      <span class="brand-time mono"><span data-ui="topbar.updated_at">{U('topbar.updated_at')}</span> <span id="brandTimeVal">{now_str}</span></span>
    </div>
    <div class="kpi-strip">
      <div class="kpi-pill" onclick="openDrawer('memory')" title="查看今日待办、记忆分层与日常账本">
        <span class="kpi-label" data-ui="topbar.kpi_todos">{U('topbar.kpi_todos')}</span>
        <span class="kpi-val mono {'ok' if open_todos_count == 0 else ''}" id="kpiTodosVal">{open_todos_count if is_en else f"{open_todos_count} 项"}</span>
      </div>
      <div class="kpi-pill" onclick="openDrawer('capabilities')" title="查看内置工具、技能与代码模块">
        <span class="kpi-label" data-ui="topbar.kpi_catalog">{U('topbar.kpi_catalog')}</span>
        <span class="kpi-val mono" id="kpiCatalogVal">{f"{len(ATOMIC_TOOLS)} tools · {len(skills)} skills" if is_en else f"{len(ATOMIC_TOOLS)} 工具 · {len(skills)} 技能"}</span>
      </div>
      <div class="kpi-pill" onclick="openDrawer('entries')" title="查看多端连接状态">
        <span class="kpi-label" data-ui="topbar.kpi_channels">{U('topbar.kpi_channels')}</span>
        <span class="kpi-val mono ok">{online_channels}/{total_channels}</span>
      </div>
      <div class="kpi-pill" onclick="openDrawer('router')" title="查看六档模型分配与按量接口月度用量">
        <span class="kpi-label" data-ui="topbar.kpi_spend">{U('topbar.kpi_spend')}</span>
        <span class="kpi-val mono {'ok' if budget_ok else 'warn'}">${tot_oai:.2f}/${global_oai_cap:.0f}</span>
      </div>
      <button class="arch-launch-btn" id="archLaunchBtn" onclick="openArchModal()" title="J.A.R.V.I.S. Blueprint">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="8.5" y="14" width="7" height="7" rx="1.5"/><path d="M6.5 10v2.5h11V10M12 12.5V14"/></svg>
        <span data-ui="topbar.arch_btn">{U('topbar.arch_btn')}</span>
      </button>
      <button class="guide-pill" id="tour-guide" onclick="startTour()"></button>
      <button class="guide-pill" id="tour-update" onclick="showUpdate()"></button>
      <button class="lang-toggle" id="langToggleBtn" onclick="toggleCockpitLang()" title="中文 / English"><span class="lt {'' if is_en else 'on'}" data-lang="zh-CN">中</span><span class="lt-sep">|</span><span class="lt {'on' if is_en else ''}" data-lang="en">EN</span></button>
      <button class="arch-launch-btn" id="wakeHudBtn" onclick="wakeDesktopHud()" {'style="display:none"' if not live_server else ''}>{'🚀 Open HUD' if is_en else '🚀 唤起助手'}</button>
      <button class="cfg-launch-btn" id="cfgLaunchBtn" onclick="openConfigCenter()" title="切换订阅账号、管理第三方 API 与六档模型分配" data-ui="topbar.config_btn" data-pre="⚙ ">
        ⚙ {U('topbar.config_btn')}
      </button>
    </div>
  </header>

  <main class="stage" id="stage">
    <canvas id="coreCanvas"></canvas>
    <canvas id="linkCanvas"></canvas>

    <div class="ignition-banner" id="ignitionBanner">
      <span id="ignitionText">{U('skills.ignition_banner')}</span>
      <button id="ignitionCta" onclick="ignitionOpen()">{U('skills.ignition_cta')}</button>
    </div>

    <div class="core-hotspot" onclick="openDrawer('capabilities')" title="点击查看 {len(ATOMIC_TOOLS)} 个工具、{len(skills)} 项技能与 {len(modules)} 个代码组件">
      <span class="core-caption mono" id="coreCaption">{len(modules)} 组件 · {len(ATOMIC_TOOLS)} 工具 · {len(skills)} 技能</span>
    </div>

    <!-- 1. 多端入口 -->
    <section class="node-card pos-entries" data-node="entries" onclick="openDrawer('entries', this)">
      <div class="node-head">
        <div class="node-title-wrap">
          <span class="node-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>
            </svg>
          </span>
          <span class="node-title" data-x="node_entries">多端入口</span>
        </div>
        <span class="status-led"></span>
      </div>
      <div class="node-metric mono" id="nodeEntriesMetric">{online_channels}/{total_channels} 通道在线</div>
    </section>

    <!-- 2. 模型路由分配 -->
    <section class="node-card pos-router" data-node="router" onclick="openDrawer('router', this)">
      <div class="node-head">
        <div class="node-title-wrap">
          <span class="node-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="12" cy="12" r="3"/><path d="M12 3v4M12 17v4M3 12h4M17 12h4M5.6 5.6l2.8 2.8M15.6 15.6l2.8 2.8M18.4 5.6l-2.8 2.8M8.4 15.6l-2.8 2.8"/>
            </svg>
          </span>
          <span class="node-title" data-x="node_router">模型路由分配</span>
        </div>
        <span class="status-led {'warn' if not budget_ok else ''}"></span>
      </div>
      <div class="node-metric mono" id="nodeRouterMetric">{html.escape(router_node_summary)}</div>
    </section>

    <!-- 3. 云地协同链路 -->
    <section class="node-card pos-cloud" data-node="cloud" onclick="openDrawer('cloud', this)">
      <div class="node-head">
        <div class="node-title-wrap">
          <span class="node-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M17.5 19H7a4.5 4.5 0 0 1-.4-8.98A5.5 5.5 0 0 1 17.3 8.5 4 4 0 0 1 17.5 19Z"/>
            </svg>
          </span>
          <span class="node-title" data-x="node_cloud">云地协同链路</span>
        </div>
        <span class="status-led {'warn' if not has_cloud else ''}"></span>
      </div>
      <div class="node-metric mono" id="nodeCloudMetric">{html.escape(cloud_display)} · :{html.escape(cloud_port)}</div>
    </section>

    <!-- 4. 记忆与日常账本 -->
    <section class="node-card pos-memory" data-node="memory" onclick="openDrawer('memory', this)">
      <div class="node-head">
        <div class="node-title-wrap">
          <span class="node-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.66 3.58 3 8 3s8-1.34 8-3V6M4 12v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6"/>
            </svg>
          </span>
          <span class="node-title" data-x="node_memory">记忆与日常账本</span>
        </div>
        <span class="status-led {'warn' if not cold_ok else ''}"></span>
      </div>
      <div class="node-metric mono" id="nodeMemoryMetric">启动加载 {cold_total} 行 · {len(vault_stats)} 胶囊</div>
    </section>

    <!-- 5. 独立工作节点 -->
    <section class="node-card pos-worker" data-node="worker" onclick="openDrawer('worker', this)">
      <div class="node-head">
        <div class="node-title-wrap">
          <span class="node-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M12 2 4 6v6c0 5 3.4 9.3 8 10 4.6-.7 8-5 8-10V6l-8-4Z"/>
            </svg>
          </span>
          <span class="node-title" data-x="node_worker">独立工作节点</span>
        </div>
        <span class="status-led {'warn' if not worker_online else ''}"></span>
      </div>
      <div class="node-metric mono" id="nodeWorkerMetric">队列 {w_queued} · 月结 ¥{w_settled:.0f}</div>
    </section>

    <!-- 6. 能力矩阵 -->
    <section class="node-card pos-skills" data-node="skills" onclick="openDrawer('skills', this)">
      <div class="node-head">
        <div class="node-title-wrap">
          <span class="node-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M12 3 4 7v5c0 4.5 3.2 8 8 9 4.8-1 8-4.5 8-9V7l-8-4Z"/><path d="m9 12 2 2 4-4"/>
            </svg>
          </span>
          <span class="node-title" data-ui="skills.node_title">{U('skills.node_title')}</span>
        </div>
        <span class="status-led warn" id="skillsLed"></span>
      </div>
      <div class="node-metric mono" id="nodeSkillsMetric">0/12 {U('skills.state_lit')}</div>
    </section>

    <div class="stage-hint mono" data-x="stage_hint">点击中央星核或各节点卡片查阅实时架构与配置 · Esc 关闭面板</div>
  </main>

  <div class="drawer-mask" id="drawerMask" onclick="closeDrawer()"></div>
  <aside class="drawer" id="drawer" aria-hidden="true">
    <div class="drawer-hd">
      <div>
        <div class="drawer-title" id="drawerTitle">详情</div>
        <div class="drawer-sub" id="drawerSub"></div>
      </div>
      <button class="drawer-close" onclick="closeDrawer()" title="关闭 (Esc)">×</button>
    </div>
    <div class="drawer-bd" id="drawerBody"></div>
  </aside>
{_CFG_CENTER_HTML}
{_ARCH_HTML}

<script>
const DATA = {payload_json};
let creatorResonance = false;
let activeDrawerKind = null;
let CUR_LANG = (DATA.lang === 'en') ? 'en' : 'zh-CN';

function esc(s) {{
  return String(s ?? '').replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));
}}

/* === 1. 原生 HTML5 Canvas 3D 粒子星核 (~760 粒子 + 斐波那契神经网 + 三倾角星尘环 + 鼠标视差与近距排斥) === */
const stageEl = document.getElementById('stage');
const coreCv = document.getElementById('coreCanvas');
const coreCtx = coreCv.getContext('2d');
const linkCv = document.getElementById('linkCanvas');
const linkCtx = linkCv.getContext('2d');

const STARDUST = [];
const CORE_DOTS = [];
const NET_NODES = [];
const NET_EDGES = [];
let hoverCardId = null;
let pointer = {{ x: -9999, y: -9999, nx: 0, ny: 0, active: false }};

(function initParticles() {{
  let seed = 1337;
  const rnd = () => {{ seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; }};

  // 110 颗内核高频聚能粒子
  for (let i = 0; i < 110; i++) {{
    CORE_DOTS.push({{
      theta: rnd() * Math.PI * 2,
      r: 0.14 + rnd() * 0.28,
      ix: (rnd() - 0.5) * 2.2,
      iz: (rnd() - 0.5) * 2.0,
      spd: (rnd() > 0.5 ? 1 : -1) * (0.014 + rnd() * 0.022),
      sz: 0.9 + rnd() * 1.4,
      ox: 0, oy: 0
    }});
  }}

  // 150 颗中层斐波那契球面网络节点
  const N = 150;
  const phi = Math.PI * (3 - Math.sqrt(5));
  for (let i = 0; i < N; i++) {{
    const y = 1 - (i / (N - 1)) * 2;
    const r = Math.sqrt(Math.max(0, 1 - y * y));
    const th = phi * i;
    NET_NODES.push({{ x: Math.cos(th) * r, y, z: Math.sin(th) * r, ox: 0, oy: 0 }});
  }}
  for (let i = 0; i < N; i++) {{
    const a = NET_NODES[i];
    const near = [];
    for (let j = i + 1; j < N; j++) {{
      const b = NET_NODES[j];
      const d = Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z);
      if (d < 0.44) near.push([d, j]);
    }}
    near.sort((u, v) => u[0] - v[0]);
    for (let k = 0; k < Math.min(2, near.length); k++) NET_EDGES.push([i, near[k][1]]);
  }}

  // 500 颗外层三倾角星尘环粒子
  const rings = [
    {{ count: 220, tx: 0.42, tz: -0.26, rMin: 1.15, rMax: 1.56, dir: 1 }},
    {{ count: 165, tx: -0.58, tz: 0.34, rMin: 1.22, rMax: 1.66, dir: -0.82 }},
    {{ count: 115, tx: 1.05, tz: 0.16, rMin: 1.26, rMax: 1.62, dir: 0.64 }}
  ];
  for (const rg of rings) {{
    for (let i = 0; i < rg.count; i++) {{
      STARDUST.push({{
        theta: rnd() * Math.PI * 2,
        r: rg.rMin + rnd() * (rg.rMax - rg.rMin),
        tx: rg.tx + (rnd() - 0.5) * 0.14,
        tz: rg.tz + (rnd() - 0.5) * 0.14,
        spd: rg.dir * (0.0028 + rnd() * 0.0046),
        sz: 0.75 + rnd() * 1.45,
        phase: rnd() * Math.PI * 2,
        ox: 0, oy: 0
      }});
    }}
  }}
}})();

let sw = 0, sh = 0, dpr = 1;
function resizeStage() {{
  const rect = stageEl.getBoundingClientRect();
  sw = rect.width; sh = rect.height;
  if (!sw || !sh) return;
  dpr = Math.min(2, window.devicePixelRatio || 1);
  coreCv.width = Math.round(sw * dpr); coreCv.height = Math.round(sh * dpr);
  linkCv.width = Math.round(sw * dpr); linkCv.height = Math.round(sh * dpr);
  coreCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  linkCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
}}

stageEl.addEventListener('mousemove', e => {{
  const rect = stageEl.getBoundingClientRect();
  pointer.x = e.clientX - rect.left;
  pointer.y = e.clientY - rect.top;
  pointer.nx = (pointer.x / Math.max(1, sw) - 0.5) * 2;
  pointer.ny = (pointer.y / Math.max(1, sh) - 0.5) * 2;
  pointer.active = true;
}});
stageEl.addEventListener('mouseleave', () => {{
  pointer.active = false; pointer.nx = 0; pointer.ny = 0;
}});

document.querySelectorAll('.node-card').forEach(card => {{
  card.addEventListener('mouseenter', () => hoverCardId = card.dataset.node);
  card.addEventListener('mouseleave', () => hoverCardId = null);
}});

function proj3D(x, y, z, ay, ax, cx, cy, scale) {{
  const cyv = Math.cos(ay), syv = Math.sin(ay);
  const cxv = Math.cos(ax), sxv = Math.sin(ax);
  const x1 = x * cyv + z * syv;
  const z1 = -x * syv + z * cyv;
  const y2 = y * cxv - z1 * sxv;
  const z2 = y * sxv + z1 * cxv;
  const persp = 2.9 / (2.9 - z2 * 0.62);
  return [cx + x1 * scale * persp, cy + y2 * scale * persp, z2];
}}

function applyRepel(p, px, py) {{
  if (pointer.active) {{
    const dx = px - pointer.x, dy = py - pointer.y;
    const dist = Math.hypot(dx, dy);
    if (dist > 1 && dist < 96) {{
      const f = (1 - dist / 96) * 14;
      p.ox += ((dx / dist) * f - p.ox) * 0.22;
      p.oy += ((dy / dist) * f - p.oy) * 0.22;
      return [px + p.ox, py + p.oy];
    }}
  }}
  p.ox *= 0.88; p.oy *= 0.88;
  return [px + p.ox, py + p.oy];
}}

let angY = 0, pulse = 0, paraX = 0, paraY = 0, animReq = null;

function renderFrame() {{
  if (document.hidden) {{ animReq = null; return; }}
  if (sw > 0 && sh > 0) {{
    paraX += (pointer.nx * 0.22 - paraX) * 0.08;
    paraY += (pointer.ny * 0.16 - paraY) * 0.08;
    angY += 0.0065;
    pulse += 0.042;

    const cx = sw * 0.5 + pointer.nx * 8;
    const cy = sh * 0.48 + pointer.ny * 6;
    const scale = Math.min(sw, sh) * 0.215;
    const ax = 0.34 + Math.sin(pulse * 0.35) * 0.10 + paraY;
    const ay = angY + paraX;

    coreCtx.clearRect(0, 0, sw, sh);
    coreCtx.save();

    const breath = 1 + Math.sin(pulse * 1.1) * 0.045;
    const rg = coreCtx.createRadialGradient(cx, cy, 2, cx, cy, scale * 1.55 * breath);
    if (creatorResonance) {{
      rg.addColorStop(0, 'rgba(254, 243, 199, 0.42)');
      rg.addColorStop(0.24, 'rgba(56, 189, 248, 0.24)');
    }} else {{
      rg.addColorStop(0, 'rgba(224, 242, 254, 0.38)');
      rg.addColorStop(0.22, 'rgba(56, 189, 248, 0.22)');
    }}
    rg.addColorStop(0.58, 'rgba(22, 78, 132, 0.09)');
    rg.addColorStop(1, 'rgba(4, 9, 20, 0)');
    coreCtx.fillStyle = rg;
    coreCtx.beginPath(); coreCtx.arc(cx, cy, scale * 1.6, 0, Math.PI * 2); coreCtx.fill();

    coreCtx.strokeStyle = 'rgba(125, 211, 252, 0.20)';
    coreCtx.lineWidth = 1.1;
    coreCtx.beginPath(); coreCtx.arc(cx, cy, scale * 1.18, angY * 0.7, angY * 0.7 + 1.55); coreCtx.stroke();
    coreCtx.beginPath(); coreCtx.arc(cx, cy, scale * 1.18, angY * 0.7 + 2.8, angY * 0.7 + 4.2); coreCtx.stroke();
    coreCtx.strokeStyle = creatorResonance ? 'rgba(253, 230, 138, 0.26)' : 'rgba(224, 242, 254, 0.16)';
    coreCtx.beginPath(); coreCtx.arc(cx, cy, scale * 1.06, -angY * 1.1, -angY * 1.1 + 1.9); coreCtx.stroke();

    coreCtx.globalCompositeOperation = 'lighter';

    const projectedNet = NET_NODES.map(nd => {{
      const [px, py, pz] = proj3D(nd.x, nd.y, nd.z, ay, ax, cx, cy, scale * 0.88);
      const [rx, ry] = applyRepel(nd, px, py);
      return [rx, ry, pz];
    }});

    coreCtx.lineWidth = 0.75;
    for (let i = 0; i < NET_EDGES.length; i++) {{
      const [a, b] = NET_EDGES[i];
      const pa = projectedNet[a], pb = projectedNet[b];
      const mz = (pa[2] + pb[2]) * 0.5;
      const alpha = 0.04 + Math.max(0, (mz + 1) * 0.5) * 0.18;
      coreCtx.strokeStyle = `rgba(105, 198, 248, ${{alpha.toFixed(3)}})`;
      coreCtx.beginPath(); coreCtx.moveTo(pa[0], pa[1]); coreCtx.lineTo(pb[0], pb[1]); coreCtx.stroke();
    }}

    for (let i = 0; i < projectedNet.length; i++) {{
      const [px, py, pz] = projectedNet[i];
      const nz = Math.max(0, Math.min(1, (pz + 1) * 0.5));
      const rad = 0.9 + nz * 2.0;
      const alpha = 0.18 + nz * 0.65;
      coreCtx.fillStyle = nz > 0.75 ? `rgba(224, 242, 254, ${{alpha.toFixed(2)}})` : `rgba(86, 190, 248, ${{alpha.toFixed(2)}})`;
      coreCtx.beginPath(); coreCtx.arc(px, py, rad, 0, Math.PI * 2); coreCtx.fill();
    }}

    for (let i = 0; i < CORE_DOTS.length; i++) {{
      const cp = CORE_DOTS[i];
      cp.theta += cp.spd;
      const lx = Math.cos(cp.theta) * cp.r, lz = Math.sin(cp.theta) * cp.r;
      const cix = Math.cos(cp.ix), six = Math.sin(cp.ix);
      const yr = -lz * six, zr = lz * cix;
      const ciz = Math.cos(cp.iz), siz = Math.sin(cp.iz);
      const xr = lx * ciz - yr * siz, yr2 = lx * siz + yr * ciz;
      const [px, py, pz] = proj3D(xr, yr2, zr, ay * 0.7, ax, cx, cy, scale * 0.92);
      const [rx, ry] = applyRepel(cp, px, py);
      const alpha = Math.min(0.95, 0.45 + Math.max(0, pz + 0.4) * 0.45);
      coreCtx.fillStyle = (creatorResonance && i % 3 === 0)
        ? `rgba(253, 230, 138, ${{alpha.toFixed(2)}})`
        : `rgba(206, 244, 255, ${{alpha.toFixed(2)}})`;
      coreCtx.beginPath(); coreCtx.arc(rx, ry, cp.sz, 0, Math.PI * 2); coreCtx.fill();
    }}

    for (let i = 0; i < STARDUST.length; i++) {{
      const sd = STARDUST[i];
      sd.theta += sd.spd;
      const lx = Math.cos(sd.theta) * sd.r, lz = Math.sin(sd.theta) * sd.r;
      const ctxv = Math.cos(sd.tx), stxv = Math.sin(sd.tx);
      const yr = -lz * stxv, zr = lz * ctxv;
      const ctzv = Math.cos(sd.tz), stzv = Math.sin(sd.tz);
      const xr = lx * ctzv - yr * stzv, yr2 = lx * stzv + yr * ctzv;
      const [px, py, pz] = proj3D(xr, yr2, zr, ay * 0.4, ax * 0.7, cx, cy, scale);
      const [rx, ry] = applyRepel(sd, px, py);
      const nz = Math.max(0, Math.min(1, (pz + 1.6) / 3.2));
      const tw = 0.78 + 0.22 * Math.sin(pulse * 1.4 + sd.phase);
      const alpha = (0.14 + nz * 0.68) * tw;
      const rad = (0.7 + nz * 1.25) * sd.sz;
      coreCtx.fillStyle = nz > 0.7 ? `rgba(224, 242, 254, ${{alpha.toFixed(2)}})` : `rgba(110, 205, 252, ${{alpha.toFixed(2)}})`;
      coreCtx.beginPath(); coreCtx.arc(rx, ry, rad, 0, Math.PI * 2); coreCtx.fill();
    }}
    coreCtx.restore();

    // 绘制中央星核 → 五大架构节点卡片脉冲连线
    linkCtx.clearRect(0, 0, sw, sh);
    const stRect = stageEl.getBoundingClientRect();
    document.querySelectorAll('.node-card').forEach((card, idx) => {{
      const r = card.getBoundingClientRect();
      const tx = r.left - stRect.left + r.width * 0.5;
      const ty = r.top - stRect.top + r.height * 0.5;
      const ang = Math.atan2(ty - cy, tx - cx);
      const sx = cx + Math.cos(ang) * (scale * 0.98);
      const sy = cy + Math.sin(ang) * (scale * 0.98);
      const ex = tx - Math.cos(ang) * 44;
      const ey = ty - Math.sin(ang) * 26;
      const hi = hoverCardId === card.dataset.node;

      linkCtx.strokeStyle = hi ? 'rgba(125, 211, 252, 0.52)' : 'rgba(56, 189, 248, 0.16)';
      linkCtx.lineWidth = hi ? 1.6 : 1.0;
      linkCtx.setLineDash([4, 6]);
      linkCtx.beginPath(); linkCtx.moveTo(sx, sy); linkCtx.lineTo(ex, ey); linkCtx.stroke();
      linkCtx.setLineDash([]);

      const t = (pulse * (hi ? 0.55 : 0.28) + idx * 0.21) % 1;
      const px = sx + (ex - sx) * t, py = sy + (ey - sy) * t;
      linkCtx.fillStyle = hi ? '#e0f2fe' : 'rgba(125, 211, 252, 0.72)';
      linkCtx.beginPath(); linkCtx.arc(px, py, hi ? 2.8 : 2.0, 0, Math.PI * 2); linkCtx.fill();
    }});
  }}
  animReq = requestAnimationFrame(renderFrame);
}}

document.addEventListener('visibilitychange', () => {{
  if (!document.hidden && !animReq) animReq = requestAnimationFrame(renderFrame);
}});
window.addEventListener('resize', resizeStage);
resizeStage();
animReq = requestAnimationFrame(renderFrame);

/* === 2. 实时绑定 `app/.brain_config.json` 六档模型与右侧架构详情抽屉 === */
const drawer = document.getElementById('drawer');
const drawerMask = document.getElementById('drawerMask');
const drawerTitle = document.getElementById('drawerTitle');
const drawerSub = document.getElementById('drawerSub');
const drawerBody = document.getElementById('drawerBody');
let capTab = 'tools';
let capFilter = '';

function getSlotMap() {{
  const map = {{}};
  ((DATA.overview && DATA.overview.slots) || []).forEach(s => {{ map[s.slot] = s; }});
  return map;
}}

function slotLabel(target, key = 'display_label') {{
  if (DATA.overview?.any_provider_connected === false || !target) return CUR_LANG === 'en' ? 'Unbound · Click to connect' : '待点火 · 未绑定模型';
  return (target[key] || '') + (target.unconnected ? (CUR_LANG === 'en' ? ' · Disconnected' : ' · 未连接') : '');
}}

function refreshStageRouterSummary() {{
  const el = document.getElementById('nodeRouterMetric');
  if (!el) return;
  const sm = getSlotMap();
  const targets = [sm.fast?.primary, sm.workload?.primary];
  el.textContent = DATA.overview?.any_provider_connected === false || targets.some(t => !t)
    ? slotLabel(null)
    : targets.map(t => slotLabel(t, 'short_tag')).join(' · ') + (CUR_LANG === 'en' ? ' · 6 slots' : ' · 6 档');
}}

function formatFallbackLine(slotItem) {{
  if (DATA.overview?.any_provider_connected === false) return '';
  const parts = [];
  if (slotItem.fallback_1?.display_label) parts.push(slotItem.fallback_1.display_label);
  if (slotItem.fallback_2?.display_label) parts.push(slotItem.fallback_2.display_label);
  return parts.length ? ('备选：' + parts.join(' → ')) : '无额外备选';
}}

function evalRoute(txt) {{
  const s = (txt || '').trim();
  const sm = getSlotMap();
  let hit = 'fast';
  let customHit = null;

  const aliases = (DATA.overview && DATA.overview.custom_aliases) || [];
  for (const item of aliases) {{
    const toks = [item.name, ...(item.all_aliases || [])].filter(Boolean);
    if (toks.some(tk => tk.length >= 2 && s.toLowerCase().includes(tk.toLowerCase()))) {{
      customHit = item;
      break;
    }}
  }}

  if (customHit) {{
    hit = 'custom';
  }} else if (/(用|换|切|让)\\s*(claude\\s*sonnet|sonnet)/i.test(s)) {{
    hit = 'sonnet_direct';
  }} else if (/(用|换|切|让)\\s*(claude|opus|克劳德)|rebuttal|回复审稿人|严苛审稿|终审修改/i.test(s)) {{
    hit = 'apex';
  }} else if (/(用|换|切)\\s*(deepseek|ds)/i.test(s)) {{
    hit = 'fallback';
  }} else if (/(用|换|切)\\s*(gpt|codex)|代码|编码|业务逻辑|脚本|重构|排错|报错|bug|批量|全量|逐条/i.test(s) || s.length >= 600) {{
    hit = 'workload';
  }} else if (/深度|全面|彻底|精修|论文|综述|开题|答辩|latex/i.test(s)) {{
    hit = 'research_deep';
  }} else if (/调研|检索|对比|梳理|评估|规划|方案|周报|总结|润色|降重|摘要|看图|截图/i.test(s)) {{
    hit = 'research';
  }}

  const slots = (DATA.overview && DATA.overview.slots) || [];
  const grid = document.getElementById('simTierGrid');
  const note = document.getElementById('simTierNote');
  if (grid) {{
    grid.innerHTML = slots.map(sl => {{
      const priLbl = slotLabel(sl.primary);
      const fbLbl = formatFallbackLine(sl);
      return `<div class="tier-box ${{sl.slot === hit ? 'on' : ''}}">` +
        `<div class="d-row"><span class="d-name">${{esc(sl.title)}}</span><span class="tag ${{sl.is_custom ? 'ok' : 'blue'}}">${{esc(DATA.overview?.any_provider_connected && sl.primary ? slotLabel(sl.primary, 'short_tag') : sl.slot)}}</span></div>` +
        `<div class="mono" style="font-size:11.5px;color:var(--pri);margin:5px 0 3px;">主力：${{esc(priLbl)}}</div>` +
        `<div class="d-desc" style="margin:0;font-size:11px;">${{esc(fbLbl)}}</div>` +
        `</div>`;
    }}).join('');
  }}
  if (note) {{
    if (DATA.overview?.any_provider_connected === false) {{
      note.textContent = slotLabel(null);
    }} else if (customHit) {{
      note.textContent = `命中自定义渠道「${{customHit.name}}」→ 直连调用 ${{customHit.model || '默认模型'}}`;
    }} else if (hit === 'sonnet_direct' && DATA.overview?.connected_providers?.includes('agy')) {{
      note.textContent = '命中显式指定 Claude Sonnet → 直连调用 Google 订阅 Claude Sonnet 5.5 对应档位';
    }} else {{
      const matched = sm[hit] || sm.fast || {{}};
      note.textContent = `当前输入命中「${{matched.title || hit}}」→ 派发主力模型：${{slotLabel(matched.primary)}}`;
    }}
  }}
}}

function renderCapList() {{
  const box = document.getElementById('capListBox');
  if (!box) return;
  const kw = capFilter.trim().toLowerCase();
  const src = capTab === 'tools' ? DATA.tools : (capTab === 'skills' ? DATA.skills : DATA.modules);
  const filtered = kw ? src.filter(it => it.name.toLowerCase().includes(kw) || it.desc.toLowerCase().includes(kw)) : src;
  if (!filtered.length) {{
    box.innerHTML = '<div class="d-desc">未匹配到相关条目。</div>';
    return;
  }}
  box.innerHTML = filtered.map(it =>
    `<div class="item-row"><div class="item-key">${{esc(it.name)}}</div><div class="item-val">${{esc(it.desc)}}</div></div>`
  ).join('');
}}

function switchCapTab(tab, el) {{
  capTab = tab;
  document.querySelectorAll('.sub-tab').forEach(b => b.classList.remove('on'));
  if (el) el.classList.add('on');
  renderCapList();
}}

function renderMemoryTreeExtra(mt) {{
  const box = document.getElementById('memoryTreeExtraBox');
  if (!box) return;
  if (!mt || typeof mt !== 'object') {{
    box.innerHTML = '<div class="d-desc">按需分卷（账本 / 随手备忘 / 灵感点子）待首次记录时自动建档。</div>';
    return;
  }}
  const drawers = Array.isArray(mt.drawers) ? mt.drawers : [];
  const nameMap = {{ ledger: '日常收支账本', memo: '随手备忘', ideas: '灵感与想法' }};
  if (drawers.length) {{
    box.innerHTML = drawers.map(d => {{
      const rawKey = d.drawer || d.name || d.id || '分卷';
      const label = d.label || nameMap[rawKey] || rawKey;
      const cnt = d.entry_count ?? d.count ?? d.entries ?? '';
      return `<div class="d-row" style="padding:4px 0;"><span class="d-name">${{esc(label)}}</span><span class="tag blue">${{cnt !== '' ? (cnt + ' 条') : '已启用'}}</span></div>`;
    }}).join('');
  }} else {{
    box.innerHTML = '<div class="d-desc">已就绪分卷：日常收支账本 · 随手备忘 · 灵感与想法（按日期检索）。</div>';
  }}
}}

function renderRouterDrawerBody(simValue = '') {{
  const bg = DATA.apiBudget;
  const presetNames = {{
    system_default: '系统默认自动对齐',
    default_dual_oauth: '双订阅常规方案',
    dec08_post_gpt: '全 Gemini + API 方案',
    pure_api: '纯 API 独立方案',
    custom: '自定义手动分配'
  }};
  const pName = presetNames[DATA.overview?.active_preset] || DATA.overview?.active_preset || '默认';
  const customProvCount = Number(DATA.overview?.custom_provider_count || 0);

  drawerTitle.textContent = '模型路由分配与按量开销';
  drawerSub.textContent = `当前方案：${{pName}} · 自定义渠道 ${{customProvCount}} 个 · 配置文件 app/.brain_config.json`;
  drawerBody.innerHTML = `
    <div class="d-card" style="display:flex;align-items:center;justify-content:space-between;gap:10px;border-color:rgba(56,189,248,0.42);">
      <div>
        <div class="d-name" style="color:var(--cyan);">切换账号 / 接入第三方 API / 调整六档模型</div>
        <div class="d-desc" style="margin-top:2px;">修改后实时写回 app/.brain_config.json，下一轮对话与当前总览同步生效</div>
      </div>
      <button class="chip-btn" style="padding:6px 12px;font-weight:700;color:#fff;border-color:var(--acc);white-space:nowrap;" onclick="openConfigCenter('${{DATA.overview?.any_provider_connected ? 'routing' : 'providers'}}')">打开配置 →</button>
    </div>
    <div class="sec-title">当前真实生效六档模型与路由模拟</div>
    <input class="sim-input" id="simBox" value="${{esc(simValue)}}" placeholder="输入任意指令，查看在当前配置下命中的档位与主力模型…" oninput="evalRoute(this.value)"/>
    <div class="chip-row">
      <button class="chip-btn" onclick="document.getElementById('simBox').value='明天有什么安排';evalRoute('明天有什么安排')">日常快问</button>
      <button class="chip-btn" onclick="document.getElementById('simBox').value='梳理一下近期对比方案';evalRoute('梳理一下近期对比方案')">常规调研</button>
      <button class="chip-btn" onclick="document.getElementById('simBox').value='深度推演系统架构重构方案';evalRoute('深度推演系统架构重构方案')">架构推演</button>
      <button class="chip-btn" onclick="document.getElementById('simBox').value='写个Python脚本排查报错';evalRoute('写个Python脚本排查报错')">代码工程</button>
      <button class="chip-btn" onclick="document.getElementById('simBox').value='起草Rebuttal审稿回复';evalRoute('起草Rebuttal审稿回复')">顶配王牌</button>
    </div>
    <div class="tier-mini" id="simTierGrid"></div>
    <div class="d-card"><div class="mono" id="simTierNote" style="font-size:12px;color:var(--pri);"></div></div>
    <div class="sec-title">官方按量备用接口当月用量（日常优先走订阅账号）</div>
    <div class="d-card">
      <div class="d-row"><span class="d-name">OpenAI 按量接口月度用量</span><span class="tag ${{bg.oaiTripped?'warn':'ok'}}">${{bg.oaiTripped?'已达上限':'正常'}}</span></div>
      <div class="bar-row"><span class="mono">$${{bg.oaiUsed.toFixed(4)}} / $${{bg.oaiCap.toFixed(0)}}</span><div class="bar-track"><div class="bar-fill ${{bg.oaiPct>80?'warn':''}}" style="width:${{bg.oaiPct}}%"></div></div><span class="mono">${{bg.oaiPct}}%</span></div>
      <div class="d-desc">主管家 $${{bg.oaiButler.toFixed(4)}}/$${{bg.oaiButlerCap.toFixed(0)}} · 工作节点 $${{bg.oaiWorker.toFixed(4)}}/$${{bg.oaiWorkerCap.toFixed(0)}}</div>
    </div>
    <div class="d-card">
      <div class="d-row"><span class="d-name">Gemini 按量接口月度用量</span><span class="tag ${{bg.gemTripped?'warn':'ok'}}">${{bg.gemTripped?'已达上限':'正常'}}</span></div>
      <div class="bar-row"><span class="mono">$${{bg.gemUsed.toFixed(4)}} / $${{bg.gemCap.toFixed(0)}}</span><div class="bar-track"><div class="bar-fill ${{bg.gemPct>80?'warn':''}}" style="width:${{bg.gemPct}}%"></div></div><span class="mono">${{bg.gemPct}}%</span></div>
      <div class="d-desc">主管家 $${{bg.gemButler.toFixed(4)}}/$${{bg.gemButlerCap.toFixed(0)}} · 工作节点 $${{bg.gemWorker.toFixed(4)}}/$${{bg.gemWorkerCap.toFixed(0)}}</div>
    </div>
    <div class="d-card">
      <div class="d-row"><span class="d-name">全屏与游戏免打扰检测</span><span class="tag ok">app/game_guard.py</span></div>
      <div class="d-desc">检测到全屏应用或游戏窗口处于前台时，自动暂停后台重度同步任务并避免抢占焦点。</div>
    </div>`;
  evalRoute(simValue);
}}

function openDrawer(kind, cardEl) {{
  activeDrawerKind = kind;
  document.querySelectorAll('.node-card').forEach(c => c.classList.remove('active'));
  if (cardEl) cardEl.classList.add('active');
  else {{
    const target = document.querySelector(`.node-card[data-node="${{kind}}"]`);
    if (target) target.classList.add('active');
  }}

  if (kind === 'entries') {{
    drawerTitle.textContent = '多端入口与消息通道';
    drawerSub.textContent = `${{DATA.onlineChannels}}/${{DATA.totalChannels}} 通道在线 · 今日日志记录 ${{DATA.todayEvents}} 条`;
    drawerBody.innerHTML = '<div class="sec-title">各端连接状态</div>' + DATA.channels.map(ch =>
      `<div class="d-card"><div class="d-row"><span class="d-name">${{esc(ch.name)}}</span>` +
      `<span class="tag ${{ch.on?'ok':'warn'}}">${{ch.on?'已就绪':'待配置'}}</span></div>` +
      `<div class="d-desc">${{esc(ch.detail)}}</div></div>`
    ).join('');
  }} else if (kind === 'skills') {{
    renderSkillsDrawer();
    refreshSkills();
  }} else if (kind === 'router') {{
    renderRouterDrawerBody('');
  }} else if (kind === 'cloud') {{
    const cl = DATA.cloud;
    drawerTitle.textContent = '云地协同链路';
    drawerSub.textContent = `节点 ${{cl.host}} · 云端端口 :${{cl.port}} · 本机移动端口 :${{cl.mobilePort}}`;
    drawerBody.innerHTML = `
      <div class="sec-title">连接节点说明</div>
      <div class="d-card">
        <div class="d-row"><span class="d-name">本机与 Tailscale 移动网关 (:${{cl.mobilePort}})</span><span class="tag ${{cl.mobileAlive?'ok':'blue'}}">${{cl.mobileAlive?'运行中':'按需启动'}}</span></div>
        <div class="d-desc">app/mobile_gateway.py · 监听本机回环与 Tailscale 私网，接收手机快捷指令请求。</div>
      </div>
      <div class="d-card">
        <div class="d-row"><span class="d-name">云端转发与值守节点 (${{cl.host}})</span><span class="tag ${{cl.online?'ok':'warn'}}">${{cl.online?'已配置':'仅本机'}}</span></div>
        <div class="d-desc">scripts/cloud_node.py · :18443 主管家转发 + :18444 工坊独立端口，负责晨报推送、定时提醒与离线消息暂存。</div>
      </div>
      <div class="d-card">
        <div class="d-row"><span class="d-name">本机离线备用回复模型</span><span class="tag ${{cl.hasDeepSeek?'ok':'warn'}}">${{esc(cl.domesticModel)}}</span></div>
        <div class="d-desc">当本机休眠或网络中断时，由云端调用直连模型维持基础问答并在开机后同步待办。</div>
      </div>`;
  }} else if (kind === 'memory') {{
    const ms = DATA.memoryStats;
    const p1 = Math.min(100, Math.round(ms.l1 / 100 * 100));
    const p2 = Math.min(100, Math.round(ms.l2a / 155 * 100));
    const p3 = Math.min(100, Math.round(ms.idx / 25 * 100));
    const tds = (DATA.today && DATA.today.todos) || [];
    const dls = (DATA.today && DATA.today.deadlines) || [];

    const todoHtml = tds.length
      ? tds.slice(0, 6).map(t => `<div class="d-row" style="padding:4px 0;"><span style="font-size:12px;color:${{t.done?'var(--mut)':'var(--fg)'}};text-decoration:${{t.done?'line-through':'none'}};">${{t.done?'✓ ':'• '}}${{esc(t.text)}}</span>${{t.date ? `<span class="mono" style="font-size:11px;color:var(--pri);">${{esc(t.date)}}</span>` : ''}}</div>`).join('')
      : '<div class="d-desc">暂无待办事项。</div>';
    const dlHtml = dls.length
      ? dls.slice(0, 4).map(d => `<div class="d-row" style="padding:3px 0;"><span class="tag warn">${{esc(d.date)}}</span><span style="font-size:12px;color:var(--fg);flex:1;margin-left:6px;">${{esc(d.text)}}</span></div>`).join('')
      : '';

    drawerTitle.textContent = '今日事项、记忆分层与日常账本';
    drawerSub.textContent = `启动加载共 ${{ms.total}} 行 · 知识胶囊 ${{DATA.vault.length}} 个 · 待审归纳 ${{DATA.inboxPending}} 条`;
    drawerBody.innerHTML = `
      <div class="sec-title">dashboard/TODAY.md · 关键节点与待办</div>
      <div class="d-card">
        ${{dlHtml ? `<div style="margin-bottom:8px;padding-bottom:6px;border-bottom:1px dashed rgba(125,211,252,0.14);">${{dlHtml}}</div>` : ''}}
        ${{todoHtml}}
      </div>
      <div class="sec-title">按日账本与备忘分卷 (app/memory_tree.py)</div>
      <div class="d-card" id="memoryTreeExtraBox"></div>
      <div class="sec-title">四层记忆文件行数</div>
      <div class="d-card">
        <div class="bar-row"><span>L1 TODAY.md</span><div class="bar-track"><div class="bar-fill" style="width:${{p1}}%"></div></div><span class="mono">${{ms.l1}} 行</span></div>
        <div class="bar-row"><span>L2a 身份与规则</span><div class="bar-track"><div class="bar-fill" style="width:${{p2}}%"></div></div><span class="mono">${{ms.l2a}} 行</span></div>
        <div class="bar-row"><span>L2b INDEX.md</span><div class="bar-track"><div class="bar-fill" style="width:${{p3}}%"></div></div><span class="mono">${{ms.idx}} 行</span></div>
      </div>
      <div class="sec-title">memory/vault/*.md · 领域胶囊（按需读取）</div>
      <div class="d-card">
        ${{DATA.vault.map(v => {{
          const vp = Math.min(100, Math.round(v.lines / 60 * 100));
          return `<div class="bar-row"><span class="mono">vault/${{esc(v.name)}}</span><div class="bar-track"><div class="bar-fill ${{v.lines>60?'warn':''}}" style="width:${{vp}}%"></div></div><span class="mono">${{v.lines}} 行</span></div>`;
        }}).join('')}}
      </div>`;
    renderMemoryTreeExtra(DATA.memoryTree);
  }} else if (kind === 'worker') {{
    const wk = DATA.worker;
    const bg = DATA.apiBudget;
    drawerTitle.textContent = '独立工作节点 · Jarvis-Worker';
    drawerSub.textContent = '仅展示只读数值统计，与主仓会话及凭据隔离';
    drawerBody.innerHTML = `
      <div class="sec-title">任务队列计数</div>
      <div class="metric-grid">
        <div class="metric-cell"><div class="metric-num mono">${{wk.queued}}</div><div class="metric-lbl">排队中</div></div>
        <div class="metric-cell"><div class="metric-num mono">${{wk.running}}</div><div class="metric-lbl">运行中</div></div>
        <div class="metric-cell"><div class="metric-num mono">${{wk.awaitingBoss}}</div><div class="metric-lbl">待确认</div></div>
        <div class="metric-cell"><div class="metric-num mono">${{wk.completed}}</div><div class="metric-lbl">已完成</div></div>
      </div>
      <div class="d-card">
        <div class="d-row"><span class="d-name">本月账目汇总</span><span class="tag ${{wk.online?'ok':'blue'}}">${{wk.online?'服务在线':'待命'}}</span></div>
        <div class="d-desc">已结算：<b style="color:var(--ok);">¥${{wk.settledCny.toFixed(2)}}</b> · 待结算：<b style="color:var(--pri);">¥${{wk.pendingCny.toFixed(2)}}</b></div>
      </div>
      <div class="sec-title">进程边界与月度配额</div>
      <div class="d-card">
        <div class="d-row"><span class="d-name">本机控制端口 (:47293) 与独立企微通道</span><span class="tag ok">${{wk.wecom2 ? '企微 #2 已连接' : '本地模式'}}</span></div>
        <div class="d-desc">工坊订单目录独立于主仓，不读取主仓私人记忆与聊天历史。</div>
      </div>
      <div class="d-card">
        <div class="d-row"><span class="d-name">工坊按量接口分账</span><span class="tag ${{bg.oaiTripped?'warn':'ok'}}">$${{bg.oaiWorker.toFixed(4)}} / $${{bg.oaiWorkerCap.toFixed(0)}}</span></div>
        <div class="bar-row"><span class="mono">OpenAI $${{bg.oaiWorker.toFixed(4)}}</span><div class="bar-track"><div class="bar-fill" style="width:${{Math.min(100, Math.round(bg.oaiWorker/Math.max(1,bg.oaiWorkerCap)*100))}}%"></div></div><span class="mono">上限 $${{bg.oaiWorkerCap.toFixed(0)}}</span></div>
        <div class="bar-row"><span class="mono">Gemini $${{bg.gemWorker.toFixed(4)}}</span><div class="bar-track"><div class="bar-fill" style="width:${{Math.min(100, Math.round(bg.gemWorker/Math.max(1,bg.gemWorkerCap)*100))}}%"></div></div><span class="mono">上限 $${{bg.gemWorkerCap.toFixed(0)}}</span></div>
      </div>`;
  }} else {{
    drawerTitle.textContent = '内置工具、专项技能与代码组件';
    drawerSub.textContent = `${{DATA.tools.length}} 个工具 · ${{DATA.skills.length}} 项技能 · ${{DATA.modules.length}} 个代码组件`;
    drawerBody.innerHTML = `
      <input class="sim-input" placeholder="输入关键词搜索工具名、技能名或模块路径…" value="${{esc(capFilter)}}" oninput="capFilter=this.value;renderCapList()"/>
      <div class="sub-tabs">
        <button class="sub-tab ${{capTab==='tools'?'on':''}}" onclick="switchCapTab('tools', this)">内置工具 (${{DATA.tools.length}})</button>
        <button class="sub-tab ${{capTab==='skills'?'on':''}}" onclick="switchCapTab('skills', this)">专项技能 (${{DATA.skills.length}})</button>
        <button class="sub-tab ${{capTab==='modules'?'on':''}}" onclick="switchCapTab('modules', this)">代码组件 (${{DATA.modules.length}})</button>
      </div>
      <div id="capListBox"></div>`;
    renderCapList();
  }}

  drawerMask.classList.add('open');
  drawer.classList.add('open');
  drawer.setAttribute('aria-hidden', 'false');
}}

function closeDrawer() {{
  activeDrawerKind = null;
  drawerMask.classList.remove('open');
  drawer.classList.remove('open');
  drawer.setAttribute('aria-hidden', 'true');
  document.querySelectorAll('.node-card').forEach(c => c.classList.remove('active'));
}}

document.addEventListener('keydown', e => {{
  if (e.key === 'Escape') {{
    if (document.getElementById('authMask')?.classList.contains('open')) {{
      pendingUnlockCallback = null;
      document.getElementById('authMask').classList.remove('open');
    }} else if (document.getElementById('devVerifyMask')?.classList.contains('open')) {{
      closeDevVerifyModal();
    }} else if (document.getElementById('cfgMask')?.classList.contains('open')) {{
      closeCfgModal();
    }} else {{
      closeDrawer();
    }}
  }}
}});
{_CFG_CENTER_JS}
{_ARCH_JS}
{(ROOT_DIR / 'scripts/cockpit_tour.js').read_text(encoding='utf-8')}
</script>
</body>
</html>
"""
    return page


def build_cockpit() -> Path:
    """原子写入离线静态总览快照 HTML（零敏感密钥，并与 `app/.brain_config.json` 实时对齐）。"""
    page = build_cockpit_html(live_server=False)
    OUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    tmp_html = OUT_HTML.with_name(f".{OUT_HTML.name}.{os.getpid()}.tmp")
    tmp_html.write_text(page, encoding="utf-8")
    os.replace(tmp_html, OUT_HTML)
    return OUT_HTML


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
