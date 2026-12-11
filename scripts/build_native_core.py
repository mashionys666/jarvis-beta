#!/usr/bin/env python3
"""Jarvis OS — 原生二进制扩展编译与独立防拆解打包流水线 (`scripts/build_native_core.py`).

核心职责：
1. 本机 C 工具链与构建环境全景体检 (`probe_native_toolchain`)：
   - 自动探测 PATH 中的 `cl.exe`、`vswhere.exe` 定位的 Visual Studio MSVC (`vcvars64.bat` + `cl.exe`)、以及 `gcc`；
   - 自动核对当前 Python 解释器的 C 头文件 (`Python.h`)、静态导入库 (`pythonXY.lib`)、`nuitka` / `zstandard` / `Cython` 就绪状态。
2. 核心安全模块原生 `.pyd` 编译构建器 (`build_pyd_command`)：
   - 将 `core/lineage.py`、`core/isolation_guard.py`、`core/self_evolve.py` 编译为无源码字面量、剥离 docstring 的原生机器码扩展。
3. 独立桌面发行版打包器 (`build_standalone_command`)：
   - 将统一总控入口 `jarvis_ctl.py` 编译为 `dist/Jarvis/` 独立无黑框发行目录
     (`Nuitka --standalone --windows-console-mode=disable --enable-plugin=tk-inter --nofollow-import-to=pytest,unittest --python-flag=no_docstrings`)。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import sysconfig
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from core.paths import JARVIS_CTL

CREATE_NO_WINDOW = 0x08000000

CORE_SECRET_MODULES: tuple[str, ...] = (
    "core/lineage.py",
    "core/isolation_guard.py",
    "core/self_evolve.py",
)
DEFAULT_BUILD_PYD_DIR = ROOT_DIR / "build" / "native_pyd"
DEFAULT_DIST_DIR = ROOT_DIR / "dist"
DEFAULT_ENTRY_SCRIPT = ROOT_DIR / JARVIS_CTL
DEFAULT_ICON_PATH = ROOT_DIR / "app" / "jarvis.ico"


def _has_python_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        return False


def _discover_msvc_via_vswhere() -> dict[str, str]:
    """通过官方 `vswhere.exe` 或常见安装盘探测 Visual Studio C++ x64 编译器路径。"""
    result = {"vs_install_dir": "", "vcvars64": "", "cl_exe": ""}
    if sys.platform != "win32":
        return result

    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(pf86) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    vs_dirs: list[Path] = []

    if vswhere.is_file():
        try:
            proc = jarvis_proc.run(
                [
                    str(vswhere),
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6.0,
                creationflags=CREATE_NO_WINDOW,
            )
            out = (proc.stdout or "").strip()
            for line in out.splitlines():
                cand = Path(line.strip())
                if cand.is_dir():
                    vs_dirs.append(cand)
        except Exception:
            pass

    for fallback_root in (
        Path(r"C:\Program Files\Microsoft Visual Studio"),
        Path(r"C:\Program Files (x86)\Microsoft Visual Studio"),
        Path(r"D:\study\software\Visual_Studio"),
    ):
        if fallback_root.is_dir():
            vs_dirs.append(fallback_root)
            for sub in fallback_root.glob("*/*"):
                if sub.is_dir():
                    vs_dirs.append(sub)

    for vs_dir in vs_dirs:
        vcvars = vs_dir / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
        if not vcvars.is_file():
            continue
        result["vs_install_dir"] = str(vs_dir)
        result["vcvars64"] = str(vcvars)
        msvc_tools_root = vs_dir / "VC" / "Tools" / "MSVC"
        if msvc_tools_root.is_dir():
            cl_cands = sorted(msvc_tools_root.glob("*/bin/Hostx64/x64/cl.exe"), reverse=True)
            if cl_cands:
                result["cl_exe"] = str(cl_cands[0])
        break

    return result


def probe_native_toolchain() -> dict[str, Any]:
    """探测本机 C 编译器、Python 开发头文件与 Nuitka 构建链就绪状态。"""
    cl_in_path = shutil.which("cl") or ""
    gcc_in_path = shutil.which("gcc") or ""
    msvc_info = _discover_msvc_via_vswhere()

    active_compiler = ""
    compiler_path = ""
    if cl_in_path:
        active_compiler = "msvc"
        compiler_path = cl_in_path
    elif msvc_info["cl_exe"]:
        active_compiler = "msvc"
        compiler_path = msvc_info["cl_exe"]
    elif gcc_in_path:
        active_compiler = "mingw64" if sys.platform == "win32" else "gcc"
        compiler_path = gcc_in_path

    inc_dir = Path(sysconfig.get_paths().get("include") or "")
    python_h = inc_dir / "Python.h"
    py_base = Path(sys.base_prefix)
    py_ver_nodot = f"{sys.version_info.major}{sys.version_info.minor}"
    py_lib = py_base / "libs" / f"python{py_ver_nodot}.lib"

    has_nuitka = _has_python_module("nuitka")
    has_zstd = _has_python_module("zstandard")
    has_cython = _has_python_module("Cython")

    missing_items: list[str] = []
    if not active_compiler:
        missing_items.append("C 编译器（未检测到 MSVC cl.exe 或 gcc）")
    if not python_h.is_file():
        missing_items.append(f"Python 开发头文件缺失（{python_h}）")
    if not has_nuitka:
        missing_items.append("Nuitka 编译器包未安装（可执行 `py -3 -m pip install nuitka zstandard`）")

    return {
        "ok": True,
        "ready_to_compile": bool(active_compiler and python_h.is_file() and has_nuitka),
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "python_h_exists": python_h.is_file(),
        "python_lib_exists": py_lib.is_file() if sys.platform == "win32" else True,
        "compiler_backend": active_compiler or "none",
        "compiler_path": compiler_path,
        "msvc": msvc_info,
        "gcc_path": gcc_in_path,
        "has_nuitka": has_nuitka,
        "has_zstandard": has_zstd,
        "has_cython": has_cython,
        "core_modules": list(CORE_SECRET_MODULES),
        "entry_script_exists": DEFAULT_ENTRY_SCRIPT.is_file(),
        "missing_requirements": missing_items,
    }


def build_pyd_command(
    module_rel_path: str,
    *,
    output_dir: Path | str = DEFAULT_BUILD_PYD_DIR,
    compiler_backend: str = "auto",
    python_exe: str | None = None,
) -> list[str]:
    """构造将单个机密核心模块（如 `core/lineage.py`）编译为原生 `.pyd` 的标准 Nuitka 命令。"""
    norm_rel = module_rel_path.replace("\\", "/").lstrip("./")
    src_path = (ROOT_DIR / norm_rel).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"待编译模块不存在：{src_path}")

    out_root = Path(output_dir).resolve()
    sub_pkg = Path(norm_rel).parent.as_posix()
    target_out = (out_root / sub_pkg).resolve() if sub_pkg and sub_pkg != "." else out_root

    py = python_exe or sys.executable
    cmd = [
        py,
        "-m",
        "nuitka",
        "--module",
        str(src_path),
        f"--output-dir={target_out}",
        "--no-pyi-file",
        "--remove-output",
        "--nofollow-import-to=pytest,unittest",
        "--python-flag=no_docstrings",
    ]
    if sys.platform == "win32":
        if compiler_backend in ("msvc", "auto"):
            cmd.append("--msvc=latest")
        elif compiler_backend == "mingw64":
            cmd.append("--mingw64")
    return cmd


def build_standalone_command(
    *,
    entry_script: Path | str = DEFAULT_ENTRY_SCRIPT,
    output_dir: Path | str = DEFAULT_DIST_DIR,
    compiler_backend: str = "auto",
    python_exe: str | None = None,
) -> list[str]:
    """构造将统一入口 `jarvis_ctl.py` 编译为 `dist/Jarvis/` 独立原生发行目录的标准 Nuitka 命令。"""
    entry = Path(entry_script).resolve()
    out_root = Path(output_dir).resolve()
    py = python_exe or sys.executable

    cmd = [
        py,
        "-m",
        "nuitka",
        "--standalone",
        "--windows-console-mode=disable",
        "--enable-plugin=tk-inter",
        "--nofollow-import-to=pytest,unittest",
        "--python-flag=no_docstrings",
        "--assume-yes-for-downloads",
        "--output-filename=Jarvis.exe",
        f"--output-dir={out_root}",
    ]
    if DEFAULT_ICON_PATH.is_file() and sys.platform == "win32":
        cmd.append(f"--windows-icon-from-ico={DEFAULT_ICON_PATH.resolve()}")
    if sys.platform == "win32":
        if compiler_backend in ("msvc", "auto"):
            cmd.append("--msvc=latest")
        elif compiler_backend == "mingw64":
            cmd.append("--mingw64")
    cmd.append(str(entry))
    return cmd


def generate_build_plan(
    *,
    target: str = "all",
    module_filter: str = "",
    output_dir: Path | str | None = None,
) -> dict[str, Any]:
    """生成完整环境体检 + 精确构建命令计划（默认 dry-run 零耗时安全预览）。"""
    probe = probe_native_toolchain()
    backend = probe["compiler_backend"] if probe["compiler_backend"] != "none" else "auto"

    selected_modules = (
        [module_filter]
        if module_filter
        else list(CORE_SECRET_MODULES)
    )

    pyd_cmds: list[dict[str, Any]] = []
    if target in ("all", "pyd"):
        pyd_out = Path(output_dir).resolve() if output_dir else DEFAULT_BUILD_PYD_DIR
        for mod in selected_modules:
            pyd_cmds.append(
                {
                    "module": mod,
                    "cmd": build_pyd_command(mod, output_dir=pyd_out, compiler_backend=backend),
                }
            )

    standalone_cmd: list[str] = []
    if target in ("all", "standalone"):
        dist_out = Path(output_dir).resolve() if output_dir else DEFAULT_DIST_DIR
        standalone_cmd = build_standalone_command(
            entry_script=DEFAULT_ENTRY_SCRIPT,
            output_dir=dist_out,
            compiler_backend=backend,
        )

    return {
        "ok": True,
        "dry_run": True,
        "target": target,
        "toolchain": probe,
        "pyd_builds": pyd_cmds,
        "standalone_build": {
            "dist_bundle_dir": str((Path(output_dir).resolve() if output_dir else DEFAULT_DIST_DIR) / "Jarvis"),
            "cmd": standalone_cmd,
        },
    }


def execute_native_build(
    *,
    target: str = "pyd",
    module_filter: str = "",
    output_dir: Path | str | None = None,
    timeout_sec: float = 900.0,
) -> dict[str, Any]:
    """在 `--apply` 显式开启且工具链齐备时执行原生编译（编译后同步整理 `jarvis_ctl.dist` -> `dist/Jarvis`）。"""
    plan = generate_build_plan(target=target, module_filter=module_filter, output_dir=output_dir)
    tc = plan["toolchain"]
    if not tc["ready_to_compile"]:
        return {
            "ok": False,
            "dry_run": False,
            "error": "原生编译前置依赖尚未齐备：" + "；".join(tc["missing_requirements"]),
            "plan": plan,
        }

    executed: list[dict[str, Any]] = []
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0

    if target in ("pyd", "all"):
        for item in plan["pyd_builds"]:
            proc = jarvis_proc.run(
                item["cmd"],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                creationflags=creationflags,
            )
            executed.append(
                {
                    "step": f"pyd:{item['module']}",
                    "returncode": proc.returncode,
                    "tail": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1200:],
                }
            )
            if proc.returncode != 0:
                return {"ok": False, "dry_run": False, "executed": executed}

    if target in ("standalone", "all") and plan["standalone_build"]["cmd"]:
        dist_root = Path(output_dir).resolve() if output_dir else DEFAULT_DIST_DIR
        dist_root.mkdir(parents=True, exist_ok=True)
        proc = jarvis_proc.run(
            plan["standalone_build"]["cmd"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=creationflags,
        )
        raw_dist = dist_root / "jarvis_ctl.dist"
        clean_dist = dist_root / "Jarvis"
        if proc.returncode == 0 and raw_dist.is_dir():
            if clean_dist.exists():
                shutil.rmtree(clean_dist, ignore_errors=True)
            raw_dist.rename(clean_dist)
        executed.append(
            {
                "step": "standalone:Jarvis.exe",
                "returncode": proc.returncode,
                "bundle_dir": str(clean_dist),
                "tail": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1200:],
            }
        )
        if proc.returncode != 0:
            return {"ok": False, "dry_run": False, "executed": executed}

    return {"ok": True, "dry_run": False, "executed": executed, "toolchain": tc}


def format_human_report(plan: dict[str, Any]) -> str:
    tc = plan["toolchain"]
    lines = [
        "=== Jarvis OS 原生编译与防拆解打包体检报告 ===",
        f"- Python 运行时: {tc['python_version']} ({tc['python_executable']})",
        f"- Python.h 头文件: {'已就绪' if tc['python_h_exists'] else '缺失'} | 静态导入库: {'已就绪' if tc['python_lib_exists'] else '缺失'}",
        f"- C 编译器后端: {tc['compiler_backend']} ({tc['compiler_path'] or '未找到'})",
        f"- Nuitka 引擎: {'已安装' if tc['has_nuitka'] else '未安装'} | zstandard: {'已安装' if tc['has_zstandard'] else '未安装'}",
        f"- 一键直编就绪: {'YES' if tc['ready_to_compile'] else 'NO（当前为安全预览模式）'}",
    ]
    if tc["missing_requirements"]:
        lines.append("- 待补齐依赖:")
        for req in tc["missing_requirements"]:
            lines.append(f"  * {req}")
    if plan.get("pyd_builds"):
        lines.append("- 机密内核 .pyd 编译计划:")
        for b in plan["pyd_builds"]:
            lines.append(f"  * [{b['module']}] {' '.join(b['cmd'])}")
    sb = plan.get("standalone_build") or {}
    if sb.get("cmd"):
        lines.append(f"- 独立发行包目标: {sb['dist_bundle_dir']}")
        lines.append(f"  * {' '.join(sb['cmd'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis OS 原生 C 扩展与独立可执行包构建管线")
    parser.add_argument(
        "--target",
        choices=["doctor", "pyd", "standalone", "all"],
        default="doctor",
        help="构建目标：doctor(环境体检与计划预览) | pyd(编译核心 .pyd) | standalone(编译独立发行包) | all",
    )
    parser.add_argument("--module", default="", help="仅针对指定模块（如 core/lineage.py）生成或执行 .pyd 构建")
    parser.add_argument("--output-dir", default="", help="自定义输出目录")
    parser.add_argument("--apply", action="store_true", help="显式执行真实编译（默认仅 dry-run 输出体检与构建命令）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args(argv)

    out_dir = Path(args.output_dir) if args.output_dir else None
    eff_target = "all" if args.target == "doctor" else args.target

    if not args.apply or args.target == "doctor":
        plan = generate_build_plan(target=eff_target, module_filter=args.module, output_dir=out_dir)
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            print(format_human_report(plan))
        return 0

    res = execute_native_build(target=eff_target, module_filter=args.module, output_dir=out_dir)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res["ok"]:
            print(f"原生编译完成：{len(res['executed'])} 个步骤成功。")
        else:
            print(f"原生编译未执行或失败：{res.get('error') or res.get('executed')}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
