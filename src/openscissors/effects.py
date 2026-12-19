"""Portable, declarative controls. Coordinates are normalized to the canvas."""

from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from .animation import Ease, ease
from .colors import Color, Opaque
from .timing import Count, Record

Unit = Annotated[float, Field(ge=0, le=1)]
RGB = tuple[float, float, float]
Point = tuple[Unit, Unit]


class Key(Record):
    channel: Literal[
        "x",
        "y",
        "scale",
        "rotation",
        "opacity",
        "exposure",
        "saturation",
        "mask_x",
        "mask_y",
        "mask_w",
        "mask_h",
    ]
    frame: int
    value: float
    ease: Ease = "linear"


class Mask(Record):
    shape: Literal["ellipse", "rectangle"] = "ellipse"
    x: Unit = 0.5
    y: Unit = 0.5
    width: Unit = 0.25
    height: Unit = 0.25
    feather: Unit = 0
    invert: bool = False
    action: Literal["clip", "blur", "grade"] = "clip"
    radius: int = Field(default=12, gt=0, le=200)


class Grade(Record):
    exposure: float = Field(default=0, ge=-16, le=16)
    contrast: float = Field(default=1, ge=0, le=8)
    saturation: float = Field(default=1, ge=0, le=8)
    hue: float = Field(default=0, ge=-360, le=360)
    tint: float = Field(default=0, ge=-1, le=1)
    colorize: Color = "#00000000"
    temperature: float = Field(default=0, ge=-1, le=1)
    lift: RGB = (0, 0, 0)
    gamma: RGB = (1, 1, 1)
    gain: RGB = (1, 1, 1)
    offset: RGB = (0, 0, 0)
    curve: tuple[Point, ...] = ()
    red_curve: tuple[Point, ...] = ()
    green_curve: tuple[Point, ...] = ()
    blue_curve: tuple[Point, ...] = ()
    shadows: Color = "#00000000"
    highlights: Color = "#00000000"
    lut: str | None = None

    @model_validator(mode="after")
    def check(self) -> Self:
        if min(self.gamma) <= 0 or any(
            a[0] >= b[0]
            for curve in (self.curve, self.red_curve, self.green_curve, self.blue_curve)
            for a, b in zip(curve, curve[1:], strict=False)
        ):
            raise ValueError("Gamma must be positive and curve inputs strictly increasing")
        return self


class Shadow(Record):
    """Canvas-space drop shadow for a transformed layer."""

    color: Color = "#000000A0"
    offset: tuple[float, float] = (0.01, 0.02)
    blur: float = Field(default=0.015, ge=0, le=0.5)

    @model_validator(mode="after")
    def check_offset(self) -> Self:
        if any(abs(value) > 1 for value in self.offset):
            raise ValueError("Shadow offset is normalized to canvas width and height")
        return self


