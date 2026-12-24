"""Fine dust on inclined orbits, shared by the compact and full native HUD."""
from __future__ import annotations

import math

from app import hud_orb_play as play


def cockpit_orbits():
    """Small, public rendering data only. No user state or runtime dependencies."""
    return dict(belts=OrbitDust.BELTS, shapes=play.silhouettes(), hold=play.HOLD_SECONDS,
                gather=play.GATHER_SECONDS, glow=play.GLOW_SECONDS, release=play.RETURN_SECONDS)


class OrbitDust:
    # Count, semi-major axis in window widths, tilt, foreshortening,
    # radial spread, vertical spread, relative speed, luminance, coherent strand.
    BELTS = (
        (1088, .491, -.58, .435, .013, .017, 1., 1., False),
        (576, .449, -.58, .42, .0014, .002, 1., .60, True),
        (512, .478, .84, .635, .009, .020, -.61, .84, False),
        (384, .435, .89, .62, .026, .046, -.60, .58, False),
        (512, .428, -.44, .58, .051, .266, .47, .72, False),
    )
    count = sum(belt[0] for belt in BELTS)

    def __init__(self):
        import numpy as np

        rng = np.random.default_rng(7891)
        specs = np.array(self.BELTS, dtype=np.float32)
        spec = np.repeat(specs[:, 1:], specs[:, 0].astype(np.int32), axis=0)
        axis, tilt, incline, width, height, direction, light, strand = spec.T
        self.theta = rng.uniform(0, math.tau, self.count).astype(np.float32)
        self.phase = rng.uniform(0, math.tau, self.count).astype(np.float32)
        # The fine inner strand stays coherent while the loose dust shears past.
        self.strand = np.flatnonzero(strand)
        self.theta[self.strand] = np.linspace(0., math.tau, len(self.strand), endpoint=False)
        self.radius = np.clip(rng.normal(axis, width), .32, .57).astype(np.float32)
        self.rate = direction * (.46 / self.radius) ** 1.5 * .45
        self.rate[self.strand] = self.rate[self.strand].mean()
        self.tilt = tilt
        self.incline = np.clip(rng.normal(incline, height), -.94, .94).astype(np.float32)
        self.depth = np.sqrt(1 - self.incline ** 2)
        self.height = rng.normal(0, height * .54).astype(np.float32)
        self.light = light * (.28 + rng.random(self.count, dtype=np.float32) ** 3 * 1.65)
        self.stars = np.flatnonzero(self.light > 1.57)
        self.shapes = np.asarray(play.silhouettes(), dtype=np.float32)
        self.slot = (np.arange(self.count) * 137) % self.shapes.shape[1]
        self.shimmer = rng.normal(0, .009, (2, self.count)).astype(np.float32)

    def project(self, phase, tilt, pitch, energy):
        """Rotate in each orbital plane, then tip the entire system toward the pointer."""
        import numpy as np

        theta = self.theta + phase * self.rate
        angle = self.tilt + .07 * math.sin(.47 * phase) + tilt
        wave = np.sin(3 * theta - phase)
        radius = self.radius * (1 + .026 * wave + .038 * energy)
        u, v = radius * np.cos(theta), radius * np.sin(theta)
        z = v * self.depth
        v = v * self.incline + self.height + z * pitch
        cs, sn = np.cos(angle), np.sin(angle)
        x, y = u * cs - v * sn, u * sn + v * cs
        # Leave room for the glow kernel even at 210 px. The diagonal wings
        # can still extend farther than the sphere's interaction radius.
        edge = np.clip((.478 - np.maximum(np.abs(x), np.abs(y))) * 24, 0, 1)
        rim = np.clip((x*x + y*y - .048) * 17, 0, 1)
        visibility = np.where(z < 0, rim, .50 + .50 * rim)
        crest = np.maximum(0., np.cos(3. * theta - phase * 1.89 + self.tilt)) ** 6
        pulse = .88 + .18 * np.cos(self.phase + 2.4 * phase) + .46 * crest
        weight = self.light * visibility * edge * pulse * (1. + .8 * z + .26 * energy)
        weight[self.strand] *= .16 + crest[self.strand] * 1.6
        return x, y, weight

    def paint(self, buf, phase, tilt, pitch, energy, base, accent, bright, splat, cue=None):
        """Use four pixels per mote. Reserve the glow kernel for stars and the strand."""
        import numpy as np

        size = buf.shape[0]
        if cue:
            tilt += cue.swing * .32 + cue.charge * .28
        x, y, weight = self.project(phase, tilt, pitch, energy)
        if cue and cue.charge:
            x *= 1 - .23 * cue.charge
            y *= 1 - .23 * cue.charge
        if cue and cue.blend:
            # Preserve the drifting halo outside the figure. The orbital clock
            # keeps advancing, so release always finds the dust on its new orbit.
            take = self.BELTS[-1][0]
            points = self.shapes[cue.form, self.slot[:-take]]
            tx = points[:, 0] * (1 - .21 * math.sin(phase * 5.5)**2 if cue.form == 2 else 1)
            ty = points[:, 1] + .012 * math.sin(phase * 3)
            for axis, goal, noise in zip((x, y), (tx, ty), self.shimmer):
                axis[:-take] += (goal + noise[:-take] - axis[:-take]) * cue.blend
            shine = (.85 + .33 * np.cos(self.phase + phase * 3)) * self.light
            weight[:-take] += (shine[:-take] - weight[:-take]) * cue.blend
        mix = np.clip(.32 + .94 * x - .52 * y, 0, 1)
        x, y = (x + .5) * size, (y + .5) * size
        weight *= min(1.38, size / 335.) ** 1.4
        valid = (x >= 0) & (y >= 0) & (x < size - 1) & (y < size - 1) & (weight > .005)
        px, py = x[valid], y[valid]
        ix, iy = px.astype(np.int32), py.astype(np.int32)
        dx, dy = px - ix.astype(np.float32), py - iy.astype(np.float32)
        offsets = np.array([0, 1, size, size + 1], dtype=np.int32)
        indices = ((ix + iy * size)[:, None] + offsets).ravel()
        a = np.stack(((1-dx)*(1-dy), dx*(1-dy), (1-dx)*dy, dx*dy), axis=1)
        a *= weight[valid, None]
        tint = mix[valid]
        for channel in range(3):
            color = base[channel] + tint * (accent[channel] - base[channel])
            np.add.at(buf[..., channel].ravel(), indices, (a * color[:, None]).ravel())
        np.add.at(buf[..., 3].ravel(), indices, a.ravel())
        ids = self.stars
        halo = np.empty((len(ids), 4), dtype=np.float32)
        halo[:, :3] = bright
        halo[:, 3] = 1.
        splat(buf, x[ids], y[ids], halo * (.19 * weight[ids, None]), 0)
        ids = self.strand
        ribbon = np.ones((len(ids), 4), dtype=np.float32)
        ribbon[:, :3] = base + mix[ids, None] * (accent - base)
        splat(buf, x[ids], y[ids], ribbon * (.42 * weight[ids, None]), 1)
