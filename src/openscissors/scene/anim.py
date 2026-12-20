"""Deterministic value evaluation for native scene channels."""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from ..animation import ease
from ..colors import Color, normalize, rgba
from ..effects import Mask, Picture
from .schema import (
    ColorTrack,
    ColorValue,
    Gradient,
    NoiseValue,
    NumberTrack,
    NumberValue,
    PaintValue,
    RandomValue,
    SceneMask,
    Transform,
)

_MASK64 = (1 << 64) - 1
_MASK32 = (1 << 32) - 1


def mix_seed(*parts: int) -> int:
    """Stable 31-bit seed mixing using FNV-1a over 32-bit words."""
    value = 2166136261
    for part in parts:
        word = int(part) & _MASK32
        for shift in (0, 8, 16, 24):
            value ^= (word >> shift) & 0xFF
            value = (value * 16777619) & _MASK32
    return value & 0x7FFFFFFF


def _hash64(seed: int, index: int) -> int:
    x = (int(seed) * 0x9E3779B97F4A7C15 + int(index) * 0xBF58476D1CE4E5B9) & _MASK64
    x ^= x >> 30
    x = (x * 0xBF58476D1CE4E5B9) & _MASK64
    x ^= x >> 27
    x = (x * 0x94D049BB133111EB) & _MASK64
    x ^= x >> 31
    return x


def _unit(seed: int, index: int) -> float:
    return (_hash64(seed, index) >> 11) / float(1 << 53)


def _signed(seed: int, index: int) -> float:
    return _unit(seed, index) * 2.0 - 1.0


def _smoothstep(value: float) -> float:
    return value * value * (3.0 - 2.0 * value)


def smooth_noise(seed: int, x: float) -> float:
    """Deterministic 1D value noise in [-1, 1] with smooth interpolation."""
    lattice = math.floor(x)
    fraction = x - lattice
    left = _signed(seed, lattice)
    right = _signed(seed, lattice + 1)
    return left + (right - left) * _smoothstep(fraction)


def noise_at(value: NoiseValue, frame: float, fps: Fraction, seed: int) -> float:
    seconds = frame / float(fps)
    effective = mix_seed(seed, value.seed)
    total = 0.0
    amplitude = 1.0
    norm = 0.0
    for octave in range(value.octaves):
        total += amplitude * smooth_noise(effective + octave * 1013, seconds * value.frequency * (2**octave))
        norm += amplitude
        amplitude *= 0.5
    return value.offset + value.amplitude * (total / norm)


def random_at(value: RandomValue, frame: float, seed: int) -> float:
    effective = mix_seed(seed, value.seed)
    bucket = math.floor(frame / value.every)
    sample = _unit(effective, bucket)
    return value.minimum + (value.maximum - value.minimum) * sample


def _track_at(track: NumberTrack, frame: float) -> float:
    keys = track.keys
    first = keys[0]
    if frame <= first.at:
        if track.extrapolate == "clamp" or len(keys) == 1:
            return first.value
        second = keys[1]
        slope = (second.value - first.value) / (second.at - first.at)
        return first.value + slope * (frame - first.at)
    last = keys[-1]
    if frame >= last.at:
        if track.extrapolate == "clamp" or len(keys) == 1:
            return last.value
        previous = keys[-2]
        slope = (last.value - previous.value) / (last.at - previous.at)
        return last.value + slope * (frame - last.at)
    low, high = 0, len(keys) - 1
    while high - low > 1:
        middle = (low + high) // 2
        if keys[middle].at <= frame:
            low = middle
        else:
            high = middle
    left, right = keys[low], keys[high]
    if frame == left.at:
        return left.value
    progress = (frame - left.at) / (right.at - left.at)
    return left.value + (right.value - left.value) * ease(progress, left.ease)


def evaluate_number(
    value: NumberValue, frame: float, fps: Fraction, seed: int = 0
) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, NumberTrack):
        return _track_at(value, frame)
    if isinstance(value, NoiseValue):
        return noise_at(value, frame, fps, seed)
    if isinstance(value, RandomValue):
        return random_at(value, frame, seed)
    raise ValueError(f"Unsupported numeric value: {value!r}")


def _mix_rgba(
    left: tuple[int, int, int, int], right: tuple[int, int, int, int], t: float
) -> tuple[int, int, int, int]:
    """Premultiplied interpolation matching the existing color helper."""
    left_weight, right_weight = left[3] * (1 - t), right[3] * t
    alpha = left_weight + right_weight
    if alpha:
        rgb = [
            max(0, min(255, int((left_weight * left[i] + right_weight * right[i]) / alpha + 0.5)))
            for i in range(3)
        ]
    else:
        rgb = [0, 0, 0]
    return (rgb[0], rgb[1], rgb[2], max(0, min(255, int(alpha + 0.5))))


