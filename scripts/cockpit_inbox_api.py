"""Cockpit localhost inbox and public overview endpoints."""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from app.brain_config import resolve_brain_config_path, resolve_effective_slots_summary
from app.config import ENV_FILE
from app.tools import ATOMIC_TOOLS
from core import self_evolve, upstream_radar
from core.agy_quota import build_agy_quota_overview, get_cached_agy_quota
from core.arch_blueprint import get_process_arch_session, update_process_arch_prefs
from core.bootstrap import _instance_flags
from core.cockpit_overview import cockpit_brand_name, public_slots_overview
from core.isolation_guard import Ring0IntegrityGuard
from core.paths import get_data_dir, get_memory_dir, require_plain_path
from core.release_integrity import verify_release_manifest
from core.skill_governance import SkillProposalConflictError, decide_skill_proposal, list_skill_proposals
from core.skill_guides import MAX_GUIDE_IMAGE_BYTES, get_all_skill_guides, get_skill_guide, resolve_guide_image_path
from core.theme import resolve_theme
from core.tool_audit import recent_tool_calls
from core.user_theme import render_custom_cockpit_css

if TYPE_CHECKING:
    from scripts.cockpit_server import _CockpitRequestHandler

ROOT_DIR = Path(__file__).resolve().parent.parent
_PUBLIC_TOOL_NAMES = frozenset(tool.name for tool in ATOMIC_TOOLS)


def read_memory_tree_overview() -> dict[str, Any] | None:
    """Only counts and drawer names may appear in a locked or static overview."""
    raw = _drawer_snapshot()
    if raw is None:
        return None
    drawers = [{key: row[key] for key in ("drawer", "label", "entry_count") if key in row}
               for row in raw.get("drawers", []) if isinstance(row, Mapping)]
    return {"ready": bool(raw.get("ready", True)), "drawers": drawers, "count": len(drawers),
            "total_entries": sum(int(row.get("entry_count") or 0) for row in drawers)}


def _drawer_snapshot() -> dict[str, Any] | None:
    """若存在 `app/memory_tree.py`，零副作用读取记忆抽屉指针概览供总览舱展示。"""
    try:
        from app import memory_tree  # type: ignore[import-not-found]
    except Exception:
        return None

    has_active = getattr(memory_tree, "has_active_default_engine", None)
    get_eng = getattr(memory_tree, "get_default_engine", None)
    if callable(has_active) and callable(get_eng):
        try:
            if not has_active():
                return {"ready": True, "count": 0, "total_entries": 0, "drawers": []}
            drawers = get_eng().list_drawers()
            total_entries = sum(int(d.get("entry_count") or 0) for d in drawers if isinstance(d, Mapping))
            return {
                "ready": True,
                "count": len(drawers),
                "total_entries": total_entries,
                "drawers": drawers,
            }
        except Exception:
            pass

    for fn_name in (
        "get_drawer_overview",
        "get_memory_overview",
        "get_tree_overview",
        "get_overview",
        "summarize_drawers",
        "get_summary",
        "list_drawers",
    ):
        fn = getattr(memory_tree, fn_name, None)
        if callable(fn):
            try:
                raw = fn()
                if isinstance(raw, Mapping):
                    return dict(raw)
                if isinstance(raw, list):
                    return {"ready": True, "drawers": raw, "count": len(raw)}
            except Exception:
                continue
    return None


def build_onboarding_overview(data_dir: Path | None, *, brain_lit: bool, theme: str) -> dict[str, bool]:
    flags = _instance_flags(data_dir)
    veteran = theme == "sovereign" or (not flags["needs_onboarding"] and brain_lit)
    return dict(flags, brain_lit=brain_lit, veteran=veteran)


def next_reminder_time(data_dir: Path | None = None) -> str | None:
    """Return a local time, empty if none, or None when the store is unreadable."""
    from scripts.remind_ctl import list_reminders

    now = datetime.now().astimezone()
    upcoming = []
    try:
        for reminder in list_reminders(reminders_path=get_memory_dir(data_dir) / "reminders.json"):
            try:
                when = datetime.fromisoformat(str(reminder.get("fire_at") or "")).astimezone()
            except (OSError, OverflowError, ValueError):
                continue
            if when >= now:
                upcoming.append(when)
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    return min(upcoming).strftime("%H:%M") if upcoming else ""


