"""One sRGB color representation for the SDK, project files and libass."""

import colorsys
import re
from functools import lru_cache
from typing import Annotated

from PIL import ImageColor
from pydantic import AfterValidator, Field


def _component(text, scale=1.0):
    value = float(text[:-1]) / 100 if text.endswith("%") else float(text) / scale
    if not 0 <= value <= 1:
        raise ValueError("Color component outside its range")
    return value


def _angle(text):
    for suffix, scale in (("turn", 1), ("grad", 400), ("deg", 360), ("rad", 6.283185307179586)):
        if text.endswith(suffix):
            return (float(text[: -len(suffix)]) / scale) % 1
    return (float(text) / 360) % 1


@lru_cache(maxsize=512)
def rgba(color: str) -> tuple[int, int, int, int]:
    text = color.strip().lower()
    if text == "transparent":
        return 0, 0, 0, 0
    if text in ImageColor.colormap or re.fullmatch(
        r"#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})", text
    ):
        return ImageColor.getcolor(text, "RGBA")
    match = re.fullmatch(r"(rgb|hsl)a?\(([^()]+)\)", text)
    if not match:
        raise ValueError("Expected an HTML color name, hexadecimal, RGB(A) or HSL(A)")
    kind, body = match.groups()
    if "," in body:
        parts = [v.strip() for v in body.split(",")]
    else:
        values, sep, alpha = body.partition("/")
        parts = values.split()
        if len(parts) != 3:
            raise ValueError("Expected three color channels")
        if sep:
            parts.append(alpha.strip())
    if len(parts) not in (3, 4):
        raise ValueError("Expected three channels and optional alpha")
    if kind == "rgb":
        rgb = [_component(v, 255) for v in parts[:3]]
    else:
        if not all(v.endswith("%") for v in parts[1:3]):
            raise ValueError("HSL saturation and lightness require percentages")
        rgb = colorsys.hls_to_rgb(_angle(parts[0]), _component(parts[2]), _component(parts[1]))
    alpha = _component(parts[3]) if len(parts) == 4 else 1
    return tuple(int(v * 255 + 0.5) for v in (*rgb, alpha))


def normalize(value: str) -> str:
    channels = rgba(value)
    return "#" + bytes(channels if channels[-1] != 255 else channels[:3]).hex().upper()


def opaque(value: str) -> str:
    if rgba(value)[3] != 255:
        raise ValueError("Expected an opaque color")
    return value


Color = Annotated[
    str,
    Field(max_length=200, description="HTML name, #RGB[A], #RRGGBB[AA], rgb(a) or hsl(a)"),
    AfterValidator(normalize),
]
Opaque = Annotated[Color, AfterValidator(opaque)]
