"""Stateless motion functions for scripts and declarative timeline keyframes."""

from bisect import bisect_right
from collections.abc import Sequence
from math import cos, exp, sin, sqrt
from typing import Literal

from pydantic import Field

from .colors import normalize, rgba
from .timing import Record


class Bezier(Record):
    kind: Literal["bezier"] = "bezier"
    x1: float = Field(ge=0, le=1)
    y1: float
    x2: float = Field(ge=0, le=1)
    y2: float

    def evaluate(self, t: float) -> float:
        def cubic(u, a, b):
            return 3 * u * (1 - u) ** 2 * a + 3 * u * u * (1 - u) * b + u**3

        lo, hi = 0.0, 1.0
        for _ in range(27):
            u = (lo + hi) * 0.5
            if cubic(u, self.x1, self.x2) < t:
                lo = u
            else:
                hi = u
        return cubic((lo + hi) * 0.5, self.y1, self.y2)


class Spring(Record):
    kind: Literal["spring"] = "spring"
    stiffness: float = Field(default=150, gt=0, le=1e6)
    damping: float = Field(default=18, ge=0, le=1e5)
    mass: float = Field(default=1, ge=0.0001, le=1000)
    seconds: float = Field(default=1, gt=0, le=120)
    clamp: bool = False

    def response(self, time: float) -> float:
        """Unit step of a damped oscillator starting from rest."""
        if time <= 0:
            return 0.0
        k = self.stiffness / self.mass
        decay = self.damping / (2 * self.mass)
        d = decay**2 - k
        if abs(d) < 1e-9:
            delta = exp(-decay * time) * (1 + decay * time)
        elif d < 0:
            w = sqrt(-d)
            delta = exp(-decay * time) * (cos(w * time) + decay / w * sin(w * time))
        else:
            fast = -decay - sqrt(d)
            slow = k / fast
            delta = (fast * exp(slow * time) - slow * exp(fast * time)) / (fast - slow)
        return 1 - max(0, delta) if self.clamp else 1 - delta


Ease = Literal["linear", "hold", "smooth", "in", "out", "in-out"] | Bezier | Spring


def ease(t: float, curve: Ease = "linear") -> float:
    if t <= 0 or t >= 1:
        return min(1, max(0, t))
    if isinstance(curve, Bezier):
        return curve.evaluate(t)
    if isinstance(curve, Spring):
        return curve.response(t * curve.seconds)
    if curve == "hold":
        return 0.0
    if curve == "smooth":
        return t * t * (3 - 2 * t)
    if curve == "in":
        return t**3
    if curve == "out":
        return 1 - (1 - t) ** 3
    if curve == "in-out":
        return 4 * t**3 if t < 0.5 else 1 - 4 * (1 - t) ** 3
    if curve != "linear":
        raise ValueError("Unknown easing curve")
    return t


def _segment(frame, frames, values, curve):
    if (
        len(frames) != len(values)
        or len(frames) < 2
        or any(a >= b for a, b in zip(frames, frames[1:], strict=False))
    ):
        raise ValueError("Use at least two increasing frame positions and matching values")
    i = min(len(frames) - 2, max(0, bisect_right(frames, frame) - 1))
    return i, ease((frame - frames[i]) / (frames[i + 1] - frames[i]), curve)


def interpolate(
    frame: float, frames: Sequence[float], values: Sequence[float], curve: Ease = "linear"
) -> float:
    i, t = _segment(frame, frames, values, curve)
    return values[i] + (values[i + 1] - values[i]) * t


def interpolate_colors(
    frame: float, frames: Sequence[float], colors: Sequence[str], curve: Ease = "linear"
) -> str:
    """Interpolate premultiplied sRGB, keeping transparent edges chromatically stable."""
    i, t = _segment(frame, frames, colors, curve)
    t = max(0, min(1, t))
    a, b = rgba(colors[i]), rgba(colors[i + 1])
    left, right = a[3] * (1 - t), b[3] * t
    alpha = left + right
    rgb = (
        [int((left * a[j] + right * b[j]) / alpha + 0.5) for j in range(3)]
        if alpha
        else [0] * 3
    )
    return normalize("#" + bytes([*rgb, int(alpha + 0.5)]).hex())
