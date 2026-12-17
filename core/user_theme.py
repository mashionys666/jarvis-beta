"""Instance palette generation, validation and migration from legacy engine files."""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.paths import ROOT_DIR, get_data_dir, require_plain_path

THEME_FILENAME = "custom_theme.json"
RESET_FILENAME = ".custom_theme_reset.json"
_HUD_FILE = "app/hud_theme.py"
_CSS_FILE = "scripts/cockpit_assets/cockpit_base.css"
THEME_FILES = frozenset({_HUD_FILE, _CSS_FILE})

_PRESETS = {
    "#FF69B4": ("pink", "sakura", "rose", "粉色", "樱花粉", "少女粉", "玫粉"),
    "#F4AECF": ("light_pink", "soft_pink", "浅粉", "浅粉色", "柔粉"),
    "#A78BFA": ("purple", "violet", "紫色", "星云紫", "薰衣草"),
    "#45D5A1": ("green", "emerald", "mint", "绿色", "薄荷绿", "翡翠绿"),
    "#F5A64A": ("orange", "amber", "橙色", "暖橙", "琥珀"),
    "#F7C95C": ("gold", "金色", "鎏金"),
    "#7DD3FC": ("blue", "蓝色", "深空蓝"),
    "#F06478": ("red", "crimson", "红色", "酒红"),
    "": ("default", "reset", "默认", "还原默认"),
}
_ALIASES = {alias: color for color, aliases in _PRESETS.items() for alias in aliases}
_HEX = re.compile(r"#[0-9a-f]{6}", re.IGNORECASE)
THEME_SPEC_PATTERN = "|".join([_HEX.pattern, *sorted(_ALIASES, key=len, reverse=True)])

# Pre-isolation release values used to recognize legacy edits even on an already updated install.
_STANDARD_HUD = {
    "primary": "#7DD3FC", "accent": "#38BDF8", "bright": "#E0F2FE", "mid": "#2E6FA3", "dim": "#193552", "halo": "#11263D", "orb_bg": "#091320",
    "pill_active": "#163552", "pill_hover": "#1E4970", "bubble_bg": "#0D1A2B", "bubble_bd": "#285078", "user_bg": "#12263F", "user_bd": "#5CAAD8",
    "code_bg": "#162E4A", "code_fg": "#A5E8FF", "DOCK": "#0A1524", "INPUT": "#0F1E32", "BTN": "#13263E",
    "FG": "#F0F7FF", "FG_SOFT": "#BED8F0", "MUTED": "#7697B8", "SELECT": "#214970", "send_bg": "#38BDF8", "send_text": "#04121F", "send_hover": "#7DD3FC",
    "voice": "#5EEAD4", "danger": "#FB7185", "danger_bg": "#2A1320", "danger_hover": "#FDA4AF",
    "tooltip_bg": "#0B1626", "tooltip_border": "#2A527A", "tooltip_fg": "#D8EEFF", "scroll_thumb": "#2E6FA3",
    "orb_hit": "#060C14", "orb_glow_bg": "#040A14", "orb_glow_voice_bg": "#040E10", "orb_voice_dim": "#1C4B3F", "orb_voice_bright": "#D5FFF8",
    "orb_voice_halo": "#0B2928", "orb_voice_mid": "#38B8AA", "orb_depth": ("#10243C", "#18395B", "#235480", "#357BB0", "#55B2E6", "#8EDBFF", "#E6F7FF"),
    "orb_voice_depth": ("#0D2928", "#13423F", "#1B635E", "#268C83", "#38B8AA", "#6EE7D8", "#D5FFF8"), "orb_glow_idle": ("#08162A", "#123E68", "#2C80C0", "#92E0FF", "#E0F4FF"),
    "orb_glow_busy": ("#0A1C36", "#185288", "#3EA0E4", "#B2ECFF", "#F0FAFF"), "orb_glow_voice": ("#082022", "#105652", "#289E92", "#82F0E0", "#DCFFF8"),
}
_STANDARD_CSS = {
    "--bg": "#040914", "--bg-deep": "#071122", "--glass": "rgba(10, 22, 42, 0.72)",
    "--glass-hi": "rgba(16, 36, 66, 0.86)", "--pri": "#7dd3fc", "--acc": "#38bdf8",
    "--cyan": "#e0f2fe", "--fg": "#f0f7ff", "--mut": "#7ea0c4",
    "--pri-rgb": "125,211,252", "--stage-g1": "#0d213d", "--stage-g2": "#061020",
    "--c-g0": "224,242,254", "--c-g1": "56,189,248", "--c-g2": "22,78,132",
    "--c-ring": "125,211,252", "--c-ring2": "224,242,254", "--c-edge": "105,198,248",
    "--c-node-hi": "224,242,254", "--c-node-lo": "86,190,248", "--c-dot": "206,244,255",
    "--c-dust-hi": "224,242,254", "--c-dust-lo": "110,205,252",
}
_CSS_RULE = re.compile(r'(?m)^[ \t]*:root(?:\[data-theme=["\x27]standard["\x27]\])?\s*\{([^{}]*)\}')
_CSS_PROPERTY = re.compile(r'(?m)(?:^|;)\s*(--[\w-]+)\s*:\s*([^;{}]+?)(?=\s*(?:;|$))')
_CSS_RGB = r"\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}"
_CSS_COLOR = re.compile(
    rf"(?:#(?:[0-9a-f]{{3,4}}|[0-9a-f]{{6}}|[0-9a-f]{{8}})|{_CSS_RGB}|rgb\(\s*{_CSS_RGB}\s*\)|"
    rf"rgba\(\s*{_CSS_RGB}\s*,\s*(?:0?\.\d+|[01])\s*\))", re.IGNORECASE,
)


