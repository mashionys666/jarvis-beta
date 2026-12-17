"""Switch the instance palette and refresh the desktop surfaces."""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.theme import resolve_theme  # noqa: E402
from core.user_theme import get_data_dir_for_root, set_custom_theme  # noqa: E402


def customize_theme(
    spec: str, *, accent: str | None = None, root_dir: Path = ROOT_DIR, data_dir: Path | None = None,
) -> str:
    from scripts.cockpit_identity_api import notify_hud_identity_changed

    root = root_dir.resolve()
    data = data_dir or get_data_dir_for_root(root)
    if os.environ.get("JARVIS_TEST_MODE") == "1" and data.resolve() == ROOT_DIR:
        raise ValueError("测试模式需要独立的数据目录。")
    theme_name = resolve_theme()
    theme = set_custom_theme(spec, data, accent=accent, theme_name=theme_name)
    notify_hud_identity_changed(data, action="RELOAD_CONFIG")
    label = "创造者" if theme_name == "sovereign" else "标准"
    if theme.get("reset"):
        message = f"已恢复{label}主题的默认配色。"
    else:
        colors = f"主色 {theme['hud']['primary']}"
        if accent:
            colors += f" · 点缀 {theme['hud']['accent']}"
        message = f"已为桌面和管理后台换好{label}配色。\n{colors}"
    if data.resolve() != get_data_dir_for_root(ROOT_DIR).resolve():
        # The offline builder also consults process settings. Keep other instances isolated.
        return message
    try:
        from scripts.build_cockpit import build_cockpit

        normal_output = root == ROOT_DIR and data in (ROOT_DIR, ROOT_DIR / "instance")
        build_cockpit(data_dir=None if normal_output else data)
    except (ImportError, OSError, RuntimeError, ValueError):
        return message + "总览舱离线页面刷新失败。"
    return message


def main() -> int:
    parser = argparse.ArgumentParser(description="设置桌面 HUD 和总览舱的实例配色")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--preset", help="pink、purple、green、gold、amber 或 default 等主题预设")
    choice.add_argument("--color", help="自定义 #RRGGBB 主题色")
    parser.add_argument("--accent", help="可选的 #RRGGBB 点缀色")
    args = parser.parse_args()
    if args.color is not None and re.fullmatch(r"#[0-9A-Fa-f]{6}", args.color) is None:
        parser.error("--color 需要 #RRGGBB 格式。")
    try:
        print(customize_theme(args.preset if args.preset is not None else args.color, accent=args.accent))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
