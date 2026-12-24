"""Particle models and renderers for the desktop HUD orb."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import math
import random
import time
import tkinter as tk

from app import hud_win32_guard as win32
from app.hud_motion import OrbCadence
from app.hud_orbits import OrbitDust
from app.hud_theme import HUD_THEMES
from app.hud_win32 import (
    DRAG_PX,
    _BITMAPINFO,
    _BITMAPINFOHEADER,
    _BLENDFUNCTION,
    _GDI32,
    _POINT,
    _SIZE,
    _USER32,
    _ensure_win32_sigs,
)

_ORB_PALETTE_KEYS = ("dim", "primary", "bright", "halo", "mid")
_ORB_VOICE_KEYS = ("orb_voice_dim", "voice", "orb_voice_bright", "orb_voice_halo", "orb_voice_mid")
_ORB_HIT_ALPHA = 2
ORB_PAL = {
    name: tuple(theme[key] for key in _ORB_PALETTE_KEYS)
    for name, theme in HUD_THEMES.items()
}


def _double_click_seconds() -> float:
    try:
        seconds = _USER32.GetDoubleClickTime() / 1000.0
    except (AttributeError, OSError):
        return 0.45
    return min(0.65, max(0.25, seconds)) if seconds > 0 else 0.45


class _ClickGesture:
    """Recognize two completed taps on a draggable surface."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._origin: tuple[int, int] | None = None
        self._last_tap: tuple[float, int, int] | None = None
        self._dragging = False

    def press(self, x: int, y: int) -> None:
        self._origin = x, y
        self._dragging = False

    def move(self, x: int, y: int) -> bool:
        if self._origin is None:
            return False
        if not self._dragging and math.hypot(x - self._origin[0], y - self._origin[1]) > DRAG_PX:
            self._dragging = True
            self._last_tap = None
        return self._dragging

    def release(self, x: int, y: int) -> bool:
        if self._origin is None:
            return False
        if self.move(x, y):
            self.reset()
            return False
        self._origin = None
        now = time.monotonic()
        if self._last_tap is not None:
            when, prev_x, prev_y = self._last_tap
            if now <= when + _double_click_seconds() and math.hypot(x - prev_x, y - prev_y) <= 8:
                self.reset()
                return True
        self._last_tap = now, x, y
        return False


def _lerp_hex(c1: str, c2: str, t: float) -> str:
    """在两个 #RRGGBB 色值间线性插值，t 限定在 [0.0, 1.0]。"""
    t = max(0.0, min(1.0, t))
    if t <= 0.0:
        return c1
    if t >= 1.0:
        return c2
    r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
    r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
    return f"#{int(r1 + (r2 - r1) * t):02X}{int(g1 + (g2 - g1) * t):02X}{int(b1 + (b2 - b1) * t):02X}"


def _build_orb_glow_photo(size: int, mode: str, theme: str | dict = "standard", *, master=None):
    """Pre-render the glow for the current theme and activity."""
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageTk

        t = HUD_THEMES.get(theme, HUD_THEMES["standard"]) if isinstance(theme, str) else theme
        c_outer, c_mid, c_inner, c_core, c_hot = t.get(f"orb_glow_{mode}", t["orb_glow_idle"])
        background = t["orb_glow_voice_bg"] if mode == "voice" else t["orb_glow_bg"]

        cx = cy = size / 2.0
        s = size / 246.0
        glow = Image.new("RGB", (size, size), background)
        draw = ImageDraw.Draw(glow)

        rings = (
            (84.0 * s, c_outer),
            (64.0 * s, c_mid),
            (40.0 * s, c_inner),
            (21.0 * s, c_core),
            (10.0 * s, c_hot),
        )
        for rad, col in rings:
            draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=col)

        glow = glow.filter(ImageFilter.GaussianBlur(radius=max(10, int(round(12 * s)))))

        mask = Image.new("L", (size, size), 0)
        m_draw = ImageDraw.Draw(mask)
        mask_r = 85.0 * s
        m_draw.ellipse((cx - mask_r, cy - mask_r, cx + mask_r, cy + mask_r), fill=255)

        # Leave rear particles visible outside the glow.
        glow.putalpha(mask)
        return ImageTk.PhotoImage(glow, master=master)
    except Exception:
        return None


MAX_LAYERED_PARTICLES = 4096