def _rgb(hex_color: str) -> tuple[int, ...]:
    return tuple(int(hex_color[index:index + 2], 16) for index in (1, 3, 5))


def _hex(rgb: tuple[int, ...]) -> str:
    return "#" + "".join(f"{channel:02X}" for channel in rgb)


def _css_rgb(hex_color: str) -> str:
    return ",".join(map(str, _rgb(hex_color)))


def _palette(primary: str, accent: str | None = None) -> dict:
    base = _rgb(primary)

    def tone(strength: float, neutral: int = 0, source=base) -> str:
        return _hex(tuple(round(channel * strength + neutral * (1 - strength)) for channel in source))

    dual = accent is not None
    secondary = _rgb(accent) if accent else base
    accent, bright = accent or tone(.85, 110), tone(.19, 255)
    hud = {
        "primary": primary, "accent": accent, "bright": bright, "mid": tone(.54, 24),
        "dim": tone(.22, 14), "halo": tone(.12, 12), "orb_bg": tone(.04, 11),
        "pill_active": tone(.21, 15), "pill_hover": tone(.32, 20),
        "bubble_bg": tone(.08, 15), "bubble_bd": tone(.34, 24),
        "user_bg": tone(.15, 15), "user_bd": tone(.68, 46),
        "code_bg": tone(.16, 13), "code_fg": tone(.37, 255),
        "DOCK": tone(.06, 13), "INPUT": tone(.10, 15), "BTN": tone(.14, 16),
        "FG": tone(.06, 255), "FG_SOFT": tone(.22, 233), "MUTED": tone(.36, 138),
        "SELECT": tone(.35, 24), "send_bg": accent,
        "send_text": "#FFFFFF" if sum(c * w for c, w in zip(_rgb(accent), (.213, .715, .072))) < 110 else "#11101A",
        "send_hover": tone(.74, 255, secondary), "voice": tone(.56, 237, secondary),
        "tooltip_bg": tone(.08, 12), "tooltip_border": tone(.34, 26), "tooltip_fg": tone(.14, 245),
        "scroll_thumb": tone(.54, 24), "orb_hit": tone(.025, 7), "orb_glow_bg": tone(.04, 7),
        "orb_depth": tuple(tone(s, n) for s, n in ((.12, 12), (.22, 15), (.36, 21),
                                                   (.54, 24), (.78, 42), (.65, 255), (.13, 255))),
        "orb_glow_idle": (tone(.07, 10), tone(.28, 14), tone(.56, 27), tone(.60, 255), bright),
        "orb_glow_busy": (tone(.12, 11), tone(.38, 20), tone(.73, 38, secondary),
                          tone(.45, 255, secondary), tone(.08, 255)),
    }
    cockpit = {
        "--bg": tone(.03, 9), "--bg-deep": tone(.07, 12),
        "--glass": f"rgba({_css_rgb(tone(.10, 14))},.72)",
        "--glass-hi": f"rgba({_css_rgb(tone(.17, 15))},.86)",
        "--pri": primary, "--acc": accent, "--cyan": bright, "--fg": hud["FG"], "--mut": hud["MUTED"],
        "--stage-g1": tone(.16, 14), "--stage-g2": tone(.055, 10),
    }
    cockpit.update({
        key: _css_rgb(color) for key, color in {
            "--pri-rgb": primary, "--c-g0": bright, "--c-g1": accent, "--c-g2": tone(.32, 24),
            "--c-ring": primary, "--c-ring2": bright, "--c-edge": tone(.78, 138),
            "--c-node-hi": bright, "--c-node-lo": accent, "--c-dot": tone(.22, 255),
            "--c-dust-hi": bright, "--c-dust-lo": tone(.74, 176),
        }.items()
    })
    if dual:
        # Keep large reading surfaces near charcoal. A small amount of the
        # second color ties them to the gradient without tinting every line.
        def ink(neutral, amount, color=secondary):
            return _hex(tuple(round(n + amount * (v - n)) for n, v in zip(_rgb(neutral), color)))

        hud.update(
            bubble_bg=ink("#101019", .035), INPUT=ink("#15151F", .04), DOCK=ink("#110F19", .035),
            user_bg=ink("#191724", .085, base), code_bg=ink("#1B1826", .08),
            bubble_bd=ink("#2F2630", .20, base), pill_active=ink("#221D28", .11),
        )
        cockpit.update({
            "--bg": ink("#0C0B13", .02), "--bg-deep": ink("#100F17", .035),
            "--glass": f"rgba({_css_rgb(hud['bubble_bg'])},.82)",
            "--glass-hi": f"rgba({_css_rgb(hud['INPUT'])},.90)",
            "--stage-g2": ink("#100C16", .06),
        })
    return {"hud": hud, "cockpit": cockpit}


