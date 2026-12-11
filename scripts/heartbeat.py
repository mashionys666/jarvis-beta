#!/usr/bin/env python3
r"""
Jarvis OS — 智能阶梯临期心跳巡检、每日待办晨报与动态调停器（兼容本机与 GitHub Actions 24h 云端运行）

用法：
  py -3 scripts/heartbeat.py                          # 本地静默巡检（按阶梯节奏触发）
  py -3 scripts/heartbeat.py --urgent-only --notify   # 仅 D-0/D-1 未确认硬死线触发加密提醒，其余静默
  py -3 scripts/heartbeat.py --brief --notify         # 每天 08:30 晨报（最近待办 + 今日命中临期策略项）
  py -3 scripts/heartbeat.py --ack "关键词"            # 标记「知道了」，停推该条
  py -3 scripts/heartbeat.py --mute "关键词"           # 标记「不用盯了」（兼容待办与邮箱盯盘词）
  py -3 scripts/heartbeat.py --snooze "关键词" 2026-12-10  # 暂缓提醒至指定日期
  py -3 scripts/heartbeat.py --defer "关键词" 2027-06-30   # 将预定期限顺延至新日期
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from core.identity import get_agent_display_name, get_owner_title
from app.config import load_dotenv  # noqa: E402
from core.paths import get_dashboard_dir, get_data_dir, get_memory_dir, get_vault_dir  # noqa: E402
from core.settings import get_ssh_key_path  # noqa: E402
from core.schedule.outbox_sync import claim_special_dates_alerts  # noqa: E402
from core.schedule.special_dates_delivery import format_special_dates_alerts  # noqa: E402
from core.special_dates import collect_due_alerts, manage_special_dates  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.mail_watch import get_pending_followups_for_brief, resolve_pending_followups  # noqa: E402
from scripts.memory_guard import atomic_write_text, run_memory_guard  # noqa: E402
from scripts.memory_index import sync_index  # noqa: E402
from scripts.notify_wechat import send_wechat  # noqa: E402

CREATE_NO_WINDOW = 0x08000000
SYNC_ALLOWLIST = ("dashboard/TODAY.md", "memory/vault", "memory/inbox.md", "memory/reminders.json", "memory/special_dates.json")

TODAY_FILE = get_dashboard_dir() / "TODAY.md"
LIFE_VAULT = get_vault_dir() / "life.md"
FINANCE_VAULT = get_vault_dir() / "finance.md"
TRACKED_FILES: tuple[tuple[str, Path], ...] = (
    ("死线", TODAY_FILE),
    ("行程", LIFE_VAULT),
    ("账单", FINANCE_VAULT),
)

_INIT_TODAY_FILE = TODAY_FILE
_INIT_LIFE_VAULT = LIFE_VAULT
_INIT_FINANCE_VAULT = FINANCE_VAULT
_INIT_TRACKED_FILES = TRACKED_FILES


def _dd() -> Path:
    return get_data_dir(auto_bootstrap=False)


def _eff(cur, init, fn):
    """Patched module attr (cur != init) wins; otherwise resolve dynamically (JARVIS_DATA_DIR may change)."""
    return cur if cur != init else fn()


def _today_file() -> Path:
    return _eff(TODAY_FILE, _INIT_TODAY_FILE, lambda: get_dashboard_dir(_dd()) / "TODAY.md")


def _local_todo_file() -> Path:
    return get_dashboard_dir(_dd()) / "todos.md"


def _life_vault() -> Path:
    return _eff(LIFE_VAULT, _INIT_LIFE_VAULT, lambda: get_vault_dir(_dd()) / "life.md")


def _finance_vault() -> Path:
    return _eff(FINANCE_VAULT, _INIT_FINANCE_VAULT, lambda: get_vault_dir(_dd()) / "finance.md")


def _tracked_files() -> tuple[tuple[str, Path], ...]:
    if TRACKED_FILES != _INIT_TRACKED_FILES:
        return TRACKED_FILES
    return (("死线", _today_file()), ("行程", _life_vault()), ("账单", _finance_vault()), ("死线", _local_todo_file()))

DATE_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")
META_TTL_RE = re.compile(r"\[20\d{2}-\d{2}-\d{2}\s*\|\s*ttl:[^\]]+\]", re.IGNORECASE)
SNOOZE_RE = re.compile(r"\[snooze\s*:\s*(20\d{2}-\d{2}-\d{2})\]", re.IGNORECASE)
TIER_RE = re.compile(r"\[tier\s*:\s*(hard|soft)\]", re.IGNORECASE)
SILENT_TAG_RE = re.compile(r"\[(x|done|ack|mute)\]", re.IGNORECASE)
EXPLICIT_DUE_RE = re.compile(r"\[due\s*:\s*(20\d{2}-\d{2}-\d{2})\]", re.IGNORECASE)
NODUE_TAG_RE = re.compile(r"\[nodue\]", re.IGNORECASE)
HISTORICAL_DATE_CLAUSE_RE = re.compile(
    r"(?:已于|已在|曾于|切换于|创建于|更新于|购买于|开通于|注册于|原号)"
    r"\s*\x60?(?:20\d{2}[-/.年])?\d{1,2}[-/.月]\d{1,2}日?\x60?", re.IGNORECASE,
)
VAULT_OBLIGATION_RE = re.compile(r"(?:到期|截止|续费|扣款|还款|交稿|截稿|前提交|前完成|缴费|due|deadline|expire)", re.IGNORECASE)
MAIL_RULE_RE = re.compile(r"\[mail\s*:", re.IGNORECASE)

HARD_KEYWORDS = (
    "截稿", "投稿", "初审", "终审", "答辩", "还款", "续费", "到期", "扣款",
    "考试", "面试", "体检", "报名", "截止", "ddl", "提交", "买票", "出发", "航班", "高铁",
)


@dataclass
class DeadlineAlert:
    label: str
    tier: str  # "hard" | "soft"
    due_date: date
    delta: int
    summary: str
    cadence_tag: str
    intraday_urgent: bool
    butler_note: str = ""


def _infer_tier(line: str, label: str) -> str:
    m = TIER_RE.search(line)
    if m:
        return m.group(1).lower()
    if label in ("账单", "行程"):
        return "hard"
    low = line.lower()
    if any(k in low for k in HARD_KEYWORDS):
        return "hard"
    return "soft"


# 单一衰减公式参数表：hard/soft 仅靠两组系数驱动，不再穷举逐天日期与多套话术
TIER_POLICY: dict[str, dict[str, float | int]] = {
    "hard": {"horizon": 30, "decay": 4.0, "max_gap": 7, "overdue_gap": 3, "intraday_days": 1},
    "soft": {"horizon": 90, "decay": 3.0, "max_gap": 15, "overdue_gap": 4, "intraday_days": -1},
}


def _trigger_days(horizon: int, decay: float, max_gap: int) -> set[int]:
    """由单一衰减公式生成提醒日集合：间隔 ≈ clamp(round(剩余天数 / decay), 1, max_gap)，越临近越密、远期自动稀疏。"""
    days: set[int] = {0}
    cur = 0
    while cur < horizon:
        step = max(1, min(max_gap, round(cur / decay))) if cur > 0 else 1
        cur += step
        if cur <= horizon:
            days.add(cur)
    return days


_TIER_SCHEDULES: dict[str, set[int]] = {
    k: _trigger_days(int(v["horizon"]), float(v["decay"]), int(v["max_gap"])) for k, v in TIER_POLICY.items()
}


def evaluate_cadence(delta: int, tier: str) -> tuple[bool, bool, str, str]:
    """单一衰减公式驱动临期节奏：返回 (是否进当日晨报, 是否日内加密, 节奏标签, 临期轻问询)."""
    key = "hard" if tier == "hard" else "soft"
    pol = TIER_POLICY[key]
    horizon = int(pol["horizon"])
    overdue_gap = int(pol["overdue_gap"])
    intraday_days = int(pol["intraday_days"])

    if delta > horizon:
        return False, False, "", ""

    if delta >= 0:
        if delta not in _TIER_SCHEDULES[key]:
            return False, False, "", ""
        intraday = delta <= intraday_days
        if delta == 0:
            tag = "今天截止·加急" if key == "hard" else "今日预定节点"
        elif delta == 1 and key == "hard":
            tag = "明天截止·加密"
        else:
            tag = f"D-{delta}"
        note = ""
        if key == "hard" and delta <= 1:
            note = f"{get_owner_title()}，硬节点迫在眉睫；办妥或已知晓直接告诉我停盯。"
        elif key == "soft" and delta <= 3:
            note = f"{get_owner_title()}，这项计划快到预定期限了——打算按期收尾、顺延，还是先不用盯了？"
        return True, intraday, tag, note

    # 逾期防骚扰：前 3 天每日复核，之后按 overdue_gap 降频
    overdue = -delta
    if overdue <= 3 or overdue % overdue_gap == 0:
        return True, False, f"逾期{overdue}天", f"{get_owner_title()}，该项已过原定节点，要归档、顺延到新日期，还是直接停盯？"
    return False, False, "", ""


def _is_muted_or_snoozed(line: str, today: date) -> bool:
    if SILENT_TAG_RE.search(line) or NODUE_TAG_RE.search(line):
        return True
    sm = SNOOZE_RE.search(line)
    if sm:
        try:
            snooze_until = datetime.strptime(sm.group(1), "%Y-%m-%d").date()
            if today < snooze_until:
                return True
        except ValueError:
            pass
    return False


def _clean_summary(line: str) -> str:
    clean = META_TTL_RE.sub("", line)
    clean = SNOOZE_RE.sub("", clean)
    clean = TIER_RE.sub("", clean)
    clean = NODUE_TAG_RE.sub("", EXPLICIT_DUE_RE.sub("", clean))
    summary = re.sub(r"[`*#]", "", clean).strip()
    summary = re.sub(r"^(?:[-*]|\d+\.)\s*", "", summary)
    summary = re.sub(r"^\[\s*\]\s*", "", summary)
    summary = re.sub(r"^\[D[-+]\d+\]\s*", "", summary, flags=re.IGNORECASE)
    summary = re.sub(r"^20\d{2}-\d{2}-\d{2}(?:\s*[：:]\s*|\s+)", "", summary)
    summary = re.split(r"\s*[—–]\s*", summary, maxsplit=1)[0].strip()
    return summary if len(summary) <= 84 else (summary[:83] + "…")


def _is_duplicate_alert(existing: list[DeadlineAlert], due: date, summary: str) -> bool:
    """同日期若存在关键词重叠（如置顶死线与正文主线重复提及同一事件），自动去重保留首条。"""
    no_date = DATE_RE.sub("", summary.lower())
    toks = set(re.findall(r"[a-z][a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", no_date))
    for item in existing:
        if item.due_date != due:
            continue
        other_no_date = DATE_RE.sub("", item.summary.lower())
        other_toks = set(re.findall(r"[a-z][a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", other_no_date))
        if not toks or not other_toks or (toks & other_toks):
            return True
    return False


def scan_smart_deadlines(today: date | None = None, urgent_only: bool = False) -> list[DeadlineAlert]:
    today = today or date.today()
    alerts: list[DeadlineAlert] = []
    today_file = _today_file()

    for label, path in _tracked_files():
        if not path.exists():
            continue
        in_active_sec = True
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if path == today_file and line.startswith("## "):
                in_active_sec = any(k in line for k in ("死线", "待办", "今日"))
                continue
            if path == today_file and not in_active_sec:
                continue
            if not (line.startswith("-") or re.match(r"^\d+\.\s", line)):
                continue
            if MAIL_RULE_RE.search(line):
                continue
            if _is_muted_or_snoozed(line, today):
                continue

            m = EXPLICIT_DUE_RE.search(line)
            if not m:
                clean_for_date = HISTORICAL_DATE_CLAUSE_RE.sub("", SNOOZE_RE.sub("", META_TTL_RE.sub("", line)))
                if path != today_file and not VAULT_OBLIGATION_RE.search(clean_for_date):
                    continue
                m = DATE_RE.search(clean_for_date)
            if not m:
                continue
            try:
                due = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue

            delta = (due - today).days
            tier = _infer_tier(line, label)
            hit_morning, hit_intraday, cadence_tag, butler_note = evaluate_cadence(delta, tier)
            if label == "账单" and tier == "hard" and delta == 14:
                hit_morning, cadence_tag = True, "D-14"

            if urgent_only:
                if not hit_intraday:
                    continue
            else:
                if not hit_morning:
                    continue

            summary = _clean_summary(line)
            if _is_duplicate_alert(alerts, due, summary):
                continue

            alerts.append(
                DeadlineAlert(
                    label=label,
                    tier=tier,
                    due_date=due,
                    delta=delta,
                    summary=summary,
                    cadence_tag=cadence_tag,
                    intraday_urgent=hit_intraday,
                    butler_note=butler_note,
                )
            )

    alerts.sort(key=lambda a: (0 if a.tier == "hard" else 1, a.delta))
    return alerts


def _extract_recent_todos(today: date, *, paths: tuple[Path, ...] | None = None) -> list[str]:
    """提取 TODAY.md 中当前未完成且未静默/未暂缓的待办条目。"""
    todos: list[str] = []
    for tf in paths if paths is not None else (_today_file(), _local_todo_file()):
        if not tf.exists():
            continue
        for raw in tf.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if "[ ]" not in s or MAIL_RULE_RE.search(s):
                continue
            if _is_muted_or_snoozed(s, today):
                continue
            if text := _clean_summary(s):
                todos.append(text)
    return todos[:8]


def build_morning_brief(today: date | None = None, mark_mail_reminded: bool = False, *,
                        record_special_dates: bool = False) -> str:
    today = today or date.today()
    todos = _extract_recent_todos(today)
    due_hits = scan_smart_deadlines(today=today, urgent_only=False)

    lines = [f"早上好，{get_owner_title()}。今日（**{today.strftime('%Y-%m-%d')}**）为您整理了近期待办："]

    if todos:
        lines.append("\n📝 近期待办")
        lines.extend(f"• **{t}**" for t in todos)
    else:
        lines.append(f"\n📝 近期待办\n• 目前清单清零，节奏宽松，{get_owner_title()}。")

    if due_hits:
        lines.append("\n⏰ 智能临期提醒")
        for a in due_hits:
            if a.tier == "hard" and a.delta <= 1:
                badge = f"!![{a.cadence_tag}]!!"
            elif a.tier == "hard":
                badge = f"==[{a.cadence_tag}]=="
            else:
                badge = f"**[{a.cadence_tag}]**"
            lines.append(f"• {badge} {a.summary}")
            if a.butler_note:
                lines.append(f"↳ {a.butler_note}")

    base = _dd()
    alerts = collect_due_alerts(today, data_dir=base)
    if record_special_dates:
        now = datetime.combine(today, datetime.now().time())
        alerts = claim_special_dates_alerts(alerts, now, data_dir=base)
    if alerts:
        lines.append("\n" + format_special_dates_alerts(alerts, data_dir=base))

    pending_mails = get_pending_followups_for_brief(mark_reminded=mark_mail_reminded)
    if pending_mails:
        lines.append("\n📧 邮件进展待确认")
        for pm in pending_mails[:3]:
            subj = pm.get("subject") or pm.get("rule_label") or "重要来信"
            summ = pm.get("summary") or ""
            hint = f" — {summ[:60]}{'…' if len(summ) > 60 else ''}" if summ else ""
            lines.append(f"• **「{subj}」**{hint}")
        lines.append("↳ 这封重要邮件进展如何？回我一句结果我帮您同步面板，若无需处理说「邮件没事」即可消掉。")

    # 若夜间 Dream 提炼出了待审长期记忆，顺手在晨报末行浮出（彻底解决 inbox 只进不出无人知晓的问题）
    inbox_file = get_memory_dir() / "inbox.md"
    if inbox_file.exists():
        dream_items = [
            ln.strip()[2:]
            for ln in inbox_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip().startswith("- [Dream待审→")
        ]
        if dream_items:
            lines.append(f"\n📌 待归档记忆（共 {len(dream_items)} 条）")
            for item in dream_items[:3]:
                lines.append(f"• {item[:76]}")
            lines.append("↳ 对我说「收下待审记忆」或「清空待审记忆」即可一键归档。")

    lines.append("\n（随时对我说「新增待办 / 某条知道了 / 不用盯了 / 延到某日」，我会直接落盘并同步）")
    return "\n".join(lines)


def _add_todo_item(text: str, due: str | None = None, tier: str | None = None, *, path: Path | None = None) -> str:
    """向 dashboard/TODAY.md 的「## 近期待办」区规范追加一条易读待办。"""
    clean_text = text.strip()
    if not clean_text:
        raise ValueError("待办内容不能为空")
    if due:
        datetime.strptime(due, "%Y-%m-%d")

    suffix_parts: list[str] = []
    if due:
        suffix_parts.append(due)
    if tier in ("hard", "soft"):
        suffix_parts.append(f"[tier:{tier}]")
    suffix = (" " + " ".join(suffix_parts)) if suffix_parts else ""

    tf = path if path is not None else _today_file()
    raw_lines = tf.read_text(encoding="utf-8", errors="replace").splitlines() if tf.exists() else []
    sec_idx = -1
    for i, ln in enumerate(raw_lines):
        if ln.strip().startswith("## 近期待办") or ln.strip().startswith("## 今日"):
            sec_idx = i
            break

    if sec_idx == -1:
        raw_lines.extend(["", "## 近期待办", f"1. [ ] {clean_text}{suffix}"])
    else:
        insert_at = sec_idx + 1
        max_num = 0
        while insert_at < len(raw_lines) and not raw_lines[insert_at].strip().startswith("## "):
            m = re.match(r"^\s*(\d+)\.\s", raw_lines[insert_at])
            if m:
                max_num = max(max_num, int(m.group(1)))
            insert_at += 1
        # 回退跳过区块末尾空行
        while insert_at > sec_idx + 1 and not raw_lines[insert_at - 1].strip():
            insert_at -= 1
        new_line = f"{max_num + 1}. [ ] {clean_text}{suffix}"
        raw_lines.insert(insert_at, new_line)

    atomic_write_text(tf, "\n".join(raw_lines) + "\n")
    append_blackbox("新增近期待办", f"- item: {clean_text}{suffix}")
    return f"{clean_text}{suffix}"