def build_public_overview_payload(
    *,
    data_dir: Path | None = None,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
    quota_only: bool = False,
    activity_only: bool = False,
) -> dict[str, Any]:
    """构造免密只读概览快照，供前端对齐六档模型和剩余额度。"""
    if activity_only:
        return {
            "recent_tool_calls": recent_tool_calls(data_dir or get_data_dir(auto_bootstrap=False), _PUBLIC_TOOL_NAMES),
            "user_theme_css": render_custom_cockpit_css(data_dir, saved_only=True),
        }
    quota = build_agy_quota_overview(get_cached_agy_quota())
    if quota_only:
        return {"agy_quota": quota}
    ov = public_slots_overview(resolve_effective_slots_summary(config_path=config_path, env_path=env_path))
    theme = resolve_theme()
    out: dict[str, Any] = {
        "agent_name": cockpit_brand_name(live_server=True, data_dir=data_dir),
        "theme": theme,
        "user_theme_css": render_custom_cockpit_css(data_dir, saved_only=True),
        "onboarding": build_onboarding_overview(data_dir, brain_lit=bool(ov["any_provider_connected"]), theme=theme),
        "release_integrity": verify_release_manifest(ROOT_DIR),
        **ov,
        "next_reminder": next_reminder_time(data_dir),
        "recent_tool_calls": recent_tool_calls(data_dir or get_data_dir(auto_bootstrap=False), _PUBLIC_TOOL_NAMES),
        "agy_quota": quota,
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    mem_ov = read_memory_tree_overview()
    if mem_ov is not None:
        out["memory_tree"] = mem_ov
    return out


def _refresh_static_cockpit_html_safe(config_path: Path | None = None) -> None:
    """当正式大脑配置更新时，同步重新烘焙 `dashboard/jarvis_cockpit.html`，杜绝静态快照陈旧虚标。"""
    try:
        if config_path is not None and config_path.resolve() != resolve_brain_config_path().resolve():
            return
        from scripts.build_cockpit import build_cockpit

        build_cockpit()
    except Exception:
        pass


class CockpitInboxApi:
    def __init__(self, data_dir: Path, *, skill_data_dir: Path | None = None) -> None:
        self.data_dir = data_dir
        self.skill_data_dir = skill_data_dir
        self._scan_lock = threading.Lock()
        self._scan_error = False

    def _scanning(self) -> bool:
        return self._scan_lock.locked() or upstream_radar.is_radar_scan_running()

    def _scan(self, scan_github: bool) -> None:
        try:
            result = upstream_radar.scan_upstream_radar(
                data_dir=self.data_dir, scan_github=scan_github, include_github=scan_github, force=True,
            )
            self._scan_error = result["source_a"] == "failed" or result["source_b"] in ("failed", "backoff")
        except Exception:
            self._scan_error = True
        finally:
            self._scan_lock.release()

    def _start_scan(self, scan_github: bool) -> None:
        if self._scanning() or not self._scan_lock.acquire(blocking=False):
            return
        self._scan_error = False
        try:
            worker = threading.Thread(target=self._scan, args=(scan_github,), name="CockpitRadarScan", daemon=True)
            worker.start()
        except RuntimeError:
            self._scan_lock.release()
            raise

    def handle(self, request: _CockpitRequestHandler, path: str) -> bool:
        method = request.command
        if (method, path) not in (
            ("GET", "/api/radar/inbox"), ("POST", "/api/radar/scan"), ("POST", "/api/radar/decide"),
            ("GET", "/api/skills/proposals"), ("POST", "/api/skills/proposals"),
            ("POST", "/api/skills/proposals/decide"),
            ("GET", "/api/skills/guide"), ("GET", "/api/skills/guide-image"),
            ("GET", "/api/evolve/status"), ("POST", "/api/evolve/rollback"),
            ("GET", "/api/architecture/prefs"), ("POST", "/api/architecture/prefs"),
        ):
            return False
        if not request._check_host_and_origin(require_csrf_header=path != "/api/skills/guide-image"):
            return True
        if path == "/api/skills/guide-image":
            self._skill_guide_image(request)
            return True
        if path == "/api/skills/guide":
            self._skill_guide(request)
            return True
        if path == "/api/architecture/prefs":
            self._architecture_prefs(request)
            return True
        if method == "POST":
            initialized = request.server.auth.is_initialized()
            if path == "/api/evolve/rollback" and not initialized:
                request._send_json(403, {"ok": False, "error": "请先设置本机管理密码再回滚演进"})
                return True
            if path == "/api/skills/proposals/decide" and not initialized:
                request._send_json(403, {
                    "ok": False,
                    "error": "请先在配置中心设置管理密码后再审批挂载技能，或使用命令行 jarvis_ctl / skill_forge 审批",
                })
                return True
            if initialized and not request._require_unlocked():
                return True
            request.server.touch_activity(clear_window_closed=True)
            body = request._read_json_body()
            if body is None:
                return True

        if path.startswith("/api/evolve/"):
            try:
                if method == "GET":
                    status = self_evolve.evolution_status(repo_root=ROOT_DIR)
                    request._send_json(200 if status["ok"] else 503, status)
                else:
                    self._rollback_evolution(request, body)
            except (OSError, RuntimeError, ValueError):
                request._send_json(503, {"ok": False, "error": "演进记录暂不可用，请稍后再试"})
            return True

        try:
            if path == "/api/radar/inbox":
                items = upstream_radar.list_radar_items(data_dir=self.data_dir)
                request._send_json(200, {
                    "ok": True,
                    "items": items,
                    "unread_count": sum(item["status"] == "unread" for item in items),
                    "scanning": self._scanning(),
                    "scan_error": self._scan_error,
                })
            elif path == "/api/radar/scan":
                scan_github = body.get("scan_github", True)
                if type(scan_github) is not bool:
                    request._send_json(400, {"ok": False, "error": "巡检选项必须是布尔值"})
                else:
                    self._start_scan(scan_github)
                    request._send_json(202, {"ok": True, "scanning": True})
            elif path == "/api/radar/decide":
                self._decide(request, body)
            elif path == "/api/skills/proposals/decide":
                self._decide_skill_proposal(request, body)
            elif method == "GET":
                proposals = list_skill_proposals(data_dir=self.skill_data_dir)
                request._send_json(200, {
                    "ok": True,
                    "proposals": proposals,
                    "pending_count": sum(proposal["status"] == "pending" for proposal in proposals),
                })
            else:
                request._send_json(501, {"ok": False, "error": "技能提案暂未开放提交"})
        except (OSError, RuntimeError, ValueError):
            request._send_json(503, {"ok": False, "error": "收件箱暂不可用，请稍后再试"})
        return True

    def _skill_guide(self, request: _CockpitRequestHandler) -> None:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        lang = query.get("lang", ["zh-CN"])[0]
        if "skill_id" not in query:
            request._send_json(200, {"ok": True, "guides": get_all_skill_guides(lang, root_dir=ROOT_DIR)})
            return
        guide = get_skill_guide(query["skill_id"][0], lang, root_dir=ROOT_DIR)
        if guide is None:
            request._send_json(404, {"ok": False, "error": "未找到技能教程"})
            return
        request._send_json(200, {"ok": True, "guide": guide})

    def _skill_guide_image(self, request: _CockpitRequestHandler) -> None:
        referer = request.headers.get("Referer")
        if referer:
            try:
                source = urlsplit(referer)
                allowed = f"{source.scheme}://{source.netloc.lower()}" in request._allowed_origins()
            except ValueError:
                allowed = False
            if not allowed:
                request._send_json(403, {"ok": False, "error": "非法图片请求来源"})
                return
        query = parse_qs(urlsplit(request.path).query)
        try:
            step = int(query.get("step", [""])[0])
        except ValueError:
            request._send_json(400, {"ok": False, "error": "教程步骤必须为整数"})
            return
        skill_id = query.get("skill_id", [""])[0]
        image = resolve_guide_image_path(skill_id, step, root_dir=ROOT_DIR)
        if image is not None:
            path, mime = image
            try:
                with path.open("rb") as source_file:
                    info = os.fstat(source_file.fileno())
                    # Recheck the name and open handle in case the file was replaced.
                    if (
                        info.st_nlink == 1 and 1 <= info.st_size <= MAX_GUIDE_IMAGE_BYTES
                        and os.path.samestat(info, require_plain_path(path).stat())
                    ):
                        body = source_file.read(info.st_size)
                    else:
                        body = b""
            except (OSError, ValueError):
                body = b""
            if body:
                request.send_response(200)
                request.send_header("Content-Type", mime)
                request.send_header("Content-Length", str(len(body)))
                request.send_header("X-Content-Type-Options", "nosniff")
                request.send_header("Cache-Control", "no-cache")
                request.end_headers()
                request.wfile.write(body)
                return
        request._send_json(404, {"ok": False, "error": "未找到教程截图"})

    def _architecture_prefs(self, request: _CockpitRequestHandler) -> None:
        request.server.touch_activity(clear_window_closed=True)
        session = get_process_arch_session()
        if request.command == "POST":
            body = request._read_json_body()
            if body is None:
                return
            boot = request.headers.get("X-Cockpit-Arch-Boot")
            if boot is not None and boot != session["process_boot_id"]:
                request._send_json(409, {"ok": False, "error": "架构蓝图进程已重启"})
                return
            try:
                session["prefs"] = update_process_arch_prefs(body)
            except ValueError:
                request._send_json(400, {"ok": False, "error": "架构蓝图偏好字段或值无效"})
                return
        request._send_json(200, {"ok": True, **session})

    def _rollback_evolution(self, request: _CockpitRequestHandler, body: dict[str, Any]) -> None:
        digest = body.get("expected_diff_sha256")
        head = body.get("expected_head")
        session_id = body.get("expected_session_id")
        if body.get("confirmed") is not True:
            request._send_json(400, {"ok": False, "error": "请明确确认回滚"})
            return
        if (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head)
            or not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", session_id)
        ):
            request._send_json(400, {"ok": False, "error": "请提供待回滚演进的摘要、仓库版本与会话 ID"})
            return
        result = self_evolve.rollback_last_evolution(
            repo_root=ROOT_DIR,
            local_owner_confirmed=True,
            expected_diff_sha256=digest,
            expected_head=head,
            expected_session_id=session_id,
            ring0_guard=Ring0IntegrityGuard(ROOT_DIR),
        )
        request._send_json(200 if result["ok"] else 409, result)

    def _decide(self, request: _CockpitRequestHandler, body: dict[str, Any]) -> None:
        item_id = body.get("id")
        action = body.get("action")
        rev = body.get("expected_rev")
        if not isinstance(item_id, str) or not item_id or action not in ("accept", "snooze", "ignore"):
            request._send_json(400, {"ok": False, "error": "请提供雷达条目 ID 和有效操作"})
            return
        if rev is not None and (type(rev) is not int or rev < 1):
            request._send_json(400, {"ok": False, "error": "条目版本必须为正整数"})
            return
        try:
            item = upstream_radar.decide_radar_item(item_id, action, expected_rev=rev, data_dir=self.data_dir)
        except upstream_radar.RadarConflictError:
            request._send_json(409, {"ok": False, "error": "该条目已更新，请刷新后再操作"})
        except KeyError:
            request._send_json(404, {"ok": False, "error": "未找到该雷达条目"})
        else:
            request._send_json(200, {"ok": True, "item": item})

    def _decide_skill_proposal(self, request: _CockpitRequestHandler, body: dict[str, Any]) -> None:
        proposal_id = body.get("id")
        action = body.get("action")
        digest = body.get("expected_sha256")
        if not isinstance(proposal_id, str) or not proposal_id or action not in ("approve", "reject", "revoke_api"):
            request._send_json(400, {"ok": False, "error": "请提供技能提案 ID 和有效操作"})
            return
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            request._send_json(400, {"ok": False, "error": "请提供预览内容的 SHA-256"})
            return
        try:
            proposal = decide_skill_proposal(
                proposal_id, action, expected_sha256=digest, data_dir=self.skill_data_dir,
                share_with_api=body.get("share_with_api") is True,
            )
        except SkillProposalConflictError:
            request._send_json(409, {"ok": False, "error": "该提案已更新，请刷新后再审批"})
        except FileExistsError as exc:
            request._send_json(409, {"ok": False, "error": str(exc), "code": "skill_exists"})
        except KeyError:
            request._send_json(404, {"ok": False, "error": "未找到该技能提案"})
        except ValueError as exc:
            request._send_json(400, {"ok": False, "error": str(exc)})
        else:
            request._send_json(200, {"ok": True, "proposal": proposal})