def theme_color(spec: str) -> str:
    """Normalize a preset or literal to a color, with an empty string for reset."""
    key = spec.strip().casefold().replace(" ", "_")
    if key in _ALIASES:
        return _ALIASES[key]
    if _HEX.fullmatch(key):
        return key.upper()
    raise ValueError("请选择受支持的主题预设或输入 #RRGGBB 颜色。")


def build_theme_from_spec(spec: str, *, accent: str | None = None) -> dict:
    primary = theme_color(spec)
    if accent is not None and (not primary or not _HEX.fullmatch(accent)):
        raise ValueError("点缀色须与主色一起设置，格式为 #RRGGBB。")
    return _palette(primary, accent.upper() if accent else None) if primary else {"reset": True}


def get_data_dir_for_root(root_dir: Path) -> Path:
    root = Path(root_dir).resolve()
    return get_data_dir(auto_bootstrap=False) if root == ROOT_DIR else root / "instance"


def _paths(data_dir: Path) -> tuple[Path, Path, Path]:
    paths = tuple(require_plain_path(data_dir / name) for name in (THEME_FILENAME, RESET_FILENAME, ".custom_theme.lock"))
    if any(path.is_file() and path.stat().st_nlink > 1 for path in paths):
        raise ValueError("主题文件不能是硬链接。")
    return paths


def set_custom_theme(
    spec: str, data_dir: Path | None = None, *, accent: str | None = None, theme_name: str = "standard",
) -> dict:
    """Keep the legacy top-level palette standard-only. A color choice never grants a role."""
    if theme_name not in {"standard", "sovereign"}:
        raise ValueError("主题类型无效。")
    theme = build_theme_from_spec(spec, accent=accent)
    data = data_dir or get_data_dir(auto_bootstrap=False)
    path, marker, lock = _paths(data)
    if theme_name == "sovereign" and not path.exists() and not marker.exists():
        # Recover a pre-isolation standard palette before creating the first shared file.
        _load(data, None)
    with file_lock(lock):
        stored = read_json(path, {"reset": True} if marker.is_file() else {})
        if theme_name == "sovereign":
            if theme.get("reset"):
                stored.pop("sovereign", None)
            else:
                stored["sovereign"] = theme
        else:
            for key in ("reset", "hud", "cockpit"):
                stored.pop(key, None)
            stored.update(theme)
        if stored.get("reset") is True:
            write_json(marker, {"reset": True})
        if not stored or stored == {"reset": True}:
            path.unlink(missing_ok=True)
        else:
            write_json(path, stored)
        if not stored.get("reset"):
            marker.unlink(missing_ok=True)
    return theme