def _color_track_at(track: ColorTrack, frame: float) -> str:
    keys = track.keys
    first = keys[0]
    if frame <= first.at:
        if track.extrapolate == "clamp" or len(keys) == 1:
            return normalize(first.value)
        second = keys[1]
        slope = (frame - first.at) / (second.at - first.at)
        return _rgba_hex(_mix_rgba(rgba(first.value), rgba(second.value), slope))
    last = keys[-1]
    if frame >= last.at:
        if track.extrapolate == "clamp" or len(keys) == 1:
            return normalize(last.value)
        previous = keys[-2]
        slope = (frame - last.at) / (last.at - previous.at)
        return _rgba_hex(_mix_rgba(rgba(last.value), rgba(previous.value), -slope))
    low, high = 0, len(keys) - 1
    while high - low > 1:
        middle = (low + high) // 2
        if keys[middle].at <= frame:
            low = middle
        else:
            high = middle
    left, right = keys[low], keys[high]
    if frame == left.at:
        return normalize(left.value)
    progress = (frame - left.at) / (right.at - left.at)
    return _rgba_hex(_mix_rgba(rgba(left.value), rgba(right.value), ease(progress, left.ease)))


def _rgba_hex(channels: tuple[int, int, int, int]) -> str:
    return normalize("#" + bytes(channels).hex())


def evaluate_color(
    value: ColorValue, frame: float, fps: Fraction, seed: int = 0
) -> str:
    if isinstance(value, ColorTrack):
        return _color_track_at(value, frame)
    if isinstance(value, str):
        return normalize(value)
    raise ValueError(f"Unsupported color value: {value!r}")


def evaluate_paint(
    value: PaintValue, frame: float, fps: Fraction, seed: int = 0
) -> Color | Gradient:
    if isinstance(value, Gradient):
        return value
    return evaluate_color(value, frame, fps, seed)


def is_gradient(value: PaintValue | None) -> bool:
    return isinstance(value, Gradient)


def value_is_static(value: Any) -> bool:
    """True when an animatable value does not depend on frame or scene seed."""
    if isinstance(value, (NumberTrack, NoiseValue, RandomValue, ColorTrack)):
        return False
    if isinstance(value, Transform):
        return all(
            value_is_static(getattr(value, name))
            for name in ("x", "y", "scale", "rotation", "opacity")
        )
    if isinstance(value, SceneMask):
        return all(
            value_is_static(getattr(value, name))
            for name in ("x", "y", "width", "height")
        )
    if isinstance(value, dict):
        return all(value_is_static(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(value_is_static(item) for item in value)
    return True


@dataclass(frozen=True)
class TransformValues:
    x: float
    y: float
    scale: float
    rotation: float
    opacity: float
    anchor_x: float = 0.5
    anchor_y: float = 0.5

    def picture_xy(self) -> tuple[float, float]:
        """Place the anchor point at (x, y) with rotation/scale pivoting on it.

        Picture composites rotate and scale around the canvas centre, then map
        that centre to (x, y). Compensating for the anchor offset in the
        rotated/scaled frame makes the anchor itself the real pivot.
        """
        angle = math.radians(self.rotation)
        cos_a = math.cos(angle)
        sin_a = math.sin(angle)
        dx = 0.5 - self.anchor_x
        dy = 0.5 - self.anchor_y
        m00 = self.scale * cos_a
        m01 = self.scale * sin_a
        return (self.x + m00 * dx + m01 * dy, self.y - m01 * dx + m00 * dy)


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def evaluate_transform(
    transform: Transform, frame: float, fps: Fraction, seed: int = 0
) -> TransformValues:
    x = evaluate_number(transform.x, frame, fps, seed)
    y = evaluate_number(transform.y, frame, fps, seed)
    scale = _clamp(evaluate_number(transform.scale, frame, fps, seed), 0.0001, 64.0)
    rotation = evaluate_number(transform.rotation, frame, fps, seed)
    opacity = _clamp(evaluate_number(transform.opacity, frame, fps, seed), 0.0, 1.0)
    anchor_x = _clamp(evaluate_number(transform.anchor_x, frame, fps, seed), 0.0, 1.0)
    anchor_y = _clamp(evaluate_number(transform.anchor_y, frame, fps, seed), 0.0, 1.0)
    return TransformValues(
        x=x,
        y=y,
        scale=scale,
        rotation=rotation,
        opacity=opacity,
        anchor_x=anchor_x,
        anchor_y=anchor_y,
    )


def evaluate_mask(
    mask: SceneMask, frame: float, fps: Fraction, seed: int = 0
) -> Mask:
    return Mask(
        shape=mask.shape,
        x=_clamp(evaluate_number(mask.x, frame, fps, seed), 0.0, 1.0),
        y=_clamp(evaluate_number(mask.y, frame, fps, seed), 0.0, 1.0),
        width=_clamp(evaluate_number(mask.width, frame, fps, seed), 0.0001, 1.0),
        height=_clamp(evaluate_number(mask.height, frame, fps, seed), 0.0001, 1.0),
        feather=mask.feather,
        invert=mask.invert,
        action="clip",
    )


def evaluate_picture(
    transform: Transform,
    mask: SceneMask | None,
    blend: str,
    frame: float,
    fps: Fraction,
    seed: int = 0,
    *,
    fit: str = "contain",
) -> Picture:
    values = evaluate_transform(transform, frame, fps, seed)
    picture_x, picture_y = values.picture_xy()
    return Picture(
        x=picture_x,
        y=picture_y,
        scale=_clamp(values.scale, 0.0001, 64.0),
        rotation=values.rotation,
        opacity=_clamp(values.opacity, 0.0, 1.0),
        fit=fit,
        blend=blend,
        mask=None if mask is None else evaluate_mask(mask, frame, fps, seed),
    )