def sync_memory_and_notify(action: str, detail: str, notify: bool = True, skip_git: bool = False) -> tuple[bool, str]:
    """经用户确认后：先 pull --rebase 防云地漂移，再定向推送白名单记忆文件并发送微信高亮卡片。"""
    add_targets = [rel for rel in SYNC_ALLOWLIST if (ROOT_DIR / rel).exists()]
    pushed = False
    git_note = "已由云端工作流同步" if skip_git else "无文件变更（跳过推送）"

    if not skip_git and add_targets:
        kw = {"cwd": str(ROOT_DIR), "capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace"}
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kw["creationflags"] = CREATE_NO_WINDOW
            kw["startupinfo"] = si
        jarvis_proc.run(["git", "add", "--", *add_targets], **kw)
        diff_chk = jarvis_proc.run(["git", "diff", "--cached", "--quiet"], **kw)
        commit_ok = True
        if diff_chk.returncode != 0:
            msg = f"chore(memory): {action} - {detail[:40]}"
            cm = jarvis_proc.run(["git", "commit", "-m", msg], **kw)
            if cm.returncode != 0:
                commit_ok = False
                git_note = f"本地提交失败（{(cm.stderr or cm.stdout).strip()[:80]}）"

        # 检查是否存在新提交或此前尚未推送的本地提交（支持中断后自愈补推）
        ahead_chk = jarvis_proc.run(["git", "rev-list", "--count", "origin/main..HEAD"], **kw)
        need_push = (diff_chk.returncode != 0) or (ahead_chk.returncode == 0 and int((ahead_chk.stdout or "0").strip() or "0") > 0)

        if commit_ok and need_push:
            pl = jarvis_proc.run(
                ["git", "-c", "http.proxy=", "-c", "https.proxy=", "pull", "--rebase", "--autostash", "origin", "main"],
                timeout=30,
                **kw,
            )
            if pl.returncode != 0:
                jarvis_proc.run(["git", "rebase", "--abort"], **kw)
                git_note = f"云端合并冲突已中止（{(pl.stderr or pl.stdout).strip()[:70]}）"
            else:
                ps = jarvis_proc.run(
                    ["git", "-c", "http.proxy=", "-c", "https.proxy=", "push", "origin", "main"],
                    timeout=30,
                    **kw,
                )
                ecs_key = get_ssh_key_path()
                rem_chk = jarvis_proc.run(["git", "remote"], **kw)
                has_ecs = "ecs" in (rem_chk.stdout or "").splitlines()
                ecs_ok = False
                if has_ecs and ecs_key and ecs_key.is_file():
                    ecs_env = os.environ.copy()
                    ecs_env["GIT_SSH_COMMAND"] = f'ssh -i "{ecs_key.as_posix()}" -o StrictHostKeyChecking=no -o ConnectTimeout=8'
                    ps_ecs = jarvis_proc.run(["git", "push", "ecs", "main"], timeout=20, env=ecs_env, **kw)
                    ecs_ok = ps_ecs.returncode == 0

                if ps.returncode == 0 or ecs_ok:
                    pushed = True
                    if ecs_ok and ps.returncode == 0:
                        git_note = "已秒级同步云端节点 + GitHub 备份"
                    elif ecs_ok:
                        git_note = "已秒级同步云端节点"
                    else:
                        git_note = "已同步至 GitHub 云端"
                else:
                    git_note = f"云端推送失败（{(ps.stderr or ps.stdout).strip()[:80]}）"

    append_blackbox("待办/记忆变动同步", f"- action: {action}\n- detail: {detail}\n- sync: {git_note}")

    if not notify:
        return pushed, git_note

    body = "\n".join(
        [
            f"{get_owner_title()}，您的==待办 / 记忆已更新==：",
            "\n🔔 变动详情",
            f"• **操作类型**：=={action}==",
            f"• **具体内容**：**{detail}**",
            f"• **云端状态**：{git_note}",
            "\n（云端侦察兵已按最新清单接管盯盘，无需您额外操作）",
        ]
    )
    ok, wechat_detail = send_wechat(f"{get_agent_display_name()} 提醒：{action}", body)
    return ok, f"git={git_note} | wechat={wechat_detail}"


