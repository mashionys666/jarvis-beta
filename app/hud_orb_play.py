"""Geometry and timing shared with the generated cockpit. No microphone or input hooks."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import math


HOLD_SECONDS = .64
GATHER_SECONDS = .68
GLOW_SECONDS = 1.32
RETURN_SECONDS = .92
TAP_SECONDS = .28


@lru_cache(maxsize=1)
def silhouettes():
    """Ordered contour samples in window coordinates, independent of pixel density."""
    heart, star, wings, wink = [], [], [], []
    def corner(j):
        r = .309 if j % 2 == 0 else .146
        a = j * math.pi / 5
        return r * math.sin(a), -r * math.cos(a)

    for i in range(240):
        t = math.tau * i / 240
        x = 16 * math.sin(t) ** 3
        y = 13*math.cos(t) - 5*math.cos(2*t) - 2*math.cos(3*t) - math.cos(4*t)
        heart.append((x * .018, -(y + 2.5) * .018))
        vertex, u = divmod(i / 24, 1)
        star.append(tuple(a + (b - a) * u for a, b in zip(corner(vertex), corner(vertex + 1))))
    for sign in (-1, 1):
        for j in range(90):
            a = j * math.tau / 90
            u = .5 - .5 * math.cos(a)
            wings.append((sign * (.022 + .29*u - .13*u**9 + .042*math.sin(a)),
                          -.24 * math.sin(a) * (.7 + u*.65) - .032*u))
        for j in range(18):
            u = j/17
            wings.append((sign * (.009 + .088*u*u), -.096 - .113*u))
    wings.extend((.009 * math.sin(j), -.117 + .014*j) for j in range(24))
    for j in range(132):
        a = math.tau*j/132
        wink.append((.282*math.cos(a), .282*math.sin(a)))
    for j in range(24):
        a = math.tau*j/24
        wink.append((-.107 + .019*math.cos(a), -.061 + .051*math.sin(a)))
        wink.append((.055 + .11*j/23, -.053 - .032*math.sin(a/2)))
    wink.extend((.157*math.sin(j/24-1.23), .006+.153*math.cos(j/24-1.23)) for j in range(60))
    return tuple(tuple((round(x, 5), round(y, 5)) for x, y in shape) for shape in (heart, star, wings, wink))


@dataclass(frozen=True)
class OrbCue:
    form: int = 0
    blend: float = 0.
    charge: float = 0.
    swing: float = 0.


class OrbPlay:
    """Resolve taps, holds and a little inertia on the existing paint clock."""
    def __init__(self):
        self.form = -1
        self.reset()

    def reset(self):
        self.pressed = self.pending = self.started = None
        self.double = self.held = False
        self.kick = 0.

    def press(self, point, now):
        self.double = bool(self.pending and now <= self.pending[0] and math.dist(point, self.pending[1]) <= 9)
        self.pending = None
        self.pressed, self.held = now, False

    def cancel_press(self):
        self.pressed = None
        self.double = self.held = False

    def _hold(self, now):
        if self.pressed is not None and not self.held and now - self.pressed >= HOLD_SECONDS:
            self.held = True
            self.form = (self.form + 1) % len(silhouettes())
            self.started = self.pressed + HOLD_SECONDS

    def release(self, point, now, *, tap, drag_dx=0):
        if tap:
            self._hold(now)
            if not self.held:
                if self.double:
                    self.cancel_press()
                    return True
                self.pending = now + TAP_SECONDS, point
        elif drag_dx:
            self.kick = max(-1., min(1., drag_dx / 90))
            self.released = now
        self.cancel_press()
        return False

    def open_due(self, now):
        if self.pending and now >= self.pending[0]:
            self.pending = None
            return True
        return False

    def sample(self, now):
        self._hold(now)
        charge = blend = swing = 0.
        if self.pressed is not None and not self.held:
            charge = min(1., (now - self.pressed) / HOLD_SECONDS)
        elif self.pending:
            charge = .46 * math.sin(math.pi * max(0., self.pending[0] - now) / TAP_SECONDS)
        if self.started is not None:
            age = now - self.started
            end = GATHER_SECONDS + GLOW_SECONDS + RETURN_SECONDS
            t = max(0., min(1., age / GATHER_SECONDS, (end - age) / RETURN_SECONDS))
            blend = t*t*(3 - 2*t)
            charge = max(0., 1 - age / GATHER_SECONDS)
            if age >= end:
                self.started = None
        if self.kick:
            age = now - self.released
            if age > 1.4:
                self.kick = 0.
            else:
                swing = self.kick * math.sin(age * 13) * math.exp(-age * 4)
        return OrbCue(self.form, blend, charge, swing)
