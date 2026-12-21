#!/usr/bin/env python3
r"""
Jarvis OS — 能力缺口自迭代侦察兵（Capability Scout）

当老板交代的事 Jarvis 当前没有对应执行能力时：
1. 先在前台坦白「现在还做不到给您 xxx」，并立即调用本脚本登记缺口；
2. 本脚本后台脱离进程，调用本机账号态调研模型评估可实现性（合规/成本/风控/最小落地路径）；
3. 结论写入 `memory/vault/capabilities.md`（能力缺口胶囊，同题 30 天内直接复用不重复调研），
   完整报告落 `logs/scout/`，并推送微信：可实现 → 给最小方案并问要不要动手；不可实现 → 一句话讲清卡在哪。

用法：
  py -3 scripts/capability_scout.py --task "帮我点外卖" [--gap "缺少外卖平台下单能力"]   # 登记并后台调研
  py -3 scripts/capability_scout.py --list                                                # 查看能力缺口台账
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from core.identity import get_agent_display_name, get_owner_title
from core.addressing import strip_address_prefix
from core.paths import get_data_dir, get_vault_dir
from app.brain_config import _find_codex_cmd
from app.game_guard import GameGuardActiveError, hidden_startupinfo, is_agy_auth_tripped, run_agy_sync
from app.http_providers import call_configured_text_brain_sync
from scripts.dream_consolidate import _call_codex_read_only
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.memory_guard import _refresh_vault_index, atomic_write_text  # noqa: E402
from scripts.notify_wechat import send_wechat  # noqa: E402

CAPSULE = ROOT_DIR / "memory" / "vault" / "capabilities.md"
_INIT_CAPSULE = CAPSULE
REPORT_DIR = ROOT_DIR / "logs" / "scout"
REUSE_DAYS = 30
RESEARCH_TIMEOUT_SEC = 600
CAPSULE_HEADER = (
    "# Capabilities Vault — 能力缺口与自迭代台账\n\n"
    "> 单胶囊硬上限：60 行 | 一事一行，同题覆盖更新；状态：调研中 / 可实现 / 部分可实现 / 暂不可实现 / 已上线。\n"
)
LINE_RE = re.compile(r"^- \[(\d{4}-\d{2}-\d{2}) \| ttl:[^\]]+\] \{(?P<id>[0-9a-f]{6})\} (?P<task>.+?) → (?P<status>[^：:]+)[：:]?(?P<rest>.*)$")
BG_WIN_FLAGS = 0x08000000 | 0x00000200 | 0x00004000  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | BELOW_NORMAL


def _task_id(task: str) -> str:
    norm = re.sub(r"[\s，,。！!？?、]+", "", strip_address_prefix(task.strip()).lower())
    norm = re.sub(r"^(帮我|给我|请|麻烦)+", "", norm)
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:6]


def _capsule() -> Path:
    if CAPSULE != _INIT_CAPSULE:
        return CAPSULE
    return get_vault_dir(get_data_dir(auto_bootstrap=False)) / "capabilities.md"


def _read_lines() -> list[str]:
    target = _capsule()
    if not target.exists():
        return CAPSULE_HEADER.rstrip("\n").splitlines()
    return target.read_text(encoding="utf-8", errors="replace").splitlines()


def _find(task_id: str) -> dict | None:
    for ln in _read_lines():
        m = LINE_RE.match(ln.strip())
        if m and m.group("id") == task_id:
            return {"date": m.group(1), "task": m.group("task"), "status": m.group("status").strip(), "rest": m.group("rest").strip()}
    return None


def _upsert(task_id: str, task: str, status: str, detail: str) -> None:
    today = date.today()
    ttl = (today + timedelta(days=180)).isoformat()
    detail = re.sub(r"\s+", " ", detail).strip()[:150]
    new_line = f"- [{today.isoformat()} | ttl:{ttl}] {{{task_id}}} {task[:40]} → {status}" + (f"：{detail}" if detail else "")
    lines = _read_lines()
    out, replaced = [], False
    for ln in lines:
        m = LINE_RE.match(ln.strip())
        if m and m.group("id") == task_id:
            out.append(new_line)
            replaced = True
        else:
            out.append(ln)
    if not replaced:
        out.append(new_line)
    # 严守单胶囊 60 行硬上限：超出时淘汰最早的旧记录，保留头部说明与最新条目
    if len(out) > 58:
        header = [ln for ln in out if not ln.startswith("- [")]
        items = [ln for ln in out if ln.startswith("- [")]
        out = header + items[-(58 - len(header)) :]
    atomic_write_text(_capsule(), "\n".join(out).rstrip() + "\n")
    try:
        _refresh_vault_index()
    except Exception:
        pass


def _research_prompt(task: str, gap: str) -> str:
    return (
        f"你是 {get_agent_display_name()} 的能力缺口调研员，只做调研评估，严禁修改任何文件、严禁执行下单/支付/对外发送等真实动作。\n"
        f"老板的需求：「{task}」\n"
        f"{get_agent_display_name()} 当前缺的能力：{gap or '尚无对应工具'}\n"
        "用户偏好：注重工程效率与强实用主义，零额外冗余成本优先，高度重视账号合规风控与资金数据安全。\n"
        "请联网核实当前（以最新公开资料为准）的官方接口、个人开发者可用性、合规与风控，给出专业判断。\n"
        "严格只输出以下四行（每行不超过 120 字，不要任何多余内容）：\n"
        "VERDICT: 可实现 | 部分可实现 | 暂不可实现（三选一）\n"
        "ONE_LINE: 一句话结论\n"
        "PLAN: 若可实现/部分可实现，给最小落地路径（需要老板提供什么、是否花钱、主要风险）；否则写 无\n"
        "WHY_NOT: 若暂不可实现或有硬限制，说清卡在哪（官方未开放/需企业资质/支付风控等）；否则写 无\n"
    )


def _call_research_model(prompt: str) -> str:
    exe = shutil.which("agy")
    if not exe:
        cand = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        exe = str(cand) if cand.exists() else None
    error = None
    if exe and not is_agy_auth_tripped()[0]:
        try:
            return _call_agy_research(exe, prompt)
        except GameGuardActiveError:
            raise
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            error = exc
    try:
        reply = call_configured_text_brain_sync(prompt, prefer_tier="research", timeout_sec=float(RESEARCH_TIMEOUT_SEC))
        if reply.strip():
            return reply
    except (RuntimeError, OSError, ValueError) as exc:
        error = exc
    if command := _find_codex_cmd():
        return _call_codex_read_only(command, prompt, timeout=float(RESEARCH_TIMEOUT_SEC), search=True)
    raise RuntimeError("调研没有可用模型或未收到有效响应。") from error


def _call_agy_research(exe: str, prompt: str) -> str:
    model = "Gemini 4 Carbon (High)"
    try:
        from app.model_sync import get_model_tiers

        tiers = get_model_tiers(force_refresh=False)
        if isinstance(tiers, dict):
            model = str(tiers.get("carbon_high") or model)
    except Exception:
        pass
    rc, out, err = run_agy_sync(
        [exe, "--output-format", "json", "--dangerously-skip-permissions", "--model", model],
        input_text=prompt,
        cwd=ROOT_DIR,
        timeout=float(RESEARCH_TIMEOUT_SEC),
    )
    if rc != 0:
        detail = err or out or f"exit={rc}"
        if "invalid model" in detail.lower():
            try:
                from app.model_sync import get_model_tiers

                get_model_tiers(force_refresh=True)
            except Exception:
                pass
        raise RuntimeError(detail[:200])
    try:
        data = json.loads(out)
        if not isinstance(data, dict):
            raise ValueError("agy 调研响应格式无效")
        if data.get("status") == "ERROR":
            raise RuntimeError(str(data.get("error") or "agy status=ERROR")[:200])
        resp_txt = str(data.get("response") or "").strip()
    except json.JSONDecodeError:
        resp_txt = out.strip()
    if not resp_txt:
        raise RuntimeError("调研模型返回空响应")
    return resp_txt


def _parse(report: str) -> dict[str, str]:
    res = {"VERDICT": "", "ONE_LINE": "", "PLAN": "", "WHY_NOT": ""}
    for key in res:
        m = re.search(rf"{key}\s*[:：]\s*(.+)", report)
        if m:
            res[key] = m.group(1).strip()
    v = res["VERDICT"]
    res["VERDICT"] = "部分可实现" if "部分" in v else ("暂不可实现" if "不可" in v else ("可实现" if "可实现" in v else "待定"))
    for key in ("PLAN", "WHY_NOT"):
        if res[key] in ("无", "无。", "N/A", "-"):
            res[key] = ""
    return res


def run_research(task_id: str, task: str, gap: str) -> int:
    try:
        report = _call_research_model(_research_prompt(task, gap))
    except Exception as exc:
        _upsert(task_id, task, "调研失败", f"{type(exc).__name__}: {str(exc)[:80]}（可让我稍后重试）")
        append_blackbox("能力缺口调研失败", f"- task: {task}\n- error: {exc}")
        send_wechat(get_agent_display_name(), f"{get_owner_title()}，「{task}」的可行性调研这次没跑通（{type(exc).__name__}），我会在您下次提起时重试。")
        return 1

    r = _parse(report)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rpt_file = REPORT_DIR / f"{date.today().isoformat()}_{task_id}.md"
    rpt_file.write_text(f"# 能力缺口调研：{task}\n\n- 缺口：{gap}\n- 时间：{datetime.now():%Y-%m-%d %H:%M}\n\n{report}\n", encoding="utf-8")

    detail = r["ONE_LINE"] or r["WHY_NOT"] or r["PLAN"]
    _upsert(task_id, task, r["VERDICT"], detail)
    append_blackbox("能力缺口调研完成", f"- task: {task}\n- verdict: {r['VERDICT']}\n- report: {rpt_file.relative_to(ROOT_DIR).as_posix()}")

    lines = [f"{get_owner_title()}，「{task}」的可行性调研有结论了：**{r['VERDICT']}**。"]
    if r["ONE_LINE"]:
        lines.append(r["ONE_LINE"])
    if r["VERDICT"] in ("可实现", "部分可实现") and r["PLAN"]:
        lines.append(f"落地路径：{r['PLAN']}")
        lines.append("要我动手搭，回一句「做」即可。")
    elif r["WHY_NOT"]:
        lines.append(f"卡点：{r['WHY_NOT']}")
    send_wechat(get_agent_display_name(), "\n".join(lines))
    return 0


def start_scout(task: str, gap: str = "") -> str:
    task = task.strip()
    if not task:
        raise ValueError("task 不能为空")
    tid = _task_id(task)
    hit = _find(tid)
    if hit and hit["status"] not in ("调研失败", "待调研"):
        try:
            age = (date.today() - datetime.strptime(hit["date"], "%Y-%m-%d").date()).days
        except ValueError:
            age = 999
        if hit["status"] == "调研中" and age <= 1:
            return f"scout_running id={tid}"
        if age <= REUSE_DAYS and hit["status"] != "调研中":
            return f"scout_cached id={tid} status={hit['status']} detail={hit['rest']}"

    _upsert(tid, task, "调研中", gap)
    jarvis_proc.popen(
        [sys.executable, str(Path(__file__).resolve()), f"--run={tid}", f"--task={task}", f"--gap={gap}"],
        cwd=str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=BG_WIN_FLAGS if sys.platform == "win32" else 0,
        startupinfo=hidden_startupinfo() if sys.platform == "win32" else None,
        start_new_session=sys.platform != "win32",
        close_fds=True,
    )
    append_blackbox("能力缺口登记并后台调研", f"- id: {tid}\n- task: {task}\n- gap: {gap}")
    return f"scout_started id={tid}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 能力缺口自迭代侦察兵")
    parser.add_argument("--task", default="", help="老板原始需求（口语原话即可）")
    parser.add_argument("--gap", default="", help="当前缺失的具体能力")
    parser.add_argument("--run", metavar="ID", help=argparse.SUPPRESS)
    parser.add_argument("--list", action="store_true", help="列出能力缺口台账")
    parser.add_argument("--record-only", action="store_true", help="只登记缺口，不启动调研或发送消息")
    args = parser.parse_args()

    if args.list:
        print("\n".join(ln for ln in _read_lines() if ln.startswith("- [")) or "CAPABILITY_GAPS_EMPTY")
        return 0
    if os.environ.get("JARVIS_MANAGED_TURN") == "1" and (args.run or not args.record_only):
        parser.error("管家会话仅可查看或登记本机草稿。")
    if args.run:
        return run_research(args.run, args.task, args.gap)
    if not args.task:
        parser.error("需要 --task")
    if args.record_only:
        task_id = _task_id(args.task)
        if not _find(task_id):
            _upsert(task_id, args.task, "待调研", args.gap)
        print(f"scout_recorded id={task_id}")
        return 0
    print(start_scout(args.task, args.gap))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
