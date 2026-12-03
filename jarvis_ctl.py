#!/usr/bin/env python3
"""Jarvis OS 统一总控单入口 (`jarvis_ctl.py`).

高内聚收编全系统桌面与后台入口，彻底消除零散脚本拼凑：
- `hud`      ：优先经 Win32 鉴权命名管道秒级唤醒运行中的星核悬浮窗，未运行时静默拉起；
- `cockpit`  ：拉起原生感无地址栏全息总览桌面窗口（或管理本机守护服务）；
- `sentinel` ：启动/单次触发超轻量远程唤醒哨兵；
- `worker`   ：统一管控独立副业工坊守护进程；
- `evolve`   ：受控自迭代演进区创建、静态门禁审计、2FA 授权合入与一键原子回滚；
- `lineage`  ：命令行查看开发者签名状态、签发挑战或校验 2FA 动态码；
- `harden`   ：预览或提权部署 `jarvis-agent` 低权标准账户与 Ring-0 黄金密封核验；
- `build`    ：调用原生 `.pyd` 与独立防拆解发行包编译流水线。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
LEGACY_IPC_HOST = "127.0.0.1"
LEGACY_IPC_PORT = 47291


def resolve_gui_python() -> str:
    """Return a console-less pythonw for GUI components (dynamic discovery, no hardcoded paths)."""
    from core.paths import find_pythonw_gui

    return find_pythonw_gui()


def try_ipc_control_hud(
    action: str = "WAKE",
    *,
    pipe_name: str | None = None,
    token_path: Path | None = None,
    allow_legacy_fallback: bool = True,
) -> dict[str, Any]:
    """优先通过 Win32 鉴权命名管道向运行中的 HUD 发送控制指令；兼容旧版回环唤醒。"""
    act = (action or "WAKE").strip().upper()
    try:
        from core.ipc_bus import IpcBusClient

        client = IpcBusClient(pipe_name=pipe_name, token_path=token_path)
        if act == "STATUS":
            res = client.call("hud.status", {}, timeout=0.8)
            return {"ok": True, "via": "named_pipe", "result": res}
        res = client.call("hud.control", {"action": act}, timeout=0.8)
        return {"ok": True, "via": "named_pipe", "result": res}
    except Exception as pipe_exc:
        if not allow_legacy_fallback or act == "STATUS":
            return {"ok": False, "via": "named_pipe", "error": str(pipe_exc)}

    try:
        with socket.create_connection((LEGACY_IPC_HOST, LEGACY_IPC_PORT), timeout=0.35) as sock:
            sock.sendall((act + "\n").encode("utf-8"))
            resp = sock.recv(64)
            if resp.strip() == b"OK":
                return {"ok": True, "via": "legacy_tcp", "result": {"action": act}}
    except OSError as sock_exc:
        return {"ok": False, "via": "none", "error": str(sock_exc)}
    return {"ok": False, "via": "none", "error": "HUD not running"}


def spawn_detached_hud(*, hidden: bool = False, mode: str | None = None, hotkey: str | None = None) -> int:
    """在独立无黑框后台进程中拉起桌面悬浮窗。"""
    exe = resolve_gui_python()
    cmd = [exe, str(ROOT_DIR / "jarvis_ctl.py"), "hud", "--force-hud", "--foreground"]
    if hidden:
        cmd.append("--hidden")
    if mode:
        cmd.extend(["--mode", mode])
    if hotkey:
        cmd.extend(["--hotkey", hotkey])
    flags = (CREATE_NO_WINDOW | DETACHED_PROCESS) if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
    return int(proc.pid or 0)


def _cmd_hud(args: argparse.Namespace) -> int:
    action = str(args.action or "wake").strip().upper()
    if action == "WAKE" and not args.force_hud and not args.hidden:
        from core.bootstrap import is_onboarding_needed

        if is_onboarding_needed():
            from app.cockpit_window import open_cockpit

            info = open_cockpit()
            if args.json:
                print(json.dumps(info, ensure_ascii=False))
            return 0

    if args.foreground:
        from app import jarvis_hud

        hud_argv: list[str] = [str(ROOT_DIR / "app" / "jarvis_hud.py")]
        if args.hidden:
            hud_argv.append("--hidden")
        if args.mode:
            hud_argv.extend(["--mode", args.mode])
        if args.hotkey:
            hud_argv.extend(["--hotkey", args.hotkey])
        if args.idle_minutes is not None:
            hud_argv.extend(["--idle-minutes", str(args.idle_minutes)])
        orig_argv = sys.argv[:]
        try:
            sys.argv = hud_argv
            return int(jarvis_hud.main())
        finally:
            sys.argv = orig_argv

    if args.hidden:
        probe = try_ipc_control_hud("STATUS", allow_legacy_fallback=False)
        if probe["ok"]:
            if args.json:
                print(json.dumps({"ok": True, "status": "already_running", **probe}, ensure_ascii=False))
            return 0
        pid = spawn_detached_hud(hidden=True, mode=args.mode, hotkey=args.hotkey)
        if args.json:
            print(json.dumps({"ok": True, "status": "spawned_hidden", "pid": pid}, ensure_ascii=False))
        return 0

    ipc_res = try_ipc_control_hud(action)
    if ipc_res["ok"]:
        if args.json:
            print(json.dumps(ipc_res, ensure_ascii=False))
        return 0

    if action == "WAKE":
        pid = spawn_detached_hud(hidden=False, mode=args.mode, hotkey=args.hotkey)
        out = {"ok": True, "via": "spawned_new", "pid": pid}
        if args.json:
            print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.json:
        print(json.dumps(ipc_res, ensure_ascii=False))
    else:
        print(f"HUD 当前未运行（action={action}）：{ipc_res.get('error', '')}", file=sys.stderr)
    return 1


def _install_shortcuts(desktop: Path | None, start_menu: Path | None) -> None:
    """Create Unicode shell links using the user's actual Windows shell folders."""
    script = """
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$desktop = $env:JARVIS_LINK_DESKTOP
$menu = $env:JARVIS_LINK_MENU
if (!$desktop) { $desktop = $shell.SpecialFolders.Item('Desktop') }
if (!$menu) { $menu = $shell.SpecialFolders.Item('Programs') }
foreach ($folder in @($desktop, $menu)) {
    [void][IO.Directory]::CreateDirectory($folder)
    foreach ($item in @(@('Jarvis 助手', '启动Jarvis助手.vbs'), @('Jarvis 总览舱', '打开全息总览.vbs'))) {
        $link = $shell.CreateShortcut((Join-Path $folder ($item[0] + '.lnk')))
        $link.TargetPath = Join-Path $env:SystemRoot 'System32/wscript.exe'
        $link.Arguments = '//B "' + (Join-Path $env:JARVIS_LINK_ROOT $item[1]) + '"'
        $link.WorkingDirectory = $env:JARVIS_LINK_ROOT
        $link.IconLocation = (Join-Path $env:JARVIS_LINK_ROOT 'app/jarvis.ico') + ',0'
        $link.Save()
    }
}
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ, JARVIS_LINK_ROOT=str(ROOT_DIR),
               JARVIS_LINK_DESKTOP=str(desktop.resolve()) if desktop else "",
               JARVIS_LINK_MENU=str(start_menu.resolve()) if start_menu else "")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                   check=True, env=env, creationflags=CREATE_NO_WINDOW)


def _cmd_install(args: argparse.Namespace) -> int:
    from core.bootstrap import ensure_instance_initialized
    from core.paths import get_data_dir

    test_mode = os.environ.get("JARVIS_TEST_MODE") == "1"
    if test_mode and not (args.desktop_dir and args.start_menu_dir):
        print("Test install requires isolated desktop and start menu directories.", file=sys.stderr)
        return 2
    if test_mode and not os.environ.get("JARVIS_DATA_DIR", "").strip():
        data = args.desktop_dir.resolve().parent / "instance"
    else:
        data = get_data_dir(auto_bootstrap=False)
    if test_mode and data == ROOT_DIR:
        print("Test install requires a separate data directory.", file=sys.stderr)
        return 2
    if test_mode or not (ROOT_DIR / "memory" / "profile.md").is_file():
        ensure_instance_initialized(data)
    env_override = os.environ.get("JARVIS_ENV_FILE")
    env_path = Path(env_override) if env_override else (data if test_mode else ROOT_DIR) / ".env"
    if test_mode and env_path.resolve() == ROOT_DIR / ".env":
        print("Test install requires an isolated environment file.", file=sys.stderr)
        return 2
    env_path.parent.mkdir(parents=True, exist_ok=True)
    template = (ROOT_DIR / ".env.example").read_bytes()
    try:
        with env_path.open("xb") as stream:
            stream.write(template)
    except FileExistsError:
        pass
    _install_shortcuts(args.desktop_dir, args.start_menu_dir)
    if args.no_launch or test_mode:
        return 0
    return main(["hud"])


def _cmd_cockpit(args: argparse.Namespace) -> int:
    if args.rebuild:
        from scripts.build_cockpit import build_cockpit

        out_path = build_cockpit()
        if args.json:
            print(json.dumps({"ok": True, "rebuilt": str(out_path)}, ensure_ascii=False))
        else:
            print(f"已刷新静态总览：{out_path}")
        if args.rebuild_only:
            return 0

    if args.serve_only:
        from scripts import cockpit_server

        orig_argv = sys.argv[:]
        try:
            sys.argv = [str(ROOT_DIR / "scripts" / "cockpit_server.py"), "--serve-only", "--port", str(args.port)]
            return int(cockpit_server.main())
        finally:
            sys.argv = orig_argv

    from app.cockpit_window import open_cockpit

    info = open_cockpit(port=args.port)
    if args.json:
        print(json.dumps(info, ensure_ascii=False))
    return 0


def _cmd_sentinel(args: argparse.Namespace) -> int:
    from scripts import wake_sentinel

    if args.wake_once:
        res = wake_sentinel.execute_wake_full()
        print(json.dumps(res, ensure_ascii=False, indent=2 if not args.json else None))
        return 0 if res.get("ok") else 1

    if args.foreground:
        return int(wake_sentinel.main())

    exe = resolve_gui_python()
    flags = (CREATE_NO_WINDOW | DETACHED_PROCESS) if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        [exe, str(ROOT_DIR / "jarvis_ctl.py"), "sentinel", "--foreground"],
        cwd=str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
    out = {"ok": True, "status": "sentinel_background_started", "pid": int(proc.pid or 0)}
    print(json.dumps(out, ensure_ascii=False) if args.json else f"唤醒哨兵已在后台启动 (pid={out['pid']})。")
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    rest = list(args.worker_args or [])
    if rest and rest[0] == "--":
        rest = rest[1:]
    if not rest:
        rest = ["status"]

    if rest[0] == "daemon":
        daemon_py = ROOT_DIR / "worker" / "daemon.py"
        proc = subprocess.run([sys.executable, str(daemon_py), *rest[1:]], cwd=str(ROOT_DIR))
        return int(proc.returncode)

    ctl_py = ROOT_DIR / "scripts" / "worker_ctl.py"
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        [sys.executable, str(ctl_py), *rest],
        cwd=str(ROOT_DIR),
        creationflags=creationflags,
    )
    return int(proc.returncode)


def _cmd_evolve(args: argparse.Namespace) -> int:
    from core.isolation_guard import Ring0IntegrityGuard
    from core.self_evolve import (
        audit_evolution_diff,
        create_evolution_session,
        discard_evolution_session,
        promote_evolution,
        rollback_last_evolution,
    )

    sub_act = args.evolve_cmd
    if sub_act == "list":
        sess_dir = ROOT_DIR / "workspace" / "evolve_wt" / ".sessions"
        items: list[dict[str, Any]] = []
        if sess_dir.is_dir():
            for fp in sorted(sess_dir.glob("*.json")):
                try:
                    items.append(json.loads(fp.read_text(encoding="utf-8")))
                except Exception:
                    pass
        print(json.dumps({"ok": True, "sessions": items}, ensure_ascii=False, indent=2))
        return 0

    if sub_act == "create":
        meta = create_evolution_session(goal=args.goal)
        print(json.dumps({"ok": True, **dict(meta)}, ensure_ascii=False, indent=2))
        return 0

    if sub_act == "audit":
        wt = Path(args.target)
        if not wt.is_dir():
            wt = ROOT_DIR / "workspace" / "evolve_wt" / args.target
        rep = audit_evolution_diff(wt, run_tests=not args.no_tests)
        print(json.dumps(dict(rep), ensure_ascii=False, indent=2))
        return 0 if rep["allowed"] else 1

    if sub_act == "promote":
        res = promote_evolution(
            args.session_id,
            auth_proof=args.auth,
            expected_diff_sha256=args.diff_sha256 or None,
            ring0_guard=Ring0IntegrityGuard(),
        )
        print(json.dumps(dict(res), ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if sub_act == "rollback":
        res = rollback_last_evolution(ring0_guard=Ring0IntegrityGuard())
        print(json.dumps(dict(res), ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if sub_act == "discard":
        discard_evolution_session(args.session_id)
        print(json.dumps({"ok": True, "discarded": args.session_id}, ensure_ascii=False))
        return 0

    return 1


def _cmd_lineage(args: argparse.Namespace) -> int:
    from core import lineage

    if getattr(args, "authorize_enroll", None) is not None:
        chal_arg = str(args.authorize_enroll or args.proof or "").strip()
        ok, res_str = lineage.authorize_enrollment_with_local_root(chal_arg)
        if args.json:
            payload = {"ok": ok, "auth_seal": res_str} if ok else {"ok": False, "error": res_str}
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(res_str)
        return 0 if ok else 1

    act = args.lineage_cmd
    if act == "authorize-enroll":
        ok, res_str = lineage.authorize_enrollment_with_local_root(args.proof)
        if args.json:
            payload = {"ok": ok, "auth_seal": res_str} if ok else {"ok": False, "error": res_str}
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(res_str)
        return 0 if ok else 1

    if act == "status":
        st = lineage.get_lineage_status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            bound_txt = "已绑定动态口令验证器" if st["totp_bound"] else "尚未绑定"
            ver_txt = "已激活（纯内存态）" if st["creator_verified"] else "未激活"
            print(
                f"签名状态：{st['lineage_label']}\n"
                f"2FA 验证器：{bound_txt} | 开发者共鸣会话：{ver_txt}"
            )
        return 0

    if act == "challenge":
        chal = lineage.issue_genesis_challenge()
        print(json.dumps({"ok": True, "challenge": chal}, ensure_ascii=False) if args.json else chal)
        return 0

    if act == "verify":
        ok, msg = lineage.verify_creator_code(args.proof)
        if args.json:
            print(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))
        else:
            print(msg)
        return 0 if ok else 1

    if act == "revoke":
        lineage.revoke_creator_session()
        print(json.dumps({"ok": True}, ensure_ascii=False) if args.json else "已结束内存中的开发者共鸣会话。")
        return 0

    return 1


def _cmd_harden(args: argparse.Namespace) -> int:
    from core.isolation_guard import Ring0IntegrityGuard, provision_low_priv_agent_account

    if args.reseal_ring0:
        guard = Ring0IntegrityGuard()
        verdict = guard.sync_host_baseline()
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 0

    if args.verify_ring0:
        guard = Ring0IntegrityGuard()
        verdict = guard.ensure_initialized() if args.init_if_missing else guard.verify_and_restore(restore=True)
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 0 if verdict.get("seal_valid") else 1

    res = provision_low_priv_agent_account(dry_run=not args.apply, username=args.username)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        mode_s = "真实提权配置" if args.apply else "安全预览 (dry-run)"
        print(f"=== 低权执行账户加固 [{mode_s}] (is_admin={res['is_admin']}) ===")
        if res.get("error"):
            print(f"提示：{res['error']}")
        for c in res.get("commands", []):
            print(f"  $ {c}")
    return 0 if res.get("ok") else 1


def _cmd_build(args: argparse.Namespace) -> int:
    from scripts import build_native_core

    fwd: list[str] = ["--target", args.target]
    if args.module:
        fwd.extend(["--module", args.module])
    if args.output_dir:
        fwd.extend(["--output-dir", args.output_dir])
    if args.apply:
        fwd.append("--apply")
    if args.json:
        fwd.append("--json")
    return int(build_native_core.main(fwd))


def _cmd_update(args):
    from core.updater import apply_update, check_for_updates
    result = apply_update() if args.apply else check_for_updates()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result.get("error") or result.get("message") or result.get("remote_message")
              or ("Update applied" if args.apply else "Up to date"))
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jarvis_ctl",
        description="Jarvis OS 统一高内聚单入口总控器",
    )
    sub = parser.add_subparsers(dest="subcmd")

    update = sub.add_parser("update", help="Check or apply a public update")
    mode = update.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    update.add_argument("--json", action="store_true")

    p_install = sub.add_parser("install", help="初始化本机实例并创建桌面与开始菜单快捷方式")
    p_install.add_argument("--no-launch", action="store_true")
    p_install.add_argument("--desktop-dir", type=Path)
    p_install.add_argument("--start-menu-dir", type=Path)

    # 1. hud
    p_hud = sub.add_parser("hud", help="唤醒/控制或后台拉起桌面 3D 星核悬浮窗")
    p_hud.add_argument(
        "action",
        nargs="?",
        default="wake",
        choices=["wake", "deck", "reset", "quit", "status"],
        help="控制动作（默认 wake：优先走鉴权命名管道秒唤醒）",
    )
    p_hud.add_argument("--hidden", action="store_true", help="静默启动至后台托盘")
    p_hud.add_argument("--force-hud", action="store_true", help="直接唤醒助手并跳过首次引导")
    p_hud.add_argument("--foreground", action="store_true", help="在当前进程直接承载 HUD 主循环")
    p_hud.add_argument("--mode", default="", help="可选初始路由模式")
    p_hud.add_argument("--hotkey", default="", help="可选全局唤醒快捷键")
    p_hud.add_argument("--idle-minutes", type=float, default=None, help="闲置收口分钟数")
    p_hud.add_argument("--json", action="store_true", help="输出 JSON")

    # 2. cockpit
    p_ck = sub.add_parser("cockpit", help="拉起原生感无地址栏全息总览桌面窗口")
    p_ck.add_argument("--port", type=int, default=47295, help="本机守护服务端口（默认 47295）")
    p_ck.add_argument("--serve-only", action="store_true", help="仅后台运行本机守护服务不弹窗")
    p_ck.add_argument("--rebuild", action="store_true", help="同步刷新静态预览 HTML")
    p_ck.add_argument("--rebuild-only", action="store_true", help="仅刷新静态 HTML 后退出")
    p_ck.add_argument("--json", action="store_true", help="输出 JSON")

    # 3. sentinel
    p_sn = sub.add_parser("sentinel", help="启动或单次触发远程唤醒哨兵")
    p_sn.add_argument("--foreground", action="store_true", help="前台运行长轮询守护")
    p_sn.add_argument("--wake-once", action="store_true", help="立即执行一次本地满血唤醒自检")
    p_sn.add_argument("--json", action="store_true", help="输出 JSON")

    # 4. worker
    p_wk = sub.add_parser("worker", help="管控独立副业工坊分身（透传 status/start/stop/daemon 等）")
    p_wk.add_argument("worker_args", nargs=argparse.REMAINDER, help="副业工坊子参数")

    # 5. evolve
    p_ev = sub.add_parser("evolve", help="受控自迭代演进区审计、2FA 放行合入与一键回滚")
    ev_sub = p_ev.add_subparsers(dest="evolve_cmd", required=True)
    ev_sub.add_parser("list", help="列出全部自迭代会话")
    ev_cr = ev_sub.add_parser("create", help="创建独立 git worktree 自迭代分支")
    ev_cr.add_argument("--goal", required=True, help="本次自迭代演进目标")
    ev_au = ev_sub.add_parser("audit", help="对演进会话执行 Ring-0 门禁、AST 静态扫描与隔离单测")
    ev_au.add_argument("target", help="session_id 或 worktree 路径")
    ev_au.add_argument("--no-tests", action="store_true", help="仅跑静态门禁与 AST 审计")
    ev_pr = ev_sub.add_parser("promote", help="经手机 2FA 或门禁令牌核验后原子合入主仓")
    ev_pr.add_argument("session_id", help="演进会话 ID")
    ev_pr.add_argument("--auth", required=True, help="6 位手机 2FA 动态码 / jseal1: / cgk1:")
    ev_pr.add_argument("--diff-sha256", default="", help="可选锁定预期 diff_sha256")
    ev_sub.add_parser("rollback", help="一键原子回滚最近一次合入的演进变更")
    ev_rm = ev_sub.add_parser("discard", help="丢弃并清理指定演进沙箱分支")
    ev_rm.add_argument("session_id", help="演进会话 ID")

    # 6. lineage
    p_ln = sub.add_parser("lineage", help="开发者身份校验状态查询与命令行验证")
    p_ln.add_argument(
        "lineage_cmd",
        nargs="?",
        default="status",
        choices=["status", "challenge", "authorize-enroll", "verify", "revoke"],
        help="校验子动作（默认 status）",
    )
    p_ln.add_argument("proof", nargs="?", default="", help="verify/authorize-enroll 时传入的 6 位码、挑战码或 jseal1: 凭证")
    p_ln.add_argument(
        "--authorize-enroll",
        dest="authorize_enroll",
        nargs="?",
        const="",
        default=None,
        metavar="CHALLENGE",
        help="使用本机私有根私钥保险箱对挑战码签发首次绑定 jseal1: 授权印章",
    )
    p_ln.add_argument("--json", action="store_true", help="输出 JSON")

    # 7. harden
    p_hd = sub.add_parser("harden", help="低权执行账户 ACL 加固与 Ring-0 黄金密封核验")
    p_hd.add_argument("--apply", action="store_true", help="管理员令牌下真实执行账户与 icacls 配置")
    p_hd.add_argument("--username", default="jarvis-agent", help="低权执行账户名")
    p_hd.add_argument("--verify-ring0", action="store_true", help="执行一次 Ring-0 DPAPI 黄金密封完整性核验")
    p_hd.add_argument("--reseal-ring0", action="store_true", help="将本机主人手动定制的准则文件同步重签为 Ring-0 黄金基准")
    p_hd.add_argument("--init-if-missing", action="store_true", help="若 Ring-0 密封尚未建档则初始化")
    p_hd.add_argument("--json", action="store_true", help="输出 JSON")

    # 8. build
    p_bd = sub.add_parser("build", help="原生 .pyd 机密扩展编译与独立防拆解打包")
    p_bd.add_argument(
        "--target",
        choices=["doctor", "pyd", "standalone", "all"],
        default="doctor",
        help="构建目标（默认 doctor 预览）",
    )
    p_bd.add_argument("--module", default="", help="指定单个核心模块（如 core/lineage.py）")
    p_bd.add_argument("--output-dir", default="", help="输出目录")
    p_bd.add_argument("--apply", action="store_true", help="真实执行编译")
    p_bd.add_argument("--json", action="store_true", help="输出 JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        raw_args = ["hud", "wake"]

    parser = build_parser()
    args = parser.parse_args(raw_args)

    dispatch = {
        "update": _cmd_update,
        "install": _cmd_install,
        "hud": _cmd_hud,
        "cockpit": _cmd_cockpit,
        "sentinel": _cmd_sentinel,
        "worker": _cmd_worker,
        "evolve": _cmd_evolve,
        "lineage": _cmd_lineage,
        "harden": _cmd_harden,
        "build": _cmd_build,
    }
    handler = dispatch.get(args.subcmd)
    if handler is None:
        parser.print_help()
        return 1
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