class NeuralSphereModel:
    """三层 3D 体积粒子拓扑：内核高频粒子 + 中层神经网 + 外层三倾角星尘粒子环。"""

    def __init__(self, n_nodes: int = 52, *, layered: bool = False) -> None:
        self._layered = layered
        if layered:
            self._init_layered_topology()
            return
        self.nodes: list[tuple[float, float, float]] = []
        phi = math.pi * (3.0 - math.sqrt(5.0))
        for i in range(n_nodes):
            y = 1.0 - (i / float(n_nodes - 1)) * 2.0
            radius = math.sqrt(max(0.0, 1.0 - y * y))
            theta = phi * i
            self.nodes.append((math.cos(theta) * radius, y, math.sin(theta) * radius))

        self.edges: list[tuple[int, int]] = []
        for i in range(n_nodes):
            x1, y1, z1 = self.nodes[i]
            dists: list[tuple[float, int]] = []
            for j in range(i + 1, n_nodes):
                x2, y2, z2 = self.nodes[j]
                d = math.dist((x1, y1, z1), (x2, y2, z2))
                if d < 0.78:
                    dists.append((d, j))
            dists.sort()
            for _d, j in dists[:3]:
                self.edges.append((i, j))

        rng = random.Random(42)
        self.sparks: list[list[float]] = [
            [float(rng.randrange(len(self.edges))), rng.random(), rng.uniform(0.032, 0.072)]
            for _ in range(12)
        ]

        # 内核 28 颗高频环绕微粒子：[theta, radius, inc_x, inc_z, speed, size_bias]
        self.core_particles: list[list[float]] = [
            [
                rng.uniform(0.0, math.tau),
                rng.uniform(0.16, 0.34),
                rng.uniform(-1.15, 1.15),
                rng.uniform(-0.95, 0.95),
                rng.choice((-1.0, 1.0)) * rng.uniform(0.045, 0.095),
                rng.uniform(0.75, 1.35),
            ]
            for _ in range(28)
        ]

        # 外层 136 颗星尘粒子分布在 3 个倾角轨道面：[theta, radius, tilt_x, tilt_z, speed, size_bias, phase]
        self.stardust: list[list[float]] = []
        ring_specs = (
            (58, 0.42, -0.26, 1.16, 1.44, 1.0),   # 主星环
            (46, -0.56, 0.34, 1.20, 1.48, -0.82), # 反向副星环
            (32, 1.08, 0.16, 1.22, 1.46, 0.65),   # 高倾角极轨环
        )
        for count, tx, tz, r_min, r_max, dir_mul in ring_specs:
            for _ in range(count):
                self.stardust.append([
                    rng.uniform(0.0, math.tau),
                    rng.uniform(r_min, r_max),
                    tx + rng.uniform(-0.08, 0.08),
                    tz + rng.uniform(-0.08, 0.08),
                    dir_mul * rng.uniform(0.008, 0.019),
                    rng.uniform(0.7, 1.55),
                    rng.uniform(0.0, math.tau),
                ])

    def _init_layered_topology(self) -> None:
        import numpy as np

        rng = np.random.default_rng(1337)
        n_core, n_net, n_dust, n_sparks = 90, 120, 270, 10
        lanes, samples = 4, 128
        if n_core + n_net + n_dust + n_sparks + lanes * samples + OrbitDust.count > MAX_LAYERED_PARTICLES:
            raise ValueError("Layered particle count exceeds the renderer limit")

        # 1. 内核 90 颗高频聚能粒子
        self._core_theta = rng.uniform(0.0, math.tau, n_core).astype(np.float32)
        self._core_r = rng.uniform(0.14, 0.30, n_core).astype(np.float32)
        self._core_ix = rng.uniform(-1.1, 1.1, n_core).astype(np.float32)
        self._core_iz = rng.uniform(-1.0, 1.0, n_core).astype(np.float32)
        self._core_spd = (rng.choice([-1.0, 1.0], n_core) * rng.uniform(0.015, 0.028, n_core)).astype(np.float32)
        self._core_sz = rng.uniform(0.85, 1.45, n_core).astype(np.float32)
        self._core_ox = np.zeros(n_core, dtype=np.float32)
        self._core_oy = np.zeros(n_core, dtype=np.float32)

        # 2. 中层 120 颗斐波那契球面神经网 + 近邻边 + 10 道突触脉冲火花
        phi = math.pi * (3.0 - math.sqrt(5.0))
        idx = np.arange(n_net, dtype=np.float32)
        ny = 1.0 - (idx / float(n_net - 1)) * 2.0
        nr = np.sqrt(np.maximum(0.0, 1.0 - ny * ny))
        nth = phi * idx
        self._net_xyz = np.stack([np.cos(nth) * nr, ny, np.sin(nth) * nr], axis=1).astype(np.float32)
        self._net_ox = np.zeros(n_net, dtype=np.float32)
        self._net_oy = np.zeros(n_net, dtype=np.float32)

        edges: list[tuple[int, int]] = []
        for i in range(n_net):
            ax, ay, az = self._net_xyz[i]
            near: list[tuple[float, int]] = []
            for j in range(i + 1, n_net):
                bx, by, bz = self._net_xyz[j]
                d = math.sqrt((ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2)
                if d < 0.48:
                    near.append((d, j))
            near.sort()
            for _d, j in near[:2]:
                edges.append((i, j))
        self._edge_a = np.array([e[0] for e in edges], dtype=np.int32)
        self._edge_b = np.array([e[1] for e in edges], dtype=np.int32)

        py_rng = random.Random(42)
        self._sparks: list[list[float]] = [
            [float(py_rng.randrange(len(edges))), py_rng.random(), py_rng.uniform(0.032, 0.068)]
            for _ in range(n_sparks)
        ]

        # 3. 外层 270 颗三倾角星尘粒子环
        rings = (
            (120, 0.42, -0.26, 1.14, 1.54, 1.0),
            (90, -0.58, 0.34, 1.20, 1.58, -0.82),
            (60, 1.05, 0.16, 1.22, 1.56, 0.64),
        )
        thetas, rs, txs, tzs, spds, szs, phases = [], [], [], [], [], [], []
        for cnt, tx, tz, r_min, r_max, dmul in rings:
            thetas.append(rng.uniform(0.0, math.tau, cnt))
            rs.append(rng.uniform(r_min, r_max, cnt))
            txs.append(tx + rng.uniform(-0.07, 0.07, cnt))
            tzs.append(tz + rng.uniform(-0.07, 0.07, cnt))
            spds.append(dmul * rng.uniform(0.0045, 0.0095, cnt))
            szs.append(rng.uniform(0.75, 1.45, cnt))
            phases.append(rng.uniform(0.0, math.tau, cnt))
        self._dust_theta = np.concatenate(thetas).astype(np.float32)
        self._dust_r = np.concatenate(rs).astype(np.float32)
        self._dust_tx = np.concatenate(txs).astype(np.float32)
        self._dust_tz = np.concatenate(tzs).astype(np.float32)
        self._dust_spd = np.concatenate(spds).astype(np.float32)
        self._dust_sz = np.concatenate(szs).astype(np.float32)
        self._dust_phase = np.concatenate(phases).astype(np.float32)
        self._dust_ox = np.zeros(n_dust, dtype=np.float32)
        self._dust_oy = np.zeros(n_dust, dtype=np.float32)
        self.orbits = OrbitDust()
        # Two fine filaments on each side of the existing neural shell.
        u = np.linspace(-1., 1., samples, dtype=np.float32)
        self.fiber_u = np.tile(u, lanes)
        self.fiber_lane = np.repeat(np.array([-.9, -.62, .48, .8], dtype=np.float32), samples)
        self.fiber_fade = (1 - self.fiber_u ** 2) ** .7

    def project(
        self,
        angle_y: float,
        angle_x: float,
        cx: float,
        cy: float,
        scale: float,
    ) -> list[tuple[float, float, float]]:
        cos_y, sin_y = math.cos(angle_y), math.sin(angle_y)
        cos_x, sin_x = math.cos(angle_x), math.sin(angle_x)
        projected: list[tuple[float, float, float]] = []
        for x, y, z in self.nodes:
            x1 = x * cos_y + z * sin_y
            z1 = -x * sin_y + z * cos_y
            y2 = y * cos_x - z1 * sin_x
            z2 = y * sin_x + z1 * cos_x
            persp = 2.6 / (2.6 - z2 * 0.72)
            px = cx + x1 * scale * persp
            py = cy + y2 * scale * persp
            projected.append((px, py, z2))
        return projected

    def project_core(
        self,
        angle_y: float,
        angle_x: float,
        cx: float,
        cy: float,
        scale: float,
    ) -> list[tuple[float, float, float, float]]:
        cos_y, sin_y = math.cos(angle_y * 0.6), math.sin(angle_y * 0.6)
        cos_x, sin_x = math.cos(angle_x), math.sin(angle_x)
        out: list[tuple[float, float, float, float]] = []
        for theta, rad, ix, iz, _spd, sb in self.core_particles:
            lx = math.cos(theta) * rad
            lz = math.sin(theta) * rad
            ly = 0.0
            cix, six = math.cos(ix), math.sin(ix)
            y_r = ly * cix - lz * six
            z_r = ly * six + lz * cix
            ciz, siz = math.cos(iz), math.sin(iz)
            x_r = lx * ciz - y_r * siz
            y_r2 = lx * siz + y_r * ciz
            x1 = x_r * cos_y + z_r * sin_y
            z1 = -x_r * sin_y + z_r * cos_y
            y2 = y_r2 * cos_x - z1 * sin_x
            z2 = y_r2 * sin_x + z1 * cos_x
            persp = 2.6 / (2.6 - z2 * 0.72)
            out.append((cx + x1 * scale * persp, cy + y2 * scale * persp, z2, sb))
        return out

    def project_stardust(
        self,
        angle_y: float,
        angle_x: float,
        cx: float,
        cy: float,
        scale: float,
        tightness: float = 1.0,
    ) -> tuple[list[tuple[float, float, float, float, float]], list[tuple[float, float, float, float, float]]]:
        cos_y, sin_y = math.cos(angle_y * 0.35), math.sin(angle_y * 0.35)
        cos_x, sin_x = math.cos(angle_x * 0.65), math.sin(angle_x * 0.65)
        back: list[tuple[float, float, float, float, float]] = []
        front: list[tuple[float, float, float, float, float]] = []
        for theta, rad, tx, tz, _spd, sb, phase in self.stardust:
            r_eff = rad * tightness
            lx = math.cos(theta) * r_eff
            lz = math.sin(theta) * r_eff
            ly = 0.0
            ctx, stx = math.cos(tx), math.sin(tx)
            y_r = ly * ctx - lz * stx
            z_r = ly * stx + lz * ctx
            ctz, stz = math.cos(tz), math.sin(tz)
            x_r = lx * ctz - y_r * stz
            y_r2 = lx * stz + y_r * ctz
            x1 = x_r * cos_y + z_r * sin_y
            z1 = -x_r * sin_y + z_r * cos_y
            y2 = y_r2 * cos_x - z1 * sin_x
            z2 = y_r2 * sin_x + z1 * cos_x
            persp = 2.8 / (2.8 - z2 * 0.58)
            item = (cx + x1 * scale * persp, cy + y2 * scale * persp, z2, sb, phase)
            if z2 < 0.0:
                back.append(item)
            else:
                front.append(item)
        return back, front

    def step_sparks(self, speed_mult: float = 1.0) -> None:
        n_edges = len(self.edges)
        if not n_edges:
            return
        for sp in self.sparks:
            sp[1] += sp[2] * speed_mult
            if sp[1] >= 1.0:
                sp[1] -= 1.0
                sp[0] = float((int(sp[0]) + random.randint(1, 7)) % n_edges)

    def step_all(self, spark_mult: float = 1.0, core_mult: float = 1.0, dust_mult: float = 1.0) -> None:
        if self._layered:
            n_edges = len(self._edge_a)
            for sp in self._sparks:
                sp[1] += sp[2] * spark_mult
                if sp[1] >= 1.0:
                    sp[1] -= 1.0
                    sp[0] = float((int(sp[0]) + random.randint(1, 9)) % n_edges)
            self._core_theta = (self._core_theta + self._core_spd * core_mult) % math.tau
            self._dust_theta = (self._dust_theta + self._dust_spd * dust_mult) % math.tau
            return
        self.step_sparks(speed_mult=spark_mult)
        for cp in self.core_particles:
            cp[0] = (cp[0] + cp[4] * core_mult) % math.tau
        for sd in self.stardust:
            sd[0] = (sd[0] + sd[4] * dust_mult) % math.tau


def _make_gaussian_kernel(radius: int, sigma: float):
    import numpy as np

    ax = np.arange(-radius, radius + 1, dtype=np.float32)
    ky, kx = np.meshgrid(ax, ax, indexing="ij")
    kern = np.exp(-(kx * kx + ky * ky) / (2.0 * sigma * sigma)).astype(np.float32)
    return dx_dy_kern(kx, ky, kern)


def dx_dy_kern(kx, ky, kern):
    import numpy as np

    return (
        kx.astype(np.int32).ravel(),
        ky.astype(np.int32).ravel(),
        kern.ravel(),
    )


@lru_cache(maxsize=12)
def _subpixel_kernel(radius, sigma):
    """Share a small fractional-pixel atlas across window sizes and DPI switches."""
    import numpy as np
    dx, dy, _ = _make_gaussian_kernel(radius, sigma)
    offsets = np.arange(-4, 5, dtype=np.float32) / 8
    x = (dx[None, :] - offsets[:, None]) ** 2
    y = (dy[None, :] - offsets[:, None]) ** 2
    atlas = np.exp(-(y[:, None] + x[None, :]) / (2 * sigma ** 2)).astype(np.float32)
    return dx, dy, atlas


def _load_particle_math():
    """Tiny element-wise kernels don't need a per-CPU OpenBLAS pool.

    The desktop initializes this layer before starting its workers. Respect an
    existing user limit and restore the environment before launching any CLI.
    """
    import os
    import sys

    limit = "OPENBLAS_NUM_THREADS"
    initialize = "numpy" not in sys.modules and limit not in os.environ
    if initialize:
        os.environ[limit] = "1"
    try:
        import numpy  # noqa: F401
    finally:
        if initialize:
            os.environ.pop(limit, None)


class _LayeredParticleOrb:
    """真透明 Win32 UpdateLayeredWindow 粒子星核渲染引擎（内部半分辨率双线性超采 + 零 Tk 重绘闪烁）."""

    def __init__(
        self,
        parent_root: tk.Tk,
        size: int,
        on_drag_start,
        on_drag_move,
        on_drag_end,
        on_right_click,
        on_escape,
        on_double_click=None,
        palette: tuple[str, ...] | None = None,
        *,
        theme: str | dict = "standard",
    ) -> None:
        _load_particle_math()
        from PIL import Image, ImageDraw  # noqa: F401

        _ensure_win32_sigs()
        self.size = int(size)
        self._parent = parent_root
        self._on_drag_start = on_drag_start
        self._on_drag_move = on_drag_move
        self._on_drag_end = on_drag_end
        self._on_double_click = on_double_click
        self._gesture = _ClickGesture()

        self._top = tk.Toplevel(parent_root)
        self._top.overrideredirect(True)
        self._top.attributes("-topmost", True)
        self._top.geometry(f"{self.size}x{self.size}+0+0")
        self._top.withdraw()
        self._top.update_idletasks()

        self._hwnd = _USER32.GetParent(self._top.winfo_id()) or self._top.winfo_id()
        gwl_exstyle = -20
        ws_ex_layered = 0x00080000
        ws_ex_toolwindow = 0x00000080
        style = _USER32.GetWindowLongW(self._hwnd, gwl_exstyle)
        _USER32.SetWindowLongW(self._hwnd, gwl_exstyle, style | ws_ex_layered | ws_ex_toolwindow)

        self._top.bind("<ButtonPress-1>", self._handle_press)
        self._top.bind("<B1-Motion>", self._handle_motion_drag)
        self._top.bind("<ButtonRelease-1>", self._handle_release)
        if on_double_click is not None:
            # Tk can select this binding in place of the regular second press.
            self._top.bind("<Double-Button-1>", self._handle_press, add="+")
        self._top.bind("<ButtonPress-3>", lambda _e: on_right_click())
        self._top.bind("<Motion>", self._handle_hover)
        self._top.bind("<Leave>", self._handle_leave)
        self._top.bind("<Escape>", lambda _e: on_escape())

        self.pointer_active = False
        self._last_touch = float("-inf")
        self._last_draw = None
        self._touch = 0.0
        self.pointer_x = -9999.0
        self.pointer_y = -9999.0
        self.pointer_nx = 0.0
        self.pointer_ny = 0.0
        self._para_x = 0.0
        self._para_y = 0.0
        self._screen_x = 0
        self._screen_y = 0
        self._shown = False

        # 按需分配的缓冲与 GDI 句柄（隐藏即释放）
        self._buf = None
        self._bg_cached = None
        self._bg_cache_key: tuple[int | float, ...] | None = None
        self._out_bgra = None
        self._tmp_a = None
        self._tmp_m = None
        self._base_glow = None
        self._edge_fade = None
        self._core_bloom = None
        self._hit_alpha = None
        self._kerns = None
        self._wire_img = None
        self._wire_draw = None
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = None

        if palette is None:
            self.set_theme(theme)
        else:
            self.set_palette(palette)
        self.model = NeuralSphereModel(layered=True)

    @property
    def _rsize(self) -> int:
        return self.size

    def set_palette(self, palette: tuple[str, ...]) -> None:
        name = "sovereign" if palette == ORB_PAL["sovereign"] else "standard"
        theme = dict(HUD_THEMES[name])
        theme.update(zip(_ORB_PALETTE_KEYS, palette))
        self.set_theme(theme)

    def set_theme(self, theme: str | dict) -> None:
        import numpy as np

        # UpdateLayeredWindow consumes premultiplied BGRA.
        def bgr(color):
            return [int(color[index:index + 2], 16) / 255 for index in (5, 3, 1)]

        self.THEME = HUD_THEMES.get(theme, HUD_THEMES["standard"]) if isinstance(theme, str) else theme
        self._colors = np.array([bgr(self.THEME[key]) for key in _ORB_PALETTE_KEYS], dtype=np.float32)
        self._voice_colors = np.array([bgr(self.THEME[key]) for key in _ORB_VOICE_KEYS], dtype=np.float32)
        self._hit_color = np.array(bgr(self.THEME["orb_hit"]), dtype=np.float32)
        accent = np.array(bgr(self.THEME["accent"]), dtype=np.float32)
        self._unread_color = accent * 0.72 + accent.mean() * 0.28
        self._peach = np.array(bgr(self.THEME.get("sunset", self.THEME["accent"])), dtype=np.float32)
        self._prism = np.array(bgr(self.THEME.get("prism", self.THEME["voice"])), dtype=np.float32)
        self._tail = np.linspace(0, 1, 166, dtype=np.float32)
        self._bg_cache_key = None

    def prepare_buffers(self) -> None:
        if self._buf is not None:
            return
        import numpy as np
        from PIL import Image, ImageDraw

        s = self.size
        # Share the contiguous color planes across full and compact rendering.
        self._buf = np.zeros((4, s, s), dtype=np.float32).transpose(1, 2, 0)
        self._bg_cached = self._buf.copy(order="K")
        self._bg_cache_key = None
        if self._hdc_mem is not None:
            return
        self._out_bgra = np.zeros((s, s, 4), dtype=np.uint8)
        self._tmp_a = np.zeros((s, s), dtype=np.float32)
        self._tmp_m = np.zeros((s, s), dtype=np.float32)

        yy, xx = np.mgrid[0:s, 0:s].astype(np.float32)
        cx = cy = s * 0.5
        dist = np.hypot(xx - cx, yy - cy)
        scale_r = s * 0.255
        self._base_glow = np.exp(-((dist / (scale_r * 1.15)) ** 2)).astype(np.float32)
        self._core_bloom = np.exp(-((dist / (scale_r * 0.42)) ** 2)).astype(np.float32)
        hit_disk = dist <= s * 0.44
        self._hit_alpha = hit_disk.astype(np.float32) * (_ORB_HIT_ALPHA / 255)
        self._out_bgra[..., 3][hit_disk] = _ORB_HIT_ALPHA

        # Preserve fine highlights on larger / high-DPI orbs without scaling a bitmap.
        grain = min(3, max(0, round((s - 260) / 65)))
        extra = int(grain > 0)
        self._kerns = (
            _subpixel_kernel(1 + extra, .68 + grain * .095),
            _subpixel_kernel(2 + extra, 1.04 + grain * .12),
            _subpixel_kernel(3 + extra, 1.50 + grain * .15),
        )
        self._wire_img = Image.new("L", (s, s), 0)
        self._wire_draw = ImageDraw.Draw(self._wire_img)

        self._hdc_screen = _USER32.GetDC(0)
        self._hdc_mem = _GDI32.CreateCompatibleDC(self._hdc_screen)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = s
        bmi.bmiHeader.biHeight = -s
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        self._hbmp = _GDI32.CreateDIBSection(self._hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not (self._hdc_screen and self._hdc_mem and self._hbmp and bits):
            self.release_buffers()
            raise OSError("Could not allocate layered particle bitmap")
        self._bits = bits
        self._old_bmp = _GDI32.SelectObject(self._hdc_mem, self._hbmp)

    def release_buffers(self) -> None:
        if self._hdc_mem is not None:
            try:
                if self._old_bmp is not None:
                    _GDI32.SelectObject(self._hdc_mem, self._old_bmp)
                if self._hbmp is not None:
                    _GDI32.DeleteObject(self._hbmp)
                _GDI32.DeleteDC(self._hdc_mem)
            except Exception:
                pass
        if self._hdc_screen is not None:
            try:
                _USER32.ReleaseDC(0, self._hdc_screen)
            except Exception:
                pass
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = None
        self._buf = None
        self._bg_cached = None
        self._bg_cache_key = None
        self._out_bgra = None
        self._tmp_a = None
        self._tmp_m = None
        self._base_glow = None
        self._edge_fade = None
        self._core_bloom = None
        self._hit_alpha = None
        self._kerns = None
        self._wire_img = None
        self._wire_draw = None

    def _handle_press(self, event: tk.Event) -> None:
        self._handle_hover(event)
        self._last_touch = time.monotonic()
        self._gesture.press(event.x_root, event.y_root)
        self._on_drag_start(event)

    def _handle_motion_drag(self, event: tk.Event) -> None:
        if self._gesture.move(event.x_root, event.y_root):
            self._last_touch = time.monotonic()
            self._on_drag_move(event)

    def _handle_release(self, event: tk.Event) -> str | None:
        double_click = self._gesture.release(event.x_root, event.y_root)
        self._on_drag_end()
        if double_click and self._on_double_click is not None:
            self._on_double_click()
            return "break"
        return None

    def set_pointer(self, point, now):
        if point is None:
            self.pointer_active = False
            self.pointer_nx = self.pointer_ny = 0.0
            self._last_touch = float("-inf")
            return
        if not self.pointer_active or point != (self.pointer_x, self.pointer_y):
            self._last_touch = now
        self.pointer_x, self.pointer_y = point
        half = self.size * 0.5
        self.pointer_nx = max(-1.0, min(1.0, (point[0] - half) / half))
        self.pointer_ny = max(-1.0, min(1.0, (point[1] - half) / half))
        self.pointer_active = True

    def interacting(self, now):
        return self.pointer_active and now - self._last_touch < .42

    def _handle_hover(self, event: tk.Event) -> None:
        half = self.size * .5
        inside = math.hypot(event.x - half, event.y - half) <= self.size * .285
        self.set_pointer((event.x, event.y) if inside else None, time.monotonic())

    def _handle_leave(self, _event: tk.Event) -> None:
        self.set_pointer(None, 0)

    def show(self, x: int, y: int, *, activate: bool = True) -> None:
        self.prepare_buffers()
        self._screen_x = int(x)
        self._screen_y = int(y)
        if activate and not self._shown:
            # Tk restores its stored geometry at deiconify, even after a native
            # SetWindowPos. Synchronize it while hidden so the first frame is in place.
            self._top.geometry(f"{self.size}x{self.size}+{self._screen_x}+{self._screen_y}")
            self._top.update_idletasks()
        if self._hwnd:
            gwl_exstyle = -20
            ws_ex_layered = 0x00080000
            ws_ex_toolwindow = 0x00000080
            style = _USER32.GetWindowLongW(self._hwnd, gwl_exstyle)
            if (style & (ws_ex_layered | ws_ex_toolwindow)) != (ws_ex_layered | ws_ex_toolwindow):
                _USER32.SetWindowLongW(self._hwnd, gwl_exstyle, style | ws_ex_layered | ws_ex_toolwindow)
            # 先将透明 DIB 贴入分层窗再 deiconify，防止从后台恢复时闪现 Tk 空白底框
            ctypes.memmove(self._bits, self._out_bgra.ctypes.data, self._out_bgra.nbytes)
            pt_dst = _POINT(self._screen_x, self._screen_y)
            pt_src = _POINT(0, 0)
            sz = _SIZE(self.size, self.size)
            bf = _BLENDFUNCTION(0, 0, 255, 1)
            _USER32.UpdateLayeredWindow(
                self._hwnd,
                self._hdc_screen,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._hdc_mem,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(bf),
                2,
            )
        self._shown = True
        if activate:
            self._top.deiconify()
            self.lift()
        else:
            win32.set_noactivate(self._hwnd)
            _USER32.ShowWindow(self._hwnd, 4)  # SW_SHOWNOACTIVATE
            if not win32.fullscreen_busy():
                win32.apply_topmost_noactivate(self._hwnd)

    def set_position(self, x: int, y: int) -> None:
        ix, iy = int(x), int(y)
        if ix == self._screen_x and iy == self._screen_y:
            return
        self._screen_x = ix
        self._screen_y = iy
        if self._shown and self._hwnd:
            # 仅移动分层窗口位置，绝不调用 Tk geometry() 以免每帧触发重绘闪烁
            _USER32.SetWindowPos(self._hwnd, None, ix, iy, 0, 0, 0x0001 | 0x0004 | 0x0010)

    def lift(self) -> None:
        if self._shown and not win32.fullscreen_busy():
            win32.apply_topmost_noactivate(self._hwnd)

    def hide_and_release(self) -> None:
        self._shown = False
        self.set_pointer(None, 0)
        self._last_draw = None
        self._touch = self._para_x = self._para_y = 0.0
        self._gesture.reset()
        try:
            self._top.withdraw()
        except Exception:
            pass
        self.release_buffers()

    def destroy(self) -> None:
        self._gesture.reset()
        self.release_buffers()
        try:
            self._top.destroy()
        except Exception:
            pass

    @staticmethod
    def _proj_vec(x, y, z, ay: float, ax: float, cx: float, cy: float, scale: float):
        import numpy as np

        cyv, syv = math.cos(ay), math.sin(ay)
        cxv, sxv = math.cos(ax), math.sin(ax)
        x1 = x * cyv + z * syv
        z1 = -x * syv + z * cyv
        y2 = y * cxv - z1 * sxv
        z2 = y * sxv + z1 * cxv
        persp = 2.9 / (2.9 - z2 * 0.62)
        return (
            (cx + x1 * scale * persp).astype(np.float32),
            (cy + y2 * scale * persp).astype(np.float32),
            z2.astype(np.float32),
        )

    def _apply_repel_vec(self, px, py, ox, oy):
        import numpy as np

        if self.pointer_active and self._touch > .02:
            dx = px - self.pointer_x
            dy = py - self.pointer_y
            dist = np.hypot(dx, dy)
            radius = self.size * .23
            hit = (dist > 1.0) & (dist < radius)
            if np.any(hit):
                force = (1.0 - dist[hit] / radius) * radius * .18 * self._touch
                ox[hit] += ((dx[hit] / dist[hit]) * force - ox[hit]) * self._response
                oy[hit] += ((dy[hit] / dist[hit]) * force - oy[hit]) * self._response
            miss = ~hit
            if np.any(miss):
                ox[miss] *= self._relax
                oy[miss] *= self._relax
        else:
            ox *= self._relax
            oy *= self._relax
        return px + ox, py + oy

    def _splat(self, buf, px, py, bgr_a, kern_idx: int) -> None:
        import numpy as np

        dx, dy, atlas = self._kerns[kern_idx]
        s = self._rsize
        pad = int(dx[-1])
        xi = np.rint(px).astype(np.int32)
        yi = np.rint(py).astype(np.int32)
        ok = (xi >= pad) & (xi < s - pad) & (yi >= pad) & (yi < s - pad)
        if not np.any(ok):
            return
        colors = bgr_a[ok]
        sub_x = np.rint((px[ok] - xi[ok]) * 8).astype(np.int32) + 4
        sub_y = np.rint((py[ok] - yi[ok]) * 8).astype(np.int32) + 4
        kflat = atlas[sub_y, sub_x]
        centers = yi[ok] * s + xi[ok]
        indices = (centers[:, None] + (dy * s + dx)).ravel()
        for channel in range(4):
            weights = (colors[:, channel, None] * kflat).ravel()
            np.add.at(buf[..., channel].ravel(), indices, weights)

    def _filaments(self, buf, ay, ax, radius, phase, front, hot, energy, voice):
        """Light travels over a tilted, folded surface. Rear strands stay translucent."""
        import numpy as np
        m = self.model
        u, lane = m.fiber_u, m.fiber_lane
        theta = u * 1.85 + lane * 1.16 + phase * .17
        radius_y = .31 + .09 * math.sin(phase * .61) + .12 * energy
        y = lane * .40 + radius_y * np.sin(2.1 * theta + phase * .34)
        rim = np.sqrt(np.maximum(0., .95 - y*y))
        mid = self.size * .5
        x, y, z = self._proj_vec(rim * np.sin(theta), y, rim * np.cos(theta),
                                  ay * .52, ax - .41, mid, mid, radius * .93)
        crest = np.maximum(0., np.cos(u * 4 - phase * 1.45 + lane)) ** 10
        intensity = m.fiber_fade * (.24 + .40 * crest + .17 * energy) * (.79 + .55 * z)
        colors = np.empty((len(u), 4), dtype=np.float32)
        colors[:, :3] = front + (hot - front) * crest[:, None]
        cool = np.maximum(0., lane) * (1 - voice) * .84
        colors[:, :3] += (self._prism - colors[:, :3]) * cool[:, None]
        colors[:, 3] = 1.
        self._splat(buf, x, y, colors * intensity[:, None], 0)
        # Only the leading edges bloom; no full-window blur or persistent trail buffers.
        peak = crest > .42
        glow = (.17 * intensity[peak] * crest[peak])[:, None]
        self._splat(buf, x[peak], y[peak], colors[peak] * glow, 2)

    def _light_path(self, buf, phase, mode, elapsed, front, hot):
        """Two foreshortened particle trails. Converge on send, open on first
        text, and dissipate once on completion. No extra windows or timers."""
        import numpy as np

        t = self._tail
        writing = mode == "writing"
        fade = 1 - min(1.0, elapsed / .78) if mode == "done" else 1.0
        spread = min(1.0, elapsed / .85)
        # Stretch the trailing arc after the first clause, keeping its head
        # on the same trajectory. It dissipates in place after the last one.
        lift = (.5 - .5*math.cos(spread * math.pi)) if writing else 0
        theta = phase * .49 - (1.93 + .47*lift) * t
        radius = .39 + (.055 * (1-spread) ** 3 if mode == "wait" else 0)
        if mode == "done":
            radius += .07 * (1-fade)
        if writing:
            radius += .045 * math.sin(spread * math.pi)
        center = self.size * .5
        for side, hue in ((1, front), (-1, self._prism)):
            spin = side * .53 + .17 * math.sin(phase * .32)
            angle = theta + (math.pi if side < 0 else 0)
            z = np.sin(angle)
            a = radius * self.size * (1 + .048 * z)
            x, y = a * np.cos(angle), a * z * (.58 - .19 * lift)
            u, v = math.cos(spin), math.sin(spin)
            px, py = center + u*x - v*y, center + v*x + u*y
            color = np.empty((len(t), 4), dtype=np.float32)
            color[:, :3] = hue + (hot - hue) * np.maximum(0, 1-t[:, None]*12)
            color[:, 3] = 1
            color *= ((1-t)**1.7 * (.74 + .22 * z) * fade)[:, None]
            self._splat(buf, px, py, color, 0)
            self._splat(buf, px[:7], py[:7], color[:7] * .73, 2)

    def step_particles(self, active: bool, frames=1.0) -> None:
        self.model.step_all(
            frames * (2.1 if active else 0.9), frames * (1.85 if active else 0.85),
            frames * (1.65 if active else 0.85),
        )

    def render_and_blit(
        self,
        angle_y: float,
        angle_x: float,
        pulse_phase: float,
        busy: bool,
        voice_blend: float,
        tightness: float,
        *,
        compact=None,
        decorate=None,
        signal=None,
        mic_level=0.0,
        cue=None,
    ) -> None:
        import numpy as np

        self.prepare_buffers()
        model = self.model
        buf = self._buf
        s = self.size
        cx = cy = s * 0.5

        now = time.monotonic()
        dt = .033 if self._last_draw is None else min(.1, max(0, now - self._last_draw))
        self._last_draw = now
        self._response, self._relax = -math.expm1(-dt * 11), math.exp(-dt * 6)
        hit = self.interacting(now)
        self._touch += (float(hit) - self._touch) * -math.expm1(-dt * (12 if hit else 4))
        self._para_x += (self.pointer_nx * .41 * self._touch - self._para_x) * self._response
        self._para_y += (self.pointer_ny * .31 * self._touch - self._para_y) * self._response
        ay = angle_y + self._para_x
        ax = angle_x + self._para_y
        vb = max(0.0, min(1.0, voice_blend))

        c_back, c_front, c_hot, c_halo, c_mid = self._colors + (self._voice_colors - self._colors) * vb

        breath = 1.0 + math.sin(pulse_phase * 1.15) * (0.085 if busy else 0.04)
        activity = float(busy)
        core_gain = 1.0
        if compact is not None:
            amount = compact.amount
            activity += (compact.activity - activity) * amount
            breath += (compact.breath - breath) * amount
            core_gain += (compact.core_brightness - 1.0) * amount
            if compact.unread_tint:
                c_halo += (self._unread_color - c_halo) * (0.15 * amount * compact.unread_tint)
        voice_energy = min(1., max(0., mic_level)) * vb
        breath *= 1.0 + .052 * voice_energy
        core_gain *= 1.0 + .27 * voice_energy
        scale = s * 0.245 * (0.93 + 0.07 * tightness) * breath
        inner_scale = ring_scale = scale
        if compact is not None:
            inner_scale = scale * compact.inner_scale
            ring_scale = 0.5 * (inner_scale + scale)
            scale *= 1.0 + 0.06 * amount

        # Slightly widen the live neural mesh, without clipping the outer particles
        # or changing the footprint of the pinned orb.
        presence = 1.0 if compact is None else 1.0 - amount
        inner_scale *= 1.0 + .25 * presence
        ring_scale *= 1.0 + .17 * presence
        core_gain *= 1.0 + .22 * presence

        # Quantize the halo so consecutive frames can reuse the same background.
        halo_mix = 0.18 + 0.17 * math.sin(pulse_phase * 1.1)
        cache_key = (int(round(vb * 20.0)), bool(busy), round(halo_mix, 2), round(core_gain * 40))
        if compact is not None:
            cache_key = (cache_key[0], round(halo_mix * 40), round(activity * 50),
                         round(core_gain * 40), round(amount * 50), round(compact.unread_tint * 20))
        if self._bg_cache_key != cache_key:
            glow_boost = 1.0 + 0.25 * activity + 0.17 * presence
            bg = self._bg_cached
            halo = (c_halo + (c_mid - c_halo) * halo_mix) * (0.28 * glow_boost)
            core = c_hot * (0.34 * glow_boost * core_gain)
            alpha = bg[..., 3]
            np.multiply(self._base_glow, 0.34 * glow_boost, out=alpha)
            alpha += self._core_bloom * (0.42 * core_gain)
            # Add the hit disk behind the halo so low-opacity gaps accept mouse input.
            extra_alpha, scratch = self._tmp_a, self._tmp_m
            np.clip(alpha, 0.0, 1.0, out=extra_alpha)
            np.subtract(1.0, extra_alpha, out=extra_alpha)
            np.multiply(self._hit_alpha, extra_alpha, out=extra_alpha)
            for channel, (hue, bloom, hit) in enumerate(zip(halo, core, self._hit_color)):
                plane = bg[..., channel]
                np.multiply(self._base_glow, hue, out=plane)
                np.multiply(self._core_bloom, bloom, out=scratch)
                plane += scratch
                np.multiply(extra_alpha, hit, out=scratch)
                plane += scratch
            alpha += extra_alpha
            self._bg_cache_key = cache_key
        np.copyto(buf, self._bg_cached)

        # 2. 投影中层神经网节点 + 排斥波动
        nx, ny, nz = self._proj_vec(model._net_xyz[:, 0], model._net_xyz[:, 1], model._net_xyz[:, 2], ay, ax, cx, cy, inner_scale * 0.88)
        nx, ny = self._apply_repel_vec(nx, ny, model._net_ox, model._net_oy)

        # 原生 1:1 分辨率绘制 1px 清晰神经连线、外全息细弧与脉冲波（仅叠加非零稀疏像素）
        wimg = self._wire_img
        wdraw = self._wire_draw
        wimg.paste(0, (0, 0, s, s))

        ea, eb = model._edge_a, model._edge_b
        mz_edges = 0.5 * (nz[ea] + nz[eb])
        nx_l = nx.tolist()
        ny_l = ny.tolist()
        alphas_l = np.clip(14.0 + (mz_edges + 1.0) ** 2 * 23.0, 14.0, 106.0).astype(np.int32).tolist()
        for k_idx, (ia, ib) in enumerate(zip(ea.tolist(), eb.tolist())):
            wdraw.line((nx_l[ia], ny_l[ia], nx_l[ib], ny_l[ib]), fill=alphas_l[k_idx], width=1)

        # 外全息极细旋转弧
        deg1 = (math.degrees(ay) * 1.15) % 360
        deg2 = (-math.degrees(ay) * 1.65) % 360
        ro1 = ring_scale * 1.17
        ro2 = ring_scale * 1.05
        wdraw.arc((cx - ro1, cy - ro1, cx + ro1, cy + ro1), start=deg1, end=deg1 + 92, fill=76, width=1)
        wdraw.arc((cx - ro1, cy - ro1, cx + ro1, cy + ro1), start=deg1 + 165, end=deg1 + 245, fill=54, width=1)
        wdraw.arc((cx - ro2, cy - ro2, cx + ro2, cy + ro2), start=deg2, end=deg2 + 120, fill=68, width=1)

        ring_strength = float(busy or vb > 0.15)
        if compact is not None:
            ring_strength += (max(activity, vb) - ring_strength) * amount
        if ring_strength > 0:
            for off in (0.0, 0.5):
                prog = (pulse_phase * 0.48 + off) % 1.0
                wr = ring_scale * (0.98 + prog * 0.52)
                wa = int(max(0, (1.0 - prog) * 72 * ring_strength))
                wdraw.ellipse((cx - wr, cy - wr, cx + wr, cy + wr), outline=wa, width=1)

        w_u8 = np.frombuffer(wimg.tobytes(), dtype=np.uint8).reshape(s, s)
        pixels = w_u8.ravel()
        indices = np.flatnonzero(pixels)
        wv = pixels[indices].astype(np.float32) * (1.0 / 255.0)
        # Only tint the sparse wire pixels. Keep the gold core and the
        # established voice/compact palettes independent of the reply effect.
        if vb < 1:
            tilt = ((indices % s) + (indices // s) - s) * (1.55 / s)
            mix = np.clip(tilt, 0, .87).astype(np.float32) * (1 - vb)
            warmth = np.clip(-tilt, 0, .87).astype(np.float32) * (1 - vb)
            for channel, strength in enumerate(c_front):
                value = strength + mix * (self._prism[channel] - strength)
                value += warmth * (self._peach[channel] - strength)
                buf[..., channel].ravel()[indices] += wv * value * 1.22
            buf[..., 3].ravel()[indices] += wv
        else:
            for channel, strength in enumerate((*c_front, .85)):
                buf[..., channel].ravel()[indices] += wv * strength

        # 3. 贴入中层神经网粒子（按深度调整尺寸和主题渐变）
        net_z = np.clip((nz + 1.0) * 0.5, 0.0, 1.0)
        net_col = np.empty((len(nx), 4), dtype=np.float32)
        net_col[:, :3] = (
            c_back
            + np.minimum(net_z[:, None] / 0.75, 1.0) * (c_front - c_back)
            + np.maximum((net_z[:, None] - 0.75) / 0.25, 0.0) * (c_hot - c_front)
        )
        net_col[:, 3] = 0.20 + net_z * 0.72
        net_col *= (.57 + .43 * net_z[:, None])
        self._filaments(buf, ay, ax, inner_scale, pulse_phase, c_front, c_hot,
                        max(voice_energy, self._touch, activity * .5), vb)
        if self._touch > .02 and self.pointer_active:
            distance = np.hypot(nx - self.pointer_x, ny - self.pointer_y) / inner_scale
            local = np.maximum(0., 1. - distance * 2.1) ** 2 * self._touch
            halo = np.empty_like(net_col)
            halo[:, :3] = c_hot
            halo[:, 3] = 1.
            self._splat(buf, nx, ny, halo * local[:, None], 2)
        if signal is not None and signal[1] < .76 and compact is None:
            # A single wave travels across the actual projected nodes. No
            # full-frame filter and no animation job once the event has passed.
            mode, elapsed = signal
            travel = elapsed / .76
            distance = np.hypot(nx-cx, ny-cy) / inner_scale
            crest = (1-travel if mode == "wait" else travel) * 1.36 - .16
            weight = np.maximum(0, 1 - np.abs(distance-crest) * 4.4)
            flare = np.empty_like(net_col)
            flare[:, :3] = self._prism if mode == "writing" else c_hot
            flare[:, 3] = 1
            self._splat(buf, nx, ny, flare * (weight * .86)[:, None], 2)
        back_m = net_z < 0.62
        front_m = ~back_m
        if np.any(back_m):
            self._splat(buf, nx[back_m], ny[back_m], net_col[back_m] * 0.75, 0)
        if np.any(front_m):
            self._splat(buf, nx[front_m], ny[front_m], net_col[front_m] * 1.10, 1)

        # 4. 贴入 10 道突触火花（思考态加亮）
        sp_px, sp_py, sp_col = [], [], []
        for edge_idx_f, prog, _spd in model._sparks:
            ei = int(edge_idx_f)
            ia, ib = int(ea[ei]), int(eb[ei])
            sx = float(nx[ia] + (nx[ib] - nx[ia]) * prog)
            sy = float(ny[ia] + (ny[ib] - ny[ia]) * prog)
            sp_px.append(sx)
            sp_py.append(sy)
            sp_col.append((c_hot[0], c_hot[1], c_hot[2], 0.82 + 0.33 * activity))
        if sp_px:
            spark_x = np.array(sp_px, dtype=np.float32)
            spark_y = np.array(sp_py, dtype=np.float32)
            spark_color = np.array(sp_col, dtype=np.float32)
            if activity < 1.0:
                self._splat(buf, spark_x, spark_y, spark_color * (1.0 - activity), 1)
            if activity > 0.0:
                self._splat(buf, spark_x, spark_y, spark_color * activity, 2)

        # 5. 内核 90 颗高频聚能粒子
        cix, six = np.cos(model._core_ix), np.sin(model._core_ix)
        ciz, siz = np.cos(model._core_iz), np.sin(model._core_iz)
        clx = np.cos(model._core_theta) * model._core_r
        clz = np.sin(model._core_theta) * model._core_r
        cyr = -clz * six
        czr = clz * cix
        cxr = clx * ciz - cyr * siz
        cyr2 = clx * siz + cyr * ciz
        cpx, cpy, cpz = self._proj_vec(cxr, cyr2, czr, ay * 0.72, ax, cx, cy, inner_scale * 0.92)
        cpx, cpy = self._apply_repel_vec(cpx, cpy, model._core_ox, model._core_oy)
        ca = np.clip(0.38 + np.maximum(0.0, cpz + 0.4) * 0.55, 0.25, 0.95)
        core_col = np.empty((len(cpx), 4), dtype=np.float32)
        core_col[:, :3] = c_hot[None, :]
        core_col[:, 3] = ca * model._core_sz
        self._splat(buf, cpx, cpy, core_col * (0.62 * core_gain), 0)

        # 6. 外层 270 颗三倾角星尘粒子环
        dtx, stx = np.cos(model._dust_tx), np.sin(model._dust_tx)
        dtz, stz = np.cos(model._dust_tz), np.sin(model._dust_tz)
        dlx = np.cos(model._dust_theta) * model._dust_r
        dlz = np.sin(model._dust_theta) * model._dust_r
        dyr = -dlz * stx
        dzr = dlz * dtx
        dxr = dlx * dtz - dyr * stz
        dyr2 = dlx * stz + dyr * dtz
        dpx, dpy, dpz = self._proj_vec(dxr, dyr2, dzr, ay * 0.42, ax * 0.70, cx, cy, scale)
        dpx, dpy = self._apply_repel_vec(dpx, dpy, model._dust_ox, model._dust_oy)
        dnz = np.clip((dpz + 1.6) / 3.2, 0.0, 1.0)
        tw = 0.78 + 0.22 * np.sin(pulse_phase * 1.45 + model._dust_phase)
        da = (0.14 + dnz * 0.68) * tw
        dust_col = np.empty((len(dpx), 4), dtype=np.float32)
        dust_col[:, :3] = c_front + (c_hot - c_front) * dnz[:, None]
        if vb < 1:
            tint = np.clip((dpx + dpy - s) / (s * .43), 0, 1) * (1 - vb)
            dust_col[:, :3] += (self._prism - dust_col[:, :3]) * tint[:, None]
            if compact is None and signal is not None:
                self._light_path(buf, pulse_phase, *signal, c_front, c_hot)
        dust_col[:, 3] = da * model._dust_sz
        dust_col[:, :3] *= (.32 + da[:, None]) * model._dust_sz[:, None]
        d_near = dnz > 0.68
        d_far = ~d_near
        if np.any(d_far):
            self._splat(buf, dpx[d_far], dpy[d_far], dust_col[d_far] * 0.56, 0)
        if np.any(d_near):
            self._splat(buf, dpx[d_near], dpy[d_near], dust_col[d_near] * 0.74, 1)

        if cue and cue.blend:
            # Dim just the mesh and star light. Preserve the native hit disk.
            buf[..., :3] *= 1. - .78 * cue.blend
            buf[..., 3] *= 1. - .48 * cue.blend
            np.maximum(buf[..., 3], self._hit_alpha, out=buf[..., 3])
        model.orbits.paint(
            buf, pulse_phase, self._para_x * .72, self._para_y * .85,
            max(voice_energy, self._touch, activity * .5),
            c_front, self._prism + (c_front - self._prism) * vb, c_hot, self._splat, cue,
        )

        # 7. 原生 1:1 预乘 BGRA32 原位转换并提交 Win32 DWM 合成（无缩放模糊）
        alpha = buf[..., 3]
        np.maximum(buf[..., 0], buf[..., 1], out=self._tmp_m)
        np.maximum(self._tmp_m, buf[..., 2], out=self._tmp_m)
        np.minimum(self._tmp_m, 1.0, out=self._tmp_m)
        self._tmp_m *= 0.94
        np.maximum(alpha, self._tmp_m, out=alpha)
        np.minimum(alpha, 1.0, out=alpha)
        multiplier = self._compact_fade(s, amount) if compact is not None and amount else 255.0
        for channel in range(4):
            plane = buf[..., channel]
            if channel < 3:
                np.minimum(plane, alpha, out=plane)
            plane *= multiplier
            np.copyto(self._out_bgra[..., channel], plane, casting="unsafe")
        if decorate is not None:
            decorate(self._out_bgra)

        ctypes.memmove(self._bits, self._out_bgra.ctypes.data, self._out_bgra.nbytes)
        pt_dst = _POINT(self._screen_x, self._screen_y)
        pt_src = _POINT(0, 0)
        sz = _SIZE(s, s)
        bf = _BLENDFUNCTION(0, 0, 255, 1)
        painted = _USER32.UpdateLayeredWindow(
            self._hwnd,
            self._hdc_screen,
            ctypes.byref(pt_dst),
            ctypes.byref(sz),
            self._hdc_mem,
            ctypes.byref(pt_src),
            0,
            ctypes.byref(bf),
            2,
        )
        if compact is not None and not painted:
            raise OSError("Could not present layered particle frame")

    def _compact_fade(self, size, amount):
        import numpy as np

        if self._edge_fade is None:
            y, x = np.ogrid[:size, :size]
            center = (size - 1) / 2
            border = np.maximum(np.abs(x - center), np.abs(y - center)) / size
            t = np.clip((0.495 - border) / 0.055, 0.0, 1.0).astype(np.float32)
            self._edge_fade = 255.0 * t * t * (3.0 - 2.0 * t)
        if amount == 1.0:
            return self._edge_fade
        np.multiply(self._edge_fade, amount, out=self._tmp_m)
        self._tmp_m += 255.0 * (1.0 - amount)
        return self._tmp_m


class _HudOrbAnimation:
    """Animate the layered orb and its Canvas fallback."""

    def _draw_neural_orb(self) -> None:
        c = self.orb_canvas
        c.delete("all")
        t = self.THEME
        vb = self._voice_blend
        primary = _lerp_hex(t["primary"], t["voice"], vb)
        accent = _lerp_hex(t["accent"], t["voice"], vb)
        voice_depths = t["orb_voice_depth"]
        bright = _lerp_hex(t["bright"], voice_depths[-1], vb)
        mid = _lerp_hex(t["mid"], voice_depths[3], vb)
        dim = _lerp_hex(t["dim"], voice_depths[1], vb)
        halo = _lerp_hex(t["halo"], voice_depths[0], vb)
        palette = tuple(_lerp_hex(a, b, vb) for a, b in zip(t["orb_depth"], voice_depths))

        s = self._orb_size / 246.0
        ps = 0.85 + 0.15 * s
        cx = cy = self._orb_size / 2.0
        breath = 2.6 * math.sin(self._pulse_phase * 1.35)
        tight = self._orb_tightness
        base_r = (74.0 * s + (breath * s if self._busy else breath * 0.45 * s)) * (0.94 + 0.06 * tight)
        hit_radius = base_r * 1.18
        c.create_oval(cx - hit_radius, cy - hit_radius, cx + hit_radius, cy + hit_radius,
                      fill=t["orb_hit"], outline="")

        # 1. 预计算远景/前景星尘粒子（3 倾角轨道环）
        dust_scale = 77.0 * s
        back_dust, front_dust = self._sphere.project_stardust(
            self._angle_y, self._angle_x, cx, cy, dust_scale, tightness=tight
        )

        # 远景背面星尘（位于核心后方，在辉光罩外缘自然露出）
        mask_r2 = (84.0 * s) ** 2
        for px, py, pz, sb, phase in back_dust:
            if (px - cx) ** 2 + (py - cy) ** 2 < mask_r2:
                continue
            nz = max(0.0, min(1.0, (pz + 1.45) / 2.9))
            tw = 0.85 + 0.15 * math.sin(self._pulse_phase * 1.6 + phase)
            pr = (0.85 + nz * 0.95) * sb * tw * ps
            idx = min(6, max(0, int(nz * 4.5)))
            c.create_oval(px - pr, py - pr, px + pr, py + pr, fill=palette[idx], outline="")

        # 2. 预渲染柔光辉光底图（零每帧 GC；异常降级为多层同心底圆）
        glow_mode = "voice" if vb > 0.45 else ("busy" if self._busy else "idle")
        glow_photo = self._orb_glow_photos.get(glow_mode)
        if glow_photo is not None:
            c.create_image(cx, cy, image=glow_photo)
        else:
            c.create_oval(cx - 84.0 * s, cy - 84.0 * s, cx + 84.0 * s, cy + 84.0 * s, fill=t["orb_bg"], outline=dim, width=1.4)
            c.create_oval(cx - 72.0 * s, cy - 72.0 * s, cx + 72.0 * s, cy + 72.0 * s, outline=halo, width=1.2)

        # 3. 思考/语音态双波纹衰减扩散脉冲波
        if self._busy or self.voice.listening:
            for off in (0.0, 0.5):
                prog = (self._pulse_phase * 0.52 + off) % 1.0
                wave_r = 78.0 * s + prog * 36.0 * s
                w_idx = max(0, min(6, int((1.0 - prog) * 5.5)))
                c.create_oval(cx - wave_r, cy - wave_r, cx + wave_r, cy + wave_r, outline=palette[w_idx], width=1.4)

        # 4. 外环精密刻度（24 道）+ 双层反向旋转能量弧
        deg1 = (math.degrees(self._angle_y) * 1.25) % 360
        deg2 = (-math.degrees(self._angle_y) * 1.85) % 360
        r_tick_in, r_tick_out = 107.0 * s, 112.0 * s
        tick_base = self._angle_y * 0.30
        for k in range(24):
            ang = tick_base + k * (math.tau / 24.0)
            ca, sa = math.cos(ang), math.sin(ang)
            major = (k % 6 == 0)
            c.create_line(
                cx + ca * r_tick_in, cy + sa * r_tick_in,
                cx + ca * (r_tick_out + (2.0 if major else 0.0)),
                cy + sa * (r_tick_out + (2.0 if major else 0.0)),
                fill=mid if major else dim,
                width=1.5 if major else 1.0,
            )

        r_outer = 103.0 * s
        c.create_arc(cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer, start=deg1, extent=92, style="arc", outline=primary, width=2.2)
        c.create_arc(cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer, start=deg1 + 138, extent=58, style="arc", outline=dim, width=1.4)
        c.create_arc(cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer, start=deg1 + 236, extent=74, style="arc", outline=mid, width=1.6)

        r_mid = 92.0 * s
        c.create_arc(cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid, start=deg2, extent=122, style="arc", outline=bright, width=1.4)
        c.create_arc(cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid, start=deg2 + 185, extent=94, style="arc", outline=dim, width=1.2)

        # 5. 中层 3D 神经网络（边分 4 档亮度，节点分 7 档深度渐变）
        pts = self._sphere.project(self._angle_y, self._angle_x, cx, cy, base_r * 0.88)
        edge_bins: tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]] = ([], [], [], [])
        for i, j in self._sphere.edges:
            mz = (pts[i][2] + pts[j][2]) * 0.5
            b_idx = min(3, max(0, int((mz + 1.0) * 2.0)))
            edge_bins[b_idx].append((i, j))

        edge_styles = ((palette[0], 1.0), (palette[1], 1.15), (palette[2], 1.3), (palette[4], 1.5))
        for b_idx, bucket in enumerate(edge_bins):
            e_col, e_w = edge_styles[b_idx]
            for i, j in bucket:
                c.create_line(pts[i][0], pts[i][1], pts[j][0], pts[j][1], fill=e_col, width=e_w)

        for edge_idx_f, prog, _spd in self._sphere.sparks:
            i, j = self._sphere.edges[int(edge_idx_f)]
            x1, y1, z1 = pts[i]
            x2, y2, z2 = pts[j]
            sx = x1 + (x2 - x1) * prog
            sy = y1 + (y2 - y1) * prog
            sr = (2.9 if (z1 + z2) > 0 else 1.7) * ps
            if self._busy:
                c.create_line(x1, y1, x2, y2, fill=accent, width=1.7)
                tx = x1 + (x2 - x1) * max(0.0, prog - 0.14)
                ty = y1 + (y2 - y1) * max(0.0, prog - 0.14)
                c.create_line(tx, ty, sx, sy, fill=bright, width=1.9)
            c.create_oval(sx - sr, sy - sr, sx + sr, sy + sr, fill=bright, outline="")

        order = sorted(range(len(pts)), key=lambda idx: pts[idx][2])
        for idx in order:
            px, py, pz = pts[idx]
            norm_z = max(0.0, min(1.0, (pz + 1.0) * 0.5))
            nr = (1.45 + norm_z * 2.9) * ps
            p_idx = min(6, int(norm_z * 6.99))
            c.create_oval(px - nr, py - nr, px + nr, py + nr, fill=palette[p_idx], outline="")
            if norm_z > 0.80:
                hr = nr * 0.44
                c.create_oval(px - hr, py - hr, px + hr, py + hr, fill=t["FG"], outline="")

        # 6. 内核：聚能呼吸光核 + 28 颗高频环绕微粒子
        core_pts = self._sphere.project_core(self._angle_y, self._angle_x, cx, cy, base_r * 0.92)
        for px, py, pz, sb in core_pts:
            cnz = max(0.0, min(1.0, (pz + 0.4) / 0.8))
            cr = (1.0 + cnz * 1.1) * sb * ps
            c.create_oval(px - cr, py - cr, px + cr, py + cr, fill=palette[4 if cnz < 0.45 else 6], outline="")

        ic_r = (7.8 + (2.8 * abs(math.sin(self._pulse_phase * 2.1)) if self._busy else 0.7 * math.sin(self._pulse_phase))) * ps
        c.create_oval(cx - ic_r - 7 * ps, cy - ic_r - 7 * ps, cx + ic_r + 7 * ps, cy + ic_r + 7 * ps, outline=palette[2], width=1.1)
        c.create_oval(cx - ic_r - 2.8 * ps, cy - ic_r - 2.8 * ps, cx + ic_r + 2.8 * ps, cy + ic_r + 2.8 * ps, outline=primary, width=1.4)
        c.create_oval(cx - ic_r * 0.62, cy - ic_r * 0.62, cx + ic_r * 0.62, cy + ic_r * 0.62, fill=bright, outline="")
        c.create_oval(cx - ic_r * 0.28, cy - ic_r * 0.28, cx + ic_r * 0.28, cy + ic_r * 0.28, fill=t["FG"], outline="")

        # 7. 前景星尘粒子环（从核心前方掠过，按 z 缩放半径与渐变）
        for px, py, pz, sb, phase in front_dust:
            nz = max(0.0, min(1.0, (pz + 1.45) / 2.9))
            tw = 0.86 + 0.14 * math.sin(self._pulse_phase * 1.8 + phase)
            pr = (1.05 + nz * 1.25) * sb * tw * ps
            idx = min(6, max(2, int(nz * 6.99)))
            c.create_oval(px - pr, py - pr, px + pr, py + pr, fill=palette[idx], outline="")

    # === 动画循环（隐藏时彻底停帧 0 FPS）===

    def _sync_orb_activity(self) -> None:
        self.set_dormant(not (self._brain_lit or self._busy or self.voice.listening))

    def set_dormant(self, dormant: bool) -> None:
        if dormant == self._orb_dormant:
            return
        self._orb_dormant = dormant
        if dormant:
            self._stop_anim()
            self._voice_blend = 0.0
            self._orb_tightness = 1.0
            self._draw_dormant_orb()
        else:
            self._start_anim()

    def _draw_dormant_orb(self) -> None:
        if self._orb_dormant and self._visible and (self._orb_overlay is None or self._orb_overlay._shown):
            self._render_orb_frame()

    def _start_anim(self) -> None:
        if self._anim_job is not None or not self._visible or self._orb_dormant:
            return
        self._orb_clock = OrbCadence(win32.request_interaction_timer)
        self._orb_last = time.monotonic()
        self._tick_anim()

    def _stop_anim(self) -> None:
        if clock := getattr(self, "_orb_clock", None):
            clock.reset()
        if self._anim_job is not None:
            try:
                self.root.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None

    def _sync_orb_position(self) -> None:
        mode = getattr(self, "_orb_mode", None)
        if self._orb_overlay is not None and self._visible and not (mode and mode.compact):
            try:
                ox = self.orb_canvas.winfo_rootx()
                oy = self.orb_canvas.winfo_rooty()
                self._orb_overlay.set_position(ox, oy)
            except Exception:
                pass

    def _render_orb_frame(self, *, animate: bool = False, active: bool = False, frames=1.0) -> None:
        mode = getattr(self, "_orb_mode", None)
        if mode and mode.compact:
            return
        if self._orb_overlay is None:
            if animate:
                self._sphere.step_all(
                    spark_mult=2.2 if active else 0.9,
                    core_mult=1.9 if active else 0.85,
                    dust_mult=1.75 if active else 0.85,
                )
            self._draw_neural_orb()
            return
        if animate:
            self._orb_overlay.step_particles(active=active, frames=frames)
        try:
            self._sync_orb_position()
            signal = None
            if getattr(getattr(self, "_conversation", None), "motion", False):
                now = time.monotonic()
                stream = getattr(self, "_reply_stream", None)
                if stream:
                    signal = ("writing" if stream.received else "wait", now - (stream.received or stream.started))
                elif now - getattr(self, "_reply_flash", 0) < .78:
                    signal = ("done", now - self._reply_flash)
            self._orb_overlay.render_and_blit(
                signal=signal,
                mic_level=getattr(getattr(self, "_voice_ui", None), "level", 0.) if self.voice.listening else 0.,
                angle_y=self._angle_y,
                angle_x=self._angle_x,
                pulse_phase=self._pulse_phase,
                busy=self._busy,
                voice_blend=self._voice_blend,
                tightness=self._orb_tightness,
            )
        except Exception:
            self._orb_overlay.destroy()
            self._orb_overlay = None
            self._draw_neural_orb()

    def _tick_anim(self) -> None:
        mode = getattr(self, "_orb_mode", None)
        if not self._visible or self._orb_dormant or (mode and mode.compact):
            self._orb_clock.reset()
            self._anim_job = None
            return

        now = time.monotonic()
        frames = min(.10, max(0., now - self._orb_last)) / .042
        self._orb_last = now
        active = self._busy or self.voice.listening
        target_tight = 0.86 if self._busy else 1.0
        target_voice = 1.0 if self.voice.listening else 0.0
        self._orb_tightness += (target_tight - self._orb_tightness) * (1 - .84 ** frames)
        self._voice_blend += (target_voice - self._voice_blend) * (1 - .78 ** frames)

        self._angle_y += (0.044 if active else 0.015) * frames
        self._angle_x = 0.34 + 0.12 * math.sin(self._pulse_phase * 0.38)
        self._pulse_phase += (0.14 if active else 0.048) * frames
        self._frame_count += 1

        self._render_orb_frame(animate=True, active=active, frames=frames)

        if self._busy:
            if panel := getattr(self, "_conversation", None):
                panel.activity(self._pulse_phase)

        # 思考态时每 8 帧轻量刷新状态指示点，并在超过 8 秒时温和提示
        if active and self._frame_count % 8 == 0:
            self._refresh_busy_hint()
            self._draw_status_badge()

        if self._orb_overlay is None:
            self._orb_clock.reset()
            delay_ms = max(60, round((time.monotonic() - now) * 2000))
        else:
            delay_ms = self._orb_clock.delay(
                now, time.monotonic(), interacting=self._orb_overlay.interacting(now),
                background=getattr(mode, "coasting", False),
            )
        self._anim_job = self.root.after(delay_ms, self._tick_anim)