def _update_item_tag(keyword: str, mode: str, target_date: str | None = None, *, local_only: bool = False) -> list[str]:
    """灵活调控接口：对包含关键词的条目打标 [ack]/[mute]/[snooze:日期] 或顺延日期。"""
    kw = keyword.strip().lower()
    if not kw:
        return []
    if target_date:
        datetime.strptime(target_date, "%Y-%m-%d")  # 校验日期格式

    touched: list[str] = []
    for _label, path in (("死线", _local_todo_file()),) if local_only else _tracked_files():
        if not path.exists():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        changed = False
        new_lines: list[str] = []
        for line in lines:
            s = line.strip()
            is_item = s.startswith("-") or bool(re.match(r"^\d+\.\s", s))
            if is_item and kw in s.lower() and "[x]" not in s.lower():
                updated = line
                if mode == "ack":
                    if not re.search(r"\[ack\]", updated, re.IGNORECASE):
                        updated = f"{updated.rstrip()} [ack]"
                elif mode == "mute":
                    if not re.search(r"\[mute\]", updated, re.IGNORECASE):
                        updated = f"{updated.rstrip()} [mute]"
                elif mode == "snooze" and target_date:
                    updated = SNOOZE_RE.sub("", updated).rstrip()
                    updated = re.sub(r"\s*\[ack\]", "", updated, flags=re.IGNORECASE).rstrip()
                    updated = f"{updated} [snooze:{target_date}]"
                elif mode == "defer" and target_date:
                    # 仅替换非 ttl、非 snooze 的目标期限日期；若原行无日期则附加
                    updated = SNOOZE_RE.sub("", updated).rstrip()
                    updated = re.sub(r"\s*\[(?:ack|mute)\]", "", updated, flags=re.IGNORECASE).rstrip()
                    # 保护 [YYYY-MM-DD | ttl:...] 元数据标签
                    placeholders: list[str] = []

                    def _hold(m: re.Match) -> str:
                        placeholders.append(m.group(0))
                        return f"__META_TTL_{len(placeholders) - 1}__"

                    masked = META_TTL_RE.sub(_hold, updated)
                    if DATE_RE.search(masked):
                        masked = DATE_RE.sub(target_date, masked, count=1)
                    else:
                        masked = f"{masked} ({target_date})"
                    for i, orig in enumerate(placeholders):
                        masked = masked.replace(f"__META_TTL_{i}__", orig)
                    updated = masked

                if updated != line:
                    changed = True
                    touched.append(f"{path.name}: {_clean_summary(updated)}")
                new_lines.append(updated)
            else:
                new_lines.append(line)

        if changed:
            atomic_write_text(path, "\n".join(new_lines) + "\n")

    if touched:
        append_blackbox(f"提醒策略调整 ({mode})", "\n".join(f"- {t}" for t in touched))
    if mode == "ack" and not local_only:
        try:
            result = manage_special_dates("ack", data_dir=_dd(), target=keyword, due_only=True)
        except ValueError:
            pass
        else:
            touched.append(result["title"])
    return touched