def _hud_entries(source: str) -> dict:
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "HUD_THEMES" for target in node.targets):
            continue
        for key, value in zip(node.value.keys, node.value.values):
            if isinstance(key, ast.Constant) and key.value == "standard" and isinstance(value, ast.Dict):
                return {k.value: v for k, v in zip(value.keys, value.values)
                        if isinstance(k, ast.Constant) and k.value in _STANDARD_HUD}
    return {}


def _css_entries(source: str) -> list:
    uncommented = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m[0]), source, flags=re.S)
    return [(prop[1], prop[2], rule.start(1) + prop.start(2), rule.start(1) + prop.end(2))
            for rule in _CSS_RULE.finditer(uncommented) for prop in _CSS_PROPERTY.finditer(rule[1])
            if prop[1] in _STANDARD_CSS]


def _valid_hud(key: str, value) -> bool:
    sample = _STANDARD_HUD[key]
    values = value if isinstance(value, (tuple, list)) else (value,)
    return (isinstance(value, (tuple, list)) == isinstance(sample, tuple)
            and len(values) == (len(sample) if isinstance(sample, tuple) else 1)
            and all(isinstance(color, str) and _HEX.fullmatch(color) for color in values))


def _valid_css(value) -> bool:
    if (not isinstance(value, str) or len(value) > 64 or not value.isascii()
            or not value.isprintable() or not _CSS_COLOR.fullmatch(value)):
        return False
    return value.startswith("#") or all(int(channel) <= 255 for channel in re.findall(r"\d+", value)[:3])


def _norm(value) -> str:
    return re.sub(r"\s+", "", str(value)).casefold()


def _legacy_colors(rel: str, source: str) -> dict:
    if rel == _CSS_FILE:
        return {key: value for key, value, _, _ in _css_entries(source) if _valid_css(value)}
    colors = {}
    for key, node in _hud_entries(source).items():
        try:
            value = ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError):
            continue
        if _valid_hud(key, value):
            colors[key] = tuple(value) if isinstance(value, (list, tuple)) else value
    return colors


def strip_legacy_palette(rel: str, source: str, baseline: str) -> str:
    """Replace recognized palette literals with their corresponding ancestor literals."""
    try:
        colors = _legacy_colors(rel, source)
        base = _legacy_colors(rel, baseline)
        if rel == _CSS_FILE:
            spans = [(start, end, base[key]) for key, value, start, end in _css_entries(source)
                     if key in base and _valid_css(value) and _norm(value) != _norm(base[key])]
        else:
            def offsets_by_key(text: str) -> dict:
                lines = text.encode("utf-8").splitlines(keepends=True)
                offsets = [0]
                for line in lines:
                    offsets.append(offsets[-1] + len(line))
                return {key: (offsets[node.lineno - 1] + node.col_offset,
                              offsets[node.end_lineno - 1] + node.end_col_offset)
                        for key, node in _hud_entries(text).items()}
            base_nodes = _hud_entries(baseline)
            spans = [(start, end, ast.get_source_segment(baseline, base_nodes[key]).encode("utf-8"))
                     for key, (start, end) in offsets_by_key(source).items()
                     if key in colors and key in base and _norm(colors[key]) != _norm(base[key])]
            source = source.encode("utf-8")
        for start, end, value in sorted(spans, reverse=True):
            source = source[:start] + value + source[end:]
        return source.decode("utf-8") if isinstance(source, bytes) else source
    except (SyntaxError, ValueError, RecursionError):
        return source


