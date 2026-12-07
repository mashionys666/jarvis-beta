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

from core.user_theme import get_data_dir_for_root, set_custom_theme  # noqa: E402


def customize_theme(spec: str, *, root_dir: Path = ROOT_DIR, data_dir: Path | None = None) -> str:
    from scripts.build_cockpit import build_cockpit
    from scripts.cockpit_identity_api import notify_hud_identity_changed

    root = root_dir.resolve()
    data = data_dir or get_data_dir_for_root(root)
    theme = set_custom_theme(spec, data)
    notify_hud_identity_changed(data, action="RELOAD_CONFIG")
    message = ("已恢复桌面 HUD 和总览舱的默认配色。" if theme.get("reset")
               else f"已将桌面 HUD 和总览舱的主题色设为 {theme['hud']['primary']}。")
    try:
        normal_output = root == ROOT_DIR and data in (ROOT_DIR, ROOT_DIR / "instance")
        build_cockpit(data_dir=None if normal_output else data)
    except (OSError, RuntimeError, ValueError):
        return message + "总览舱离线页面刷新失败。"
    return message


def main() -> int:
    parser = argparse.ArgumentParser(description="设置桌面 HUD 和总览舱的实例配色")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--preset", help="pink、purple、green、amber 或 default 等主题预设")
    choice.add_argument("--color", help="自定义 #RRGGBB 主题色")
    args = parser.parse_args()
    if args.color and re.fullmatch(r"#[0-9A-Fa-f]{6}", args.color) is None:
        parser.error("--color 需要 #RRGGBB 格式。")
    try:
        data = get_data_dir_for_root(ROOT_DIR)
        if os.environ.get("JARVIS_TEST_MODE") == "1" and data == ROOT_DIR:
            raise ValueError("测试模式需要独立的数据目录。")
        print(customize_theme(args.preset or args.color, data_dir=data))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