class Picture(Record):
    x: float = 0.5
    y: float = 0.5
    scale: float = Field(default=1, gt=0, le=64)
    rotation: float = 0
    opacity: Unit = 1
    fit: Literal["contain", "cover", "stretch"] = "contain"
    blend: Literal["normal", "screen", "multiply", "add"] = "normal"
    crop: tuple[Unit, Unit, Unit, Unit] = (0, 0, 1, 1)
    corners: tuple[Point, Point, Point, Point] | None = None
    chroma: tuple[Unit, Unit, Unit] | Opaque | None = None
    tolerance: Unit = 0.2
    mask: Mask | None = None
    corner_radius: float = Field(
        default=0,
        ge=0,
        le=0.5,
        description="Corner radius as a fraction of the cropped layer's shorter side",
    )
    blur: float = Field(
        default=0,
        ge=0,
        le=0.5,
        description="Layer Gaussian blur sigma as a fraction of the canvas's shorter side",
    )
    drop_shadow: Shadow | None = None
    grain: float = Field(
        default=0,
        ge=0,
        le=0.5,
        description="Deterministic monochrome film grain amplitude as a fraction of full scale",
    )
    grain_seed: int = Field(default=0, ge=0, le=2147483647)
    halation: float = Field(
        default=0,
        ge=0,
        le=1,
        description="Red-orange highlight bloom strength",
    )
    halation_threshold: Unit = 0.75
    halation_radius: float = Field(default=0.012, gt=0, le=0.25)
    diffusion: float = Field(
        default=0,
        ge=0,
        le=1,
        description="Soft highlight diffusion blend toward a blurred copy",
    )
    diffusion_radius: float = Field(default=0.015, gt=0, le=0.25)
    grade: Grade = Grade()
    keys: tuple[Key, ...] = ()

    @model_validator(mode="after")
    def check(self) -> Self:
        left, t, r, b = self.crop
        if left >= r or t >= b:
            raise ValueError("Empty crop")
        if len({(k.channel, k.frame) for k in self.keys}) != len(self.keys):
            raise ValueError("Duplicate keyframe")
        for k in self.keys:
            if k.channel.startswith("mask_"):
                if not self.mask:
                    raise ValueError("Mask key requires a mask and normalized value")
                if k.channel in ("mask_w", "mask_h"):
                    if not 0 < k.value <= 1:
                        raise ValueError(
                            "Mask size key requires a normalized positive value up to 1"
                        )
                elif not 0 <= k.value <= 1:
                    raise ValueError("Mask key requires a mask and normalized value")
            elif k.channel in ("exposure", "saturation"):
                Grade(**{k.channel: k.value})
            else:
                Picture(**{k.channel: k.value})
        return self

    def at(self, channel: str, n: int, default: float) -> float:
        if not self.keys:
            return default
        points = _channels(self.keys).get(channel)
        if not points:
            return default
        if n <= points[0].frame:
            return points[0].value
        for a, b in zip(points, points[1:], strict=False):
            if n < b.frame:
                t = (n - a.frame) / (b.frame - a.frame)
                value = a.value + ease(t, a.ease) * (b.value - a.value)
                bounds = {
                    "opacity": (0, 1),
                    "mask_x": (0, 1),
                    "mask_y": (0, 1),
                    "mask_w": (0.0001, 1),
                    "mask_h": (0.0001, 1),
                    "scale": (0.0001, 64),
                    "exposure": (-16, 16),
                    "saturation": (0, 8),
                }
                if channel in bounds:
                    low, high = bounds[channel]
                    value = max(low, min(high, value))
                return value
        return points[-1].value



class CardText(Record):
    """A line block drawn inside a declarative card, sized relative to the canvas."""

    text: str = ""
    font_file: str | None = None
    size: float = Field(default=0.08, gt=0, le=1)
    color: Color = "#FFFFFF"
    weight: Literal["regular", "bold"] = "regular"
    align: Literal["left", "center", "right"] = "left"
    leading: float = Field(default=1.2, ge=0.5, le=3)


class Card(Record):
    """A resolution-independent panel rasterized to an RGBA buffer at render size."""

    box: tuple[Unit, Unit, Unit, Unit] = (0.05, 0.05, 0.9, 0.9)
    radius: float = Field(default=0.03, ge=0, le=0.5)
    fill: Color = "#000000CC"
    gradient: tuple[Color, Color] | None = None
    border: Color = "#00000000"
    border_width: float = Field(default=0, ge=0, le=0.25)
    padding: float = Field(default=0.06, ge=0, le=0.5)
    lines: tuple[CardText, ...] = ()

    @model_validator(mode="after")
    def check_box(self) -> Self:
        x, y, width, height = self.box
        if width <= 0 or height <= 0 or x + width > 1 + 1e-9 or y + height > 1 + 1e-9:
            raise ValueError("Card box must fit inside the normalized canvas")
        return self

class Transition(Record):
    kind: Literal["dissolve", "wipe", "luma", "dip", "push"] = "dissolve"
    frames: Count = 6
    color: Opaque = "#000000"
    ease: Ease = "linear"
    blend: Literal["display", "linear"] = "display"
    direction: Literal[
        "left-to-right", "right-to-left", "top-to-bottom", "bottom-to-top"
    ] = "left-to-right"
    feather: float = Field(
        default=0,
        ge=0,
        le=0.5,
        description="Edge softness as a fraction of the canvas's shorter side for wipe and push",
    )
    motion_blur: Unit = Field(
        default=0,
        description="Peak directional blur strength for push transitions",
    )

    @model_validator(mode="before")
    @classmethod
    def _blend_alias(cls, data):
        if isinstance(data, dict) and data.get("blend") == "linear_light":
            return {**data, "blend": "linear"}
        return data


@lru_cache(maxsize=128)
def _channels(keys):
    groups = {}
    for k in sorted(keys, key=lambda k: k.frame):
        groups.setdefault(k.channel, []).append(k)
    return groups