def run_heartbeat(stateless: bool = False, urgent_only: bool = False) -> tuple[bool, list[str]]:
    findings: list[str] = []

    if not stateless and not urgent_only:
        gres = run_memory_guard(sweep_done_today=False)
        sync_index(force=False)
        for alert in gres.get("alerts", []):
            findings.append(f"[记忆超限] {alert}")

    now = datetime.now()
    for a in scan_smart_deadlines(today=now.date(), urgent_only=urgent_only):
        line = f"[{a.cadence_tag}] {a.summary}"
        if a.butler_note:
            line += f"\n  ↳ {a.butler_note}"
        findings.append(line)

    base = _dd()
    alerts = collect_due_alerts(now.date(), data_dir=base)
    if urgent_only:
        alerts = [alert for alert in alerts if not alert["builtin"] and alert["delta"] == 0]
    if not stateless:
        alerts = claim_special_dates_alerts(alerts, now, data_dir=base)
        log_lines = [f"- {item}" for item in findings]
        if alerts:
            log_lines.append(f"- 重要日子与节日提醒共 {len(alerts)} 项")
        if log_lines:
            append_blackbox("Heartbeat 触发提醒", "\n".join(log_lines))
    if alerts:
        findings.append(format_special_dates_alerts(alerts, data_dir=base))
    return bool(findings), findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 智能阶梯临期心跳、每日晨报与动态调停器")
    parser.add_argument("--brief", action="store_true", help="生成并可选推送每日晨报（最近待办 + 临期阶梯项）")
    parser.add_argument("--urgent-only", action="store_true", help="仅触发 D-0/D-1 硬死线加密提醒（平时彻底静默）")
    parser.add_argument("--notify", action="store_true", help="有提醒或晨报时推送个人微信")
    parser.add_argument("--stateless", action="store_true", help="云端无状态运行（不写黑匣子与本地缓存）")
    parser.add_argument("--ack", metavar="KEYWORD", help="标记匹配条目「知道了」并停推")
    parser.add_argument("--mute", metavar="KEYWORD", help="标记匹配条目「不用盯了」并永久静默")
    parser.add_argument("--snooze", nargs=2, metavar=("KEYWORD", "YYYY-MM-DD"), help="暂缓提醒至指定日期")
    parser.add_argument("--defer", nargs=2, metavar=("KEYWORD", "YYYY-MM-DD"), help="将目标期限顺延至新日期")
    parser.add_argument("--ack-mail", metavar="KEYWORD", help="标记匹配的重要邮件跟进已处理闭环（同步消掉云端追问，传 all 全部消警）")
    parser.add_argument("--add-todo", metavar="TEXT", help="向 TODAY.md 近期待办规范追加一条易读事项")
    parser.add_argument("--due", default=None, help="配合 --add-todo 使用的目标日期 YYYY-MM-DD")
    parser.add_argument("--tier", choices=("hard", "soft"), default=None, help="配合 --add-todo 使用的硬/软目标级别")
    parser.add_argument("--local-todos", action="store_true", help="只读写本地待办列表，无同步或邮件操作")
    parser.add_argument("--list-todos", action="store_true", help="查看当前本地待办")
    parser.add_argument("--sync-change", action="store_true", help="定向同步待办/记忆到 GitHub 并推微信变动提醒")
    parser.add_argument("--skip-git", action="store_true", help="配合 --sync-change 仅发微信回执（供云端工作流使用）")
    parser.add_argument("--action", default="待办变动", help="变动类型（如：新增待办 / 调整提醒 / 新增记忆）")
    parser.add_argument("--detail", default="", help="自然口语化的变动摘要")
    args = parser.parse_args()

    if args.local_todos and (args.sync_change or args.brief or args.notify):
        parser.error("--local-todos 只支持本地待办操作")
    if args.list_todos:
        paths = (_local_todo_file(),) if args.local_todos else None
        print("\n".join(_extract_recent_todos(date.today(), paths=paths)) or "TODOS_EMPTY")
        return 0

    if args.add_todo:
        added = _add_todo_item(args.add_todo, due=args.due, tier=args.tier, path=_local_todo_file() if args.local_todos else None)
        print(f"todo_added={added}")
        if args.sync_change:
            ok, info = sync_memory_and_notify(args.action or "新增待办", args.detail or added, notify=True, skip_git=args.skip_git)
            print(f"sync_change: ok={ok} {info}")
            return 0 if ok else 1
        return 0

    if args.sync_change and not (args.ack or args.mute or args.snooze or args.defer or args.ack_mail):
        ok, info = sync_memory_and_notify(args.action, args.detail or "已更新待办清单", notify=True, skip_git=args.skip_git)
        print(f"sync_change: ok={ok} {info}")
        return 0 if ok else 1

    if args.ack_mail:
        if args.local_todos:
            if args.ack_mail.strip().casefold() in ("", "all", "*", "全部", "邮件"):
                parser.error("请填写具体邮件关键词")
            local_done = resolve_pending_followups(args.ack_mail, reason="user_ack", strict=True)
            print(f"ack_mail: local={len(local_done)}")
            return 0
        local_done = resolve_pending_followups(args.ack_mail, reason="user_ack")
        cloud_cnt = 0
        try:
            load_dotenv()
            proxy_base = os.environ.get("WECOM_PROXY_URL", "").strip().rstrip("/")
            mob_tok = os.environ.get("JARVIS_MOBILE_TOKEN", "").strip()
            if proxy_base and mob_tok and "/wecom" in proxy_base:
                import json as _json
                import urllib.request as _ureq

                ecs_root = proxy_base.split("/wecom", 1)[0]
                req = _ureq.Request(
                    f"{ecs_root}/mail-resolve",
                    data=_json.dumps({"keyword": args.ack_mail}, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {mob_tok}"},
                    method="POST",
                )
                with _ureq.build_opener(_ureq.ProxyHandler({})).open(req, timeout=5) as resp:
                    rdata = _json.loads(resp.read().decode("utf-8", errors="replace"))
                    cloud_cnt = int(rdata.get("resolved") or 0)
        except Exception:
            pass
        print(f"ack_mail: local={len(local_done)} cloud={cloud_cnt}")
        if args.sync_change:
            sync_memory_and_notify("邮件跟进已闭环", args.detail or f"已消掉「{args.ack_mail}」邮件追问", notify=True, skip_git=args.skip_git)
        return 0

    if args.ack:
        res = _update_item_tag(args.ack, "ack", local_only=args.local_todos)
        print(f"ack_updated={len(res)} " + ("; ".join(res) if res else "NO_MATCH"))
        if res and args.sync_change:
            sync_memory_and_notify("已确认停盯", args.detail or "; ".join(res), notify=True, skip_git=args.skip_git)
        return 0
    if args.mute:
        res = _update_item_tag(args.mute, "mute", local_only=args.local_todos)
        print(f"mute_updated={len(res)} " + ("; ".join(res) if res else "NO_MATCH"))
        if res and args.sync_change:
            sync_memory_and_notify("已取消盯盘", args.detail or "; ".join(res), notify=True, skip_git=args.skip_git)
        return 0
    if args.snooze:
        res = _update_item_tag(args.snooze[0], "snooze", args.snooze[1], local_only=args.local_todos)
        print(f"snooze_updated={len(res)} " + ("; ".join(res) if res else "NO_MATCH"))
        if res and args.sync_change:
            sync_memory_and_notify("已暂缓提醒", args.detail or f"{args.snooze[0]} 暂缓至 {args.snooze[1]}", notify=True, skip_git=args.skip_git)
        return 0
    if args.defer:
        res = _update_item_tag(args.defer[0], "defer", args.defer[1], local_only=args.local_todos)
        print(f"defer_updated={len(res)} " + ("; ".join(res) if res else "NO_MATCH"))
        if res and args.sync_change:
            sync_memory_and_notify("已顺延期限", args.detail or f"{args.defer[0]} 顺延至 {args.defer[1]}", notify=True, skip_git=args.skip_git)
        return 0

    if args.local_todos:
        parser.error("--local-todos 需要指定待办动作")

    if args.brief:
        body = build_morning_brief(mark_mail_reminded=bool(args.notify),
                                   record_special_dates=bool(args.notify and not args.stateless))
        print(body)
        if args.notify:
            ok, detail = send_wechat(f"{get_agent_display_name()} 每日晨报", body)
            print(f"wechat_push: ok={ok} detail={detail}")
        return 0

    should_notify, findings = run_heartbeat(stateless=args.stateless, urgent_only=args.urgent_only)
    if not should_notify:
        print("HEARTBEAT_OK")
        return 0

    body = "\n".join(f"• {item}" for item in findings)
    print("JARVIS_HEARTBEAT_ALERT:\n" + body)
    if args.notify:
        notice = "紧急死线加密提醒" if args.urgent_only else "智能临期提醒"
        title = f"{get_agent_display_name()} {notice}"
        ok, detail = send_wechat(title, body)
        print(f"wechat_push: ok={ok} detail={detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