def _legacy_theme(root: Path) -> dict:
    changes = {}
    for part, rel, baseline in (("hud", _HUD_FILE, _STANDARD_HUD), ("cockpit", _CSS_FILE, _STANDARD_CSS)):
        try:
            colors = _legacy_colors(rel, require_plain_path(root / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError, SyntaxError, RecursionError):
            colors = {}
        changes[part] = {key: value for key, value in colors.items() if _norm(value) != _norm(baseline[key])}
    hud, cockpit = changes["hud"], changes["cockpit"]
    if not (hud or cockpit):
        return {}
    seed = next((value for value in (hud.get("primary"), cockpit.get("--pri"), hud.get("accent"), cockpit.get("--acc"),
                                     *hud.values(), *cockpit.values())
                 if isinstance(value, str) and _HEX.fullmatch(value)), "#7DD3FC")
    theme = _palette(seed.upper())
    for part, override in changes.items():
        theme[part].update(override)
    return theme


def _saved_theme(path: Path, marker: Path) -> dict | None:
    if path.is_file():
        try:
            return read_json(path, {})
        except (OSError, ValueError, RecursionError):
            return {}
    if marker.is_file():
        return {"reset": True}
    return None


def rescue_legacy_theme(root_dir: Path, data_dir: Path) -> dict:
    path, marker, lock = _paths(data_dir)
    saved = _saved_theme(path, marker)
    if saved is not None:
        return saved
    theme = _legacy_theme(root_dir)
    if not theme:
        backups = require_plain_path(root_dir / "build").glob("backup_*")
        for backup in sorted(backups, key=lambda p: p.lstat().st_mtime_ns, reverse=True):
            if theme := _legacy_theme(backup):
                break
    if not theme:
        return {}
    with file_lock(lock):
        saved = _saved_theme(path, marker)
        if saved is not None:
            return saved
        write_json(path, theme)
    return theme


def _load(
    data_dir: Path | None, root_dir: Path | None, *, cockpit: bool = False, saved_only: bool = False,
) -> dict:
    root = Path(root_dir).resolve() if root_dir is not None else ROOT_DIR
    data = Path(data_dir) if data_dir is not None else get_data_dir_for_root(root)
    test = os.environ.get("JARVIS_TEST_MODE") == "1"
    if test and root_dir is None and data_dir is None and data == ROOT_DIR:
        return {}
    if not saved_only and root_dir is None and data != ROOT_DIR:
        candidate = data.parent if data.name == "instance" else data
        if (test or (candidate / "build").is_dir() or (candidate / _HUD_FILE).is_file()
                or (data_dir is not None and data != get_data_dir_for_root(ROOT_DIR))):
            root = candidate
    try:
        path, marker, _ = _paths(data)
        saved = _saved_theme(path, marker)
        if saved is not None:
            return saved
        if saved_only:
            return {}
        if test and cockpit and not any((root / "build").glob("backup_*")):
            return {}
        return rescue_legacy_theme(root, data)
    except (OSError, ValueError):
        return {}


def get_custom_hud_overrides(
    data_dir: Path | None = None, *, root_dir: Path | None = None, theme_name: str = "standard",
) -> dict:
    if theme_name not in {"standard", "sovereign"}:
        return {}
    theme = _load(data_dir, root_dir, saved_only=theme_name == "sovereign")
    if theme_name == "sovereign":
        theme = theme.get("sovereign")
    elif theme.get("reset") is True:
        return dict(_STANDARD_HUD)
    hud = theme.get("hud") if isinstance(theme, dict) else None
    return ({key: tuple(value) if isinstance(value, list) else value for key, value in hud.items()
             if key in _STANDARD_HUD and _valid_hud(key, value)} if isinstance(hud, dict) else {})


def render_custom_cockpit_css(
    data_dir: Path | None = None, *, root_dir: Path | None = None, saved_only: bool = False,
) -> str:
    """Only emit known color tokens. Live queries must not trigger legacy import."""
    theme = _load(data_dir, root_dir, cockpit=True, saved_only=saved_only)
    rules = []
    for name, palette in (("standard", theme), ("sovereign", theme.get("sovereign"))):
        if not isinstance(palette, dict):
            continue
        css = _STANDARD_CSS if name == "standard" and palette.get("reset") is True else palette.get("cockpit")
        properties = [f"    {key}: {value};" for key, value in css.items()
                      if key in _STANDARD_CSS and _valid_css(value)] if isinstance(css, dict) else []
        if properties:
            rules.append(f'\n:root[data-theme="{name}"] {{\n' + "\n".join(properties) + "\n}\n")
    return "".join(rules)
