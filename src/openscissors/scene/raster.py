"""Software rasterization and RGBA compositing for native scenes."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from ..colors import normalize, rgba
from ..effects import Mask, Picture
from ..timing import Record
from .anim import evaluate_color, evaluate_number, evaluate_paint
from .media import MediaCache
from .schema import (
    Box,
    ChartLayer,
    ChartPoint,
    Gradient,
    PaintValue,
    PathLayer,
    SceneAsset,
    SceneCaption,
    SpectrumLayer,
    SvgLayer,
    TextLayer,
    WaveformLayer,
    render_template,
)

SS_THRESHOLD = 1_000_000


def _ss(width: int, height: int) -> int:
    return 2 if width * height <= SS_THRESHOLD else 1


def _rgba_array(color: str) -> np.ndarray:
    return np.asarray(rgba(color), dtype=np.uint8)


def _normalize_hex(channels: tuple[int, int, int, int]) -> str:
    return normalize("#" + bytes(channels).hex())


# ---------------------------------------------------------------------------
# Fonts and text layout


@dataclass(frozen=True)
class FontFace:
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont
    path: str | None
    fallback: bool


def _font_candidates(weight: int, italic: bool) -> tuple[str, ...]:
    bold = weight >= 600
    if bold and italic:
        return (
            "DejaVuSans-BoldOblique.ttf",
            "DejaVuSans-Bold.ttf",
            "DejaVuSans-Oblique.ttf",
            "DejaVuSans.ttf",
        )
    if bold:
        return ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf")
    if italic:
        return ("DejaVuSans-Oblique.ttf", "DejaVuSans.ttf")
    return ("DejaVuSans.ttf",)


def load_font(
    family: str,
    font_file: str | None,
    font_index: int,
    size: int,
    *,
    weight: int = 400,
    italic: bool = False,
    root: Path | str = ".",
) -> FontFace:
    """Load a project font or a deterministic DejaVu fallback.

    Explicit font files must exist inside the project root; a missing file is a
    hard error. Missing named families fall back to bundled system DejaVu.
    """
    size = max(1, int(size))
    if font_file:
        base = Path(root).resolve()
        path = (base / font_file).resolve()
        if not path.is_relative_to(base):
            raise ValueError(f"Font file escapes the project root: {font_file}")
        if not path.is_file():
            raise ValueError(f"Missing font file: {font_file}")
        try:
            return FontFace(
                ImageFont.truetype(str(path), size, index=font_index), str(path), False
            )
        except OSError as exc:
            raise ValueError(f"Invalid font file: {font_file}") from exc
    for name in _font_candidates(weight, italic):
        try:
            return FontFace(ImageFont.truetype(name, size), name, False)
        except OSError:
            continue
    try:
        return FontFace(ImageFont.load_default(size=size), None, True)
    except TypeError:
        return FontFace(ImageFont.load_default(), None, True)


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (
        0x2E80 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0xFF00 <= code <= 0xFFEF
    )


def _tokens(line: str) -> list[str]:
    result: list[str] = []
    buffer = ""
    for char in line:
        if char.isspace():
            if buffer:
                result.append(buffer)
                buffer = ""
            result.append(" ")
        elif _is_cjk(char):
            if buffer:
                result.append(buffer)
                buffer = ""
            result.append(char)
        else:
            buffer += char
    if buffer:
        result.append(buffer)
    return result


def _line_width(font, text: str, spacing_px: float) -> float:
    if not text:
        return 0.0
    if spacing_px == 0:
        return float(font.getlength(text))
    return float(sum(font.getlength(char) for char in text)) + spacing_px * (len(text) - 1)


def _wrap_line(
    font, line: str, max_width: float, spacing_px: float, wrap: bool
) -> list[str]:
    if not wrap or max_width <= 0:
        return [line]
    tokens = _tokens(line)
    lines: list[str] = []
    current = ""
    for token in tokens:
        if token == " " and not current:
            continue
        candidate = current + token
        if _line_width(font, candidate, spacing_px) <= max_width or not current:
            if _line_width(font, candidate, spacing_px) > max_width and not current:
                # A single token wider than the box: split by character.
                piece = ""
                for char in token:
                    if piece and _line_width(font, piece + char, spacing_px) > max_width:
                        lines.append(piece)
                        piece = char
                    else:
                        piece += char
                if piece:
                    current = piece
                else:
                    current = ""
            else:
                current = candidate
        else:
            lines.append(current.rstrip())
            current = "" if token == " " else token
    if current or not lines:
        lines.append(current.rstrip())
    return lines


def _layout(
    text: str,
    font,
    *,
    size_px: int,
    box_px: tuple[float, float, float, float],
    line_height: float,
    spacing_em: float,
    align: str,
    valign: str,
    wrap: bool,
) -> tuple[list[str], list[float], float]:
    spacing_px = spacing_em * size_px
    lines: list[str] = []
    for raw in text.split("\n"):
        lines.extend(_wrap_line(font, raw, box_px[2], spacing_px, wrap))
    if not lines:
        lines = [""]
    widths = [_line_width(font, line, spacing_px) for line in lines]
    line_height_px = float(size_px) * line_height
    return lines, widths, line_height_px


class TextMetrics(Record):
    """Measured layout of a text layer at a concrete output resolution."""

    text: str
    lines: tuple[str, ...]
    line_widths: tuple[float, ...]
    font_size_px: float
    line_height_px: float
    box: tuple[float, float, float, float]
    bounds: tuple[float, float, float, float]
    overflow: bool
    fallback_font: bool
    font_source: str


def measure_text(
    text: str,
    *,
    width: int,
    height: int,
    box: Box | None = None,
    font_family: str = "Arial",
    font_file: str | None = None,
    font_index: int = 0,
    size: float = 0.08,
    weight: int = 400,
    italic: bool = False,
    line_height: float = 1.2,
    letter_spacing: float = 0.0,
    wrap: bool = True,
    fit: Literal["none", "shrink"] = "none",
    align: Literal["left", "center", "right"] = "left",
    valign: Literal["top", "middle", "bottom"] = "top",
    root: Path | str = ".",
) -> TextMetrics:
    """Measure wrapped text for a normalized box and optional shrink-to-fit."""
    box = box or Box(x=0.05, y=0.05, width=0.9, height=0.9)
    unit = min(width, height)
    box_px = (
        box.x * width,
        box.y * height,
        box.width * width,
        box.height * height,
    )
    base_size = max(1, round(size * unit))
    sizes = [base_size]
    if fit == "shrink":
        sizes = sorted({max(1, round(base_size * factor / 20) * 20) for factor in
                        (1.0, 0.85, 0.7, 0.55, 0.4, 0.25)}, reverse=True)
        sizes = [min(base_size, item) for item in sizes]
        if base_size not in sizes:
            sizes.insert(0, base_size)
        sizes = list(dict.fromkeys(sizes))
    chosen = None
    for candidate in sizes:
        face = load_font(
            font_family,
            font_file,
            font_index,
            candidate,
            weight=weight,
            italic=italic,
            root=root,
        )
        lines, widths, line_height_px = _layout(
            text,
            face.font,
            size_px=candidate,
            box_px=box_px,
            line_height=line_height,
            spacing_em=letter_spacing,
            align=align,
            valign=valign,
            wrap=wrap,
        )
        total_height = line_height_px * len(lines)
        overflow = (
            any(width_value > box_px[2] + 0.5 for width_value in widths)
            or total_height > box_px[3] + 0.5
        )
        chosen = (candidate, face, lines, widths, line_height_px, total_height, overflow)
        if fit != "shrink" or not overflow:
            break
    assert chosen is not None
    candidate, face, lines, widths, line_height_px, total_height, overflow = chosen
    if align == "center":
        lefts = [box_px[0] + (box_px[2] - width_value) / 2 for width_value in widths]
    elif align == "right":
        lefts = [box_px[0] + box_px[2] - width_value for width_value in widths]
    else:
        lefts = [box_px[0] for _ in widths]
    if valign == "middle":
        top = box_px[1] + (box_px[3] - total_height) / 2
    elif valign == "bottom":
        top = box_px[1] + box_px[3] - total_height
    else:
        top = box_px[1]
    if not lines or not any(lines):
        bounds = (box_px[0], top, box_px[0], top)
    else:
        left = min(lefts)
        right = max(left_value + width_value for left_value, width_value in zip(lefts, widths, strict=False))
        bounds = (left, top, right, top + total_height)
    return TextMetrics(
        text=text,
        lines=tuple(lines),
        line_widths=tuple(float(item) for item in widths),
        font_size_px=float(candidate),
        line_height_px=float(line_height_px),
        box=tuple(float(item) for item in box_px),
        bounds=tuple(float(item) for item in bounds),
        overflow=overflow,
        fallback_font=face.fallback,
        font_source=face.path or font_family,
    )


def _alpha_composite_pil(canvas: Image.Image, block: Image.Image, x: int, y: int) -> None:
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    overlay.paste(block, (int(x), int(y)))
    composited = Image.alpha_composite(canvas, overlay)
    canvas.paste(composited)


def _draw_text_block(
    canvas: Image.Image,
    lines: list[str],
    font,
    *,
    x: float,
    y: float,
    line_height_px: float,
    spacing_px: float,
    fill: tuple[int, int, int, int],
    outline_px: int = 0,
    outline_color: tuple[int, int, int, int] = (0, 0, 0, 255),
    shadow_px: float = 0.0,
    shadow_color: tuple[int, int, int, int] = (0, 0, 0, 0),
    underline: bool = False,
    strikeout: bool = False,
) -> None:
    widths = [_line_width(font, line, spacing_px) for line in lines]
    block_w = int(math.ceil(max(widths) if widths else 0))
    block_h = max(1, int(math.ceil(line_height_px * len(lines))))
    pad = int(max(2, outline_px + abs(shadow_px)))
    block = Image.new("RGBA", (block_w + pad * 2 + 2, block_h + pad * 2 + 2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(block)

    def draw_line(text: str, line_x: float, line_top: float, color, stroke_width: int, stroke_fill):
        if spacing_px == 0:
            bbox = font.getbbox(text) if text else (0, 0, 0, 0)
            draw.text(
                (line_x - bbox[0], line_top - bbox[1]),
                text,
                font=font,
                fill=color,
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
            return
        cursor = line_x
        for char in text:
            bbox = font.getbbox(char) if char else (0, 1, 0, 0)
            draw.text(
                (cursor - bbox[0], line_top - bbox[1]),
                char,
                font=font,
                fill=color,
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
            cursor += font.getlength(char) + spacing_px

    for index, line in enumerate(lines):
        top = pad + index * line_height_px
        if shadow_px > 0 and shadow_color[3] > 0:
            draw_line(line, pad + shadow_px, top + shadow_px, shadow_color, outline_px, shadow_color)
    for index, line in enumerate(lines):
        top = pad + index * line_height_px
        draw_line(line, pad, top, fill, outline_px, outline_color)
        if underline or strikeout:
            line_width = widths[index]
            if underline:
                uy = min(
                    top + line_height_px * 0.92,
                    top + (font.getbbox("Ag")[3] if line else 0) + 2,
                )
                draw.line(
                    (pad, uy, pad + line_width, uy),
                    fill=fill,
                    width=max(1, max(1, outline_px // 2)),
                )
            if strikeout:
                sy = top + line_height_px * 0.55
                draw.line((pad, sy, pad + line_width, sy), fill=fill, width=max(1, max(1, outline_px // 2)))
    _alpha_composite_pil(canvas, block, int(round(x - pad)), int(round(y - pad)))


def render_text_content(
    layer: TextLayer,
    *,
    width: int,
    height: int,
    root: Path | str,
    frame: float,
    fps,
    seed: int,
    props: dict,
) -> np.ndarray:
    text = render_template(layer.text, props)
    metrics = measure_text(
        text,
        width=width,
        height=height,
        box=layer.box,
        font_family=layer.font_family,
        font_file=layer.font_file,
        font_index=layer.font_index,
        size=layer.size,
        weight=layer.weight,
        italic=layer.italic,
        line_height=layer.line_height,
        letter_spacing=layer.letter_spacing,
        wrap=layer.wrap,
        fit=layer.fit,
        align=layer.align,
        valign=layer.valign,
        root=root,
    )
    color = rgba(evaluate_color(layer.color, frame, fps, seed))
    outline = rgba(layer.outline_color)
    shadow = rgba(layer.shadow_color)
    unit = min(width, height)
    face = load_font(
        layer.font_family,
        layer.font_file,
        layer.font_index,
        max(1, int(round(metrics.font_size_px))),
        weight=layer.weight,
        italic=layer.italic,
        root=root,
    )
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    _draw_text_block(
        canvas,
        list(metrics.lines),
        face.font,
        x=metrics.bounds[0],
        y=metrics.bounds[1],
        line_height_px=metrics.line_height_px,
        spacing_px=layer.letter_spacing * metrics.font_size_px,
        fill=color,
        outline_px=max(0, round(layer.outline * unit)),
        outline_color=outline,
        shadow_px=layer.shadow * unit,
        shadow_color=shadow,
    )
    return np.asarray(canvas).copy()


def _caption_anchor(cue: SceneCaption, width: int, height: int) -> tuple[float, float]:
    unit = min(width, height)
    if cue.position is not None:
        return cue.position[0] * width, cue.position[1] * height
    horizontal = {1: 0, 2: 1, 3: 2, 4: 0, 5: 1, 6: 2, 7: 0, 8: 1, 9: 2}[(cue.alignment - 1) % 3 + 1]
    row = (cue.alignment - 1) // 3
    vertical = {0: 2, 1: 1, 2: 0}[row]
    margin = cue.margin * unit
    x = [margin, width / 2, width - margin][horizontal]
    y = [height - margin, height / 2, margin][vertical]
    return x, y


def render_captions_content(
    cues: tuple[SceneCaption, ...],
    *,
    width: int,
    height: int,
    root: Path | str,
    frame: float,
    fps,
    seed: int,
    opacity: float = 1.0,
) -> np.ndarray:
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    unit = min(width, height)
    for cue in cues:
        if not (cue.start_frame <= frame < cue.end_frame):
            continue
        text = cue.text
        # Captions use explicit positions rather than a normalized box.
        face_size = max(1, round(cue.size * unit))
        face = load_font(
            cue.font,
            cue.font_file,
            cue.font_index,
            face_size,
            weight=cue.weight,
            italic=cue.italic,
            root=root,
        )
        spacing_px = cue.spacing * face_size / 100.0 if cue.spacing else 0.0
        lines = text.split("\n")
        widths = [_line_width(face.font, line, spacing_px) for line in lines]
        line_height_px = face_size * 1.2
        block_w = max(widths) if widths else 0.0
        block_h = line_height_px * len(lines)
        anchor_x, anchor_y = _caption_anchor(cue, width, height)
        horizontal = {1: 0, 2: 1, 3: 2, 4: 0, 5: 1, 6: 2, 7: 0, 8: 1, 9: 2}[
            (cue.alignment - 1) % 3 + 1
        ]
        row = (cue.alignment - 1) // 3
        vertical = {0: 2, 1: 1, 2: 0}[row]
        left = [anchor_x, anchor_x - block_w / 2, anchor_x - block_w][horizontal]
        top = [anchor_y - block_h, anchor_y - block_h / 2, anchor_y][vertical]

        fade_alpha = 1.0
        elapsed_ms = (frame - cue.start_frame) * 1000.0 / float(fps)
        remaining_ms = (cue.end_frame - frame) * 1000.0 / float(fps)
        if cue.fade_ms[0] > 0:
            fade_alpha = min(fade_alpha, max(0.0, elapsed_ms / cue.fade_ms[0]))
        if cue.fade_ms[1] > 0:
            fade_alpha = min(fade_alpha, max(0.0, remaining_ms / cue.fade_ms[1]))
        color = rgba(evaluate_color(cue.color, frame, fps, seed))
        outline_color = rgba(cue.outline_color)
        shadow_color = rgba(cue.shadow_color)
        outline_px = max(0, round(cue.outline * unit))
        shadow_px = cue.shadow * unit

        block_lines = list(lines)
        text_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        if cue.box:
            bg = ImageDraw.Draw(text_layer)
            pad = outline_px + 4
            bg.rectangle(
                (left - pad, top - pad, left + block_w + pad, top + block_h + pad),
                fill=(0, 0, 0, 160),
            )
        _draw_text_block(
            text_layer,
            block_lines,
            face.font,
            x=left,
            y=top,
            line_height_px=line_height_px,
            spacing_px=spacing_px,
            fill=color,
            outline_px=outline_px,
            outline_color=outline_color,
            shadow_px=shadow_px,
            shadow_color=shadow_color,
            underline=cue.underline,
            strikeout=cue.strikeout,
        )
        if cue.scale_x != 100 or cue.scale_y != 100:
            sx, sy = cue.scale_x / 100.0, cue.scale_y / 100.0
            resized = text_layer.resize(
                (max(1, round(width * sx)), max(1, round(height * sy))),
                Image.Resampling.BILINEAR,
            )
            # Keep the anchor fixed when scaling.
            offset_x = int(round(anchor_x * (1 - sx)))
            offset_y = int(round(anchor_y * (1 - sy)))
            text_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            text_layer.paste(resized, (offset_x, offset_y))
        if cue.angle:
            text_layer = text_layer.rotate(
                -cue.angle, resample=Image.Resampling.BICUBIC, center=(anchor_x, anchor_y)
            )
        if fade_alpha * opacity < 1:
            array = np.asarray(text_layer).astype(np.float32)
            array[:, :, 3] *= fade_alpha * opacity
            text_layer = Image.fromarray(np.uint8(np.clip(array + 0.5, 0, 255)), "RGBA")
        canvas = Image.alpha_composite(canvas, text_layer)
    return np.asarray(canvas).copy()


# ---------------------------------------------------------------------------
# Paths, SVG and shapes


@dataclass(frozen=True)
class Subpath:
    points: tuple[tuple[float, float], ...]
    closed: bool = False


_PATH_TOKEN = re.compile(
    r"[MmZzLlHhVvCcSsQqTtAa]|[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?"
)
_PARAM_COUNTS = {
    "M": 2,
    "m": 2,
    "L": 2,
    "l": 2,
    "H": 1,
    "h": 1,
    "V": 1,
    "v": 1,
    "C": 6,
    "c": 6,
    "S": 4,
    "s": 4,
    "Q": 4,
    "q": 4,
    "T": 2,
    "t": 2,
    "A": 7,
    "a": 7,
    "Z": 0,
    "z": 0,
}


def _arc_points(
    start: tuple[float, float],
    rx: float,
    ry: float,
    rotation: float,
    large: bool,
    sweep: bool,
    end: tuple[float, float],
    segments: int = 32,
) -> list[tuple[float, float]]:
    x1, y1 = start
    x2, y2 = end
    if rx == 0 or ry == 0:
        return [end]
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(rotation)
    cos_phi, sin_phi = math.cos(phi), math.sin(phi)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p = cos_phi * dx + sin_phi * dy
    y1p = -sin_phi * dx + cos_phi * dy
    lambda_value = (x1p**2) / (rx**2) + (y1p**2) / (ry**2)
    if lambda_value > 1:
        factor = math.sqrt(lambda_value)
        rx *= factor
        ry *= factor
    numerator = max(0.0, rx**2 * ry**2 - rx**2 * y1p**2 - ry**2 * x1p**2)
    denominator = rx**2 * y1p**2 + ry**2 * x1p**2
    sign = -1 if large == sweep else 1
    coefficient = sign * math.sqrt(numerator / denominator) if denominator else 0.0
    cxp = coefficient * rx * y1p / ry
    cyp = coefficient * -ry * x1p / rx
    cx = cos_phi * cxp - sin_phi * cyp + (x1 + x2) / 2
    cy = sin_phi * cxp + cos_phi * cyp + (y1 + y2) / 2

    def angle(ux, uy, vx, vy):
        dot = ux * vx + uy * vy
        mag = math.hypot(ux, uy) * math.hypot(vx, vy)
        value = math.acos(max(-1.0, min(1.0, dot / mag))) if mag else 0.0
        if ux * vy - uy * vx < 0:
            value = -value
        return value

    theta_start = angle(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    delta = angle(
        (x1p - cxp) / rx,
        (y1p - cyp) / ry,
        (-x1p - cxp) / rx,
        (-y1p - cyp) / ry,
    )
    if not sweep and delta > 0:
        delta -= 2 * math.pi
    elif sweep and delta < 0:
        delta += 2 * math.pi
    count = max(8, int(abs(delta) / (math.pi / 16)) + 1)
    points = []
    for index in range(1, count + 1):
        theta = theta_start + delta * index / count
        px = cos_phi * rx * math.cos(theta) - sin_phi * ry * math.sin(theta) + cx
        py = sin_phi * rx * math.cos(theta) + cos_phi * ry * math.sin(theta) + cy
        points.append((px, py))
    return points


def parse_path(d: str) -> tuple[Subpath, ...]:
    """Parse the SVG path command set into flattened polylines."""
    tokens = _PATH_TOKEN.findall(d)
    if "".join(tokens).replace(" ", "") != re.sub(r"[\s,]+", "", d):
        raise ValueError("Unsupported characters in SVG path data")
    subpaths: list[Subpath] = []
    points: list[tuple[float, float]] = []
    current = (0.0, 0.0)
    start = (0.0, 0.0)
    previous_command: str | None = None
    previous_control: tuple[float, float] | None = None
    index = 0
    command: str | None = None
    while index < len(tokens):
        token = tokens[index]
        if token.isalpha():
            command = token
            index += 1
            if command in "Zz":
                if points:
                    subpaths.append(Subpath(points=tuple(points), closed=True))
                    points = []
                current = start
                previous_command = command
                previous_control = None
                command = None
                continue
        elif command is None:
            raise ValueError("Invalid SVG path data: missing command")
        if command is None:
            continue
        count = _PARAM_COUNTS[command]
        if index + count > len(tokens):
            raise ValueError(f"Invalid SVG path data: insufficient values for {command}")
        values = [float(value) for value in tokens[index : index + count]]
        index += count
        relative = command.islower()
        upper = command.upper()
        ox, oy = current if relative else (0.0, 0.0)
        if upper == "M":
            if points:
                subpaths.append(Subpath(points=tuple(points), closed=False))
            current = (values[0] + ox, values[1] + oy)
            start = current
            points = [current]
            previous_command = "M"
            previous_control = None
            command = "l" if relative else "L"
            continue
        if upper == "L":
            current = (values[0] + ox, values[1] + oy)
            points.append(current)
            previous_control = None
        elif upper == "H":
            current = (values[0] + ox, current[1])
            points.append(current)
            previous_control = None
        elif upper == "V":
            current = (current[0], values[0] + oy)
            points.append(current)
            previous_control = None
        elif upper == "C":
            c1 = (values[0] + ox, values[1] + oy)
            c2 = (values[2] + ox, values[3] + oy)
            end = (values[4] + ox, values[5] + oy)
            for step in range(1, 25):
                t = step / 24
                mt = 1 - t
                px = (
                    mt**3 * current[0]
                    + 3 * mt**2 * t * c1[0]
                    + 3 * mt * t**2 * c2[0]
                    + t**3 * end[0]
                )
                py = (
                    mt**3 * current[1]
                    + 3 * mt**2 * t * c1[1]
                    + 3 * mt * t**2 * c2[1]
                    + t**3 * end[1]
                )
                points.append((px, py))
            current = end
            previous_control = c2
        elif upper == "S":
            if previous_command in ("C", "S") and previous_control is not None:
                c1 = (2 * current[0] - previous_control[0], 2 * current[1] - previous_control[1])
            else:
                c1 = current
            c2 = (values[0] + ox, values[1] + oy)
            end = (values[2] + ox, values[3] + oy)
            for step in range(1, 25):
                t = step / 24
                mt = 1 - t
                points.append(
                    (
                        mt**3 * current[0] + 3 * mt**2 * t * c1[0] + 3 * mt * t**2 * c2[0] + t**3 * end[0],
                        mt**3 * current[1] + 3 * mt**2 * t * c1[1] + 3 * mt * t**2 * c2[1] + t**3 * end[1],
                    )
                )
            current = end
            previous_control = c2
        elif upper == "Q":
            control = (values[0] + ox, values[1] + oy)
            end = (values[2] + ox, values[3] + oy)
            for step in range(1, 25):
                t = step / 24
                mt = 1 - t
                points.append(
                    (
                        mt**2 * current[0] + 2 * mt * t * control[0] + t**2 * end[0],
                        mt**2 * current[1] + 2 * mt * t * control[1] + t**2 * end[1],
                    )
                )
            current = end
            previous_control = control
        elif upper == "T":
            if previous_command in ("Q", "T") and previous_control is not None:
                control = (2 * current[0] - previous_control[0], 2 * current[1] - previous_control[1])
            else:
                control = current
            end = (values[0] + ox, values[1] + oy)
            for step in range(1, 25):
                t = step / 24
                mt = 1 - t
                points.append(
                    (
                        mt**2 * current[0] + 2 * mt * t * control[0] + t**2 * end[0],
                        mt**2 * current[1] + 2 * mt * t * control[1] + t**2 * end[1],
                    )
                )
            current = end
            previous_control = control
        elif upper == "A":
            end = (values[5] + ox, values[6] + oy)
            points.extend(
                _arc_points(
                    current,
                    values[0],
                    values[1],
                    values[2],
                    bool(values[3]),
                    bool(values[4]),
                    end,
                )
            )
            current = end
            previous_control = None
        previous_command = command if not relative else command.upper()
        if not relative and previous_command in ("M",):
            previous_command = "M"
        previous_command = upper
        if count == 0:
            command = None
    if points:
        subpaths.append(Subpath(points=tuple(points), closed=False))
    return tuple(subpaths)


def _subpath_segments(subpath: Subpath) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    points = list(subpath.points)
    if subpath.closed and len(points) > 1 and points[0] != points[-1]:
        points.append(points[0])
    return list(zip(points, points[1:], strict=False))


def path_length(d_or_subpaths: str | tuple[Subpath, ...]) -> float:
    subpaths = parse_path(d_or_subpaths) if isinstance(d_or_subpaths, str) else d_or_subpaths
    total = 0.0
    for subpath in subpaths:
        for (ax, ay), (bx, by) in _subpath_segments(subpath):
            total += math.hypot(bx - ax, by - ay)
    return total


def trim_subpaths(
    subpaths: tuple[Subpath, ...], start: float, end: float
) -> tuple[Subpath, ...]:
    start = max(0.0, min(1.0, start))
    end = max(0.0, min(1.0, end))
    if start <= 0 and end >= 1:
        return subpaths
    if end <= start:
        return ()
    total = path_length(subpaths)
    if total <= 0:
        return ()
    low, high = start * total, end * total
    result: list[Subpath] = []
    walked = 0.0
    for subpath in subpaths:
        segments = _subpath_segments(subpath)
        local_points: list[tuple[float, float]] = []
        for (ax, ay), (bx, by) in segments:
            length = math.hypot(bx - ax, by - ay)
            segment_start, segment_end = walked, walked + length
            walked = segment_end
            if length == 0 or segment_end < low or segment_start > high:
                continue
            ratio_start = max(0.0, (low - segment_start) / length)
            ratio_end = min(1.0, (high - segment_start) / length)
            p0 = (ax + (bx - ax) * ratio_start, ay + (by - ay) * ratio_start)
            p1 = (ax + (bx - ax) * ratio_end, ay + (by - ay) * ratio_end)
            if not local_points:
                local_points.append(p0)
            local_points.append(p1)
        if len(local_points) > 1:
            result.append(Subpath(points=tuple(local_points), closed=False))
    return tuple(result)


def _map_points(
    subpaths: tuple[Subpath, ...],
    view_box: tuple[float, float, float, float],
    box_px: tuple[float, float, float, float],
    preserve_aspect: bool = True,
) -> tuple[Subpath, ...]:
    vx, vy, vw, vh = view_box
    bx, by, bw, bh = box_px
    sx, sy = bw / vw, bh / vh
    if preserve_aspect:
        scale = min(sx, sy)
        sx = sy = scale
        offset_x = bx + (bw - vw * sx) / 2
        offset_y = by + (bh - vh * sy) / 2
    else:
        offset_x = bx - vx * sx
        offset_y = by - vy * sy
    mapped = []
    for subpath in subpaths:
        points = tuple(
            (offset_x + (x - vx) * sx, offset_y + (y - vy) * sy)
            for x, y in subpath.points
        )
        mapped.append(Subpath(points=points, closed=subpath.closed))
    return tuple(mapped)


def _solid_paint(
    paint: PaintValue | None,
    frame: float,
    fps,
    seed: int,
) -> tuple[np.ndarray, Gradient | None]:
    if paint is None:
        return np.zeros((0, 4), dtype=np.uint8), None
    resolved = evaluate_paint(paint, frame, fps, seed)
    if isinstance(resolved, Gradient):
        return np.zeros((0, 4), dtype=np.uint8), resolved
    return _rgba_array(resolved), None


def _gradient_rgba(
    gradient: Gradient,
    width: int,
    height: int,
    box_px: tuple[float, float, float, float] | None = None,
) -> np.ndarray:
    bx, by, bw, bh = box_px or (0.0, 0.0, float(width), float(height))
    xs = (np.arange(width, dtype=np.float32) + 0.5 - (bx + bw / 2)) / max(1.0, bw)
    ys = (np.arange(height, dtype=np.float32) + 0.5 - (by + bh / 2)) / max(1.0, bh)
    grid_x, grid_y = np.meshgrid(xs, ys)
    if gradient.kind == "linear":
        radians = math.radians(gradient.angle)
        dx, dy = math.cos(radians), math.sin(radians)
        extent = abs(dx) + abs(dy)
        t = 0.5 + (grid_x * dx + grid_y * dy) / max(1e-6, extent)
    else:
        cx = gradient.center[0] * width
        cy = gradient.center[1] * height
        radius = max(1e-6, gradient.radius * min(width, height))
        t = np.sqrt(
            ((np.arange(width, dtype=np.float32)[None, :] + 0.5 - cx) / radius) ** 2
            + ((np.arange(height, dtype=np.float32)[:, None] + 0.5 - cy) / radius) ** 2
        )
    t = np.clip(t, 0.0, 1.0)
    stops = [
        (stop.offset, np.asarray(rgba(stop.color), dtype=np.float32))
        for stop in gradient.stops
    ]
    result = np.zeros((height, width, 4), dtype=np.float32)
    result[:] = stops[0][1]
    for (offset_a, color_a), (offset_b, color_b) in zip(stops, stops[1:], strict=False):
        if offset_b <= offset_a:
            continue
        mask = (t >= offset_a) & (t <= offset_b)
        local = np.clip((t - offset_a) / (offset_b - offset_a), 0.0, 1.0)
        local = local[:, :, None]
        blended = color_a * (1 - local) + color_b * local
        result = np.where(mask[:, :, None], blended, result)
    result = np.where((t >= stops[-1][0])[:, :, None], stops[-1][1], result)
    return np.uint8(np.clip(result + 0.5, 0, 255))


def _apply_mask_rgba(array: np.ndarray, mask_image: Image.Image) -> np.ndarray:
    mask = np.asarray(mask_image, dtype=np.float32) / 255.0
    result = array.astype(np.float32)
    result[:, :, 3] *= mask
    return np.uint8(np.clip(result + 0.5, 0, 255))


def _rasterize_subpaths(
    subpaths: tuple[Subpath, ...],
    *,
    width: int,
    height: int,
    ss: int,
    fill: np.ndarray | Gradient | None,
    stroke: np.ndarray | None,
    stroke_width_px: float,
    linecap: str = "round",
    linejoin: str = "round",
    fill_allowed: bool = True,
) -> np.ndarray:
    high_w, high_h = width * ss, height * ss
    if not subpaths:
        return np.zeros((height, width, 4), dtype=np.uint8)
    result = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))
    if fill_allowed and fill is not None:
        mask_image = Image.new("L", (high_w, high_h), 0)
        mask_draw = ImageDraw.Draw(mask_image)
        for subpath in subpaths:
            if len(subpath.points) >= 3:
                mask_draw.polygon(
                    [(x * ss, y * ss) for x, y in subpath.points], fill=255
                )
        if isinstance(fill, Gradient):
            gradient = _gradient_rgba(fill, high_w, high_h)
            fill_layer = Image.fromarray(_apply_mask_rgba(gradient, mask_image), "RGBA")
        else:
            color = tuple(int(value) for value in fill)
            layer = Image.new("RGBA", (high_w, high_h), color)
            fill_layer = Image.fromarray(
                _apply_mask_rgba(np.asarray(layer), mask_image), "RGBA"
            )
        result = Image.alpha_composite(result, fill_layer)
    if stroke is not None and stroke_width_px > 0:
        alpha = int(stroke[3])
        if alpha > 0:
            stroke_image = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(stroke_image)
            color = (int(stroke[0]), int(stroke[1]), int(stroke[2]), 255)
            line_width = max(1, round(stroke_width_px * ss))
            for subpath in subpaths:
                points = [(x * ss, y * ss) for x, y in subpath.points]
                if subpath.closed and points:
                    points = [*points, points[0]]
                if len(points) >= 2:
                    draw.line(
                        points,
                        fill=color,
                        width=line_width,
                        joint="curve" if linejoin == "round" else None,
                    )
                    if linecap == "round":
                        radius = line_width / 2
                        for px, py in (points[0], points[-1]):
                            draw.ellipse(
                                (px - radius, py - radius, px + radius, py + radius),
                                fill=color,
                            )
            array = np.asarray(stroke_image).astype(np.float32)
            array[:, :, 3] *= alpha / 255.0
            result = Image.alpha_composite(
                result, Image.fromarray(np.uint8(np.clip(array + 0.5, 0, 255)), "RGBA")
            )
    if ss != 1:
        result = result.resize((width, height), Image.Resampling.LANCZOS)
    return np.asarray(result).copy()


def _shape_box(layer_box: Box, width: int, height: int) -> tuple[float, float, float, float]:
    return (
        layer_box.x * width,
        layer_box.y * height,
        layer_box.width * width,
        layer_box.height * height,
    )


def render_rect_content(
    layer,
    *,
    width: int,
    height: int,
    frame: float,
    fps,
    seed: int,
) -> np.ndarray:
    ss = _ss(width, height)
    high_w, high_h = width * ss, height * ss
    bx, by, bw, bh = _shape_box(layer.box, width, height)
    x0, y0, x1, y1 = bx * ss, by * ss, (bx + bw) * ss, (by + bh) * ss
    mask_image = Image.new("L", (high_w, high_h), 0)
    draw = ImageDraw.Draw(mask_image)
    radius = min(
        round(layer.radius * min(width, height) * ss),
        max(0, int(round((x1 - x0) / 2))),
        max(0, int(round((y1 - y0) / 2))),
    )
    if radius > 0:
        draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=255)
    else:
        draw.rectangle((x0, y0, x1, y1), fill=255)
    array = np.zeros((high_h, high_w, 4), dtype=np.uint8)
    if layer.fill is not None:
        solid, gradient = _solid_paint(layer.fill, frame, fps, seed)
        if gradient is not None:
            gradient_array = _gradient_rgba(gradient, high_w, high_h, (x0, y0, x1 - x0, y1 - y0))
            array = _apply_mask_rgba(gradient_array, mask_image)
        else:
            solid_image = Image.new("RGBA", (high_w, high_h), tuple(int(v) for v in solid))
            array = _apply_mask_rgba(np.asarray(solid_image), mask_image)
    image = Image.fromarray(array, "RGBA")
    if layer.stroke is not None and layer.stroke_width > 0:
        stroke_color = tuple(int(v) for v in _rgba_array(evaluate_color(layer.stroke, frame, fps, seed)))
        stroke_width = max(1, round(layer.stroke_width * min(width, height) * ss))
        overlay = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        if radius > 0:
            overlay_draw.rounded_rectangle(
                (x0, y0, x1, y1),
                radius=radius,
                outline=stroke_color,
                width=stroke_width,
            )
        else:
            overlay_draw.rectangle((x0, y0, x1, y1), outline=stroke_color, width=stroke_width)
        image = Image.alpha_composite(image, overlay)
    if ss != 1:
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    return np.asarray(image).copy()


def render_ellipse_content(
    layer,
    *,
    width: int,
    height: int,
    frame: float,
    fps,
    seed: int,
) -> np.ndarray:
    ss = _ss(width, height)
    high_w, high_h = width * ss, height * ss
    bx, by, bw, bh = _shape_box(layer.box, width, height)
    bbox = (bx * ss, by * ss, (bx + bw) * ss, (by + bh) * ss)
    mask_image = Image.new("L", (high_w, high_h), 0)
    ImageDraw.Draw(mask_image).ellipse(bbox, fill=255)
    array = np.zeros((high_h, high_w, 4), dtype=np.uint8)
    if layer.fill is not None:
        solid, gradient = _solid_paint(layer.fill, frame, fps, seed)
        if gradient is not None:
            gradient_array = _gradient_rgba(gradient, high_w, high_h, (bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1]))
            array = _apply_mask_rgba(gradient_array, mask_image)
        else:
            solid_image = Image.new("RGBA", (high_w, high_h), tuple(int(v) for v in solid))
            array = _apply_mask_rgba(np.asarray(solid_image), mask_image)
    image = Image.fromarray(array, "RGBA")
    if layer.stroke is not None and layer.stroke_width > 0:
        stroke_color = tuple(int(v) for v in _rgba_array(evaluate_color(layer.stroke, frame, fps, seed)))
        stroke_width = max(1, round(layer.stroke_width * min(width, height) * ss))
        overlay = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))
        ImageDraw.Draw(overlay).ellipse(bbox, outline=stroke_color, width=stroke_width)
        image = Image.alpha_composite(image, overlay)
    if ss != 1:
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    return np.asarray(image).copy()


def render_path_content(
    layer: PathLayer,
    *,
    width: int,
    height: int,
    frame: float,
    fps,
    seed: int,
) -> np.ndarray:
    subpaths = parse_path(layer.d)
    subpaths = _map_points(
        subpaths,
        layer.view_box,
        _shape_box(layer.box, width, height),
        layer.preserve_aspect,
    )
    trim_start = evaluate_number(layer.trim_start, frame, fps, seed)
    trim_end = evaluate_number(layer.trim_end, frame, fps, seed)
    trimmed = trim_subpaths(subpaths, trim_start, trim_end)
    fill = None
    if layer.fill is not None and trim_start <= 0 and trim_end >= 1:
        solid, gradient = _solid_paint(layer.fill, frame, fps, seed)
        fill = gradient if gradient is not None else (solid if solid.size else None)
        if isinstance(fill, np.ndarray) and fill.size == 0:
            fill = None
    stroke = None
    if layer.stroke is not None and layer.stroke_width > 0:
        stroke = _rgba_array(evaluate_color(layer.stroke, frame, fps, seed))
    ss = _ss(width, height)
    return _rasterize_subpaths(
        trimmed,
        width=width,
        height=height,
        ss=ss,
        fill=fill,
        stroke=stroke,
        stroke_width_px=layer.stroke_width * min(width, height),
        linecap=layer.linecap,
        linejoin=layer.linejoin,
        fill_allowed=trim_start <= 0 and trim_end >= 1,
    )


def _svg_numbers(text: str) -> list[float]:
    return [float(value) for value in _PATH_TOKEN.findall(text) if not value.isalpha()]


def _parse_transform(value: str) -> np.ndarray:
    matrix = np.eye(3, dtype=np.float64)
    for name, args_text in re.findall(r"([a-zA-Z]+)\s*\(([^)]*)\)", value):
        args = _svg_numbers(args_text)
        if name == "translate":
            tx = args[0]
            ty = args[1] if len(args) > 1 else 0.0
            step = np.array([[1, 0, tx], [0, 1, ty], [0, 0, 1]], dtype=np.float64)
        elif name == "scale":
            sx = args[0]
            sy = args[1] if len(args) > 1 else sx
            step = np.array([[sx, 0, 0], [0, sy, 0], [0, 0, 1]], dtype=np.float64)
        elif name == "rotate":
            angle = math.radians(args[0])
            cx = args[1] if len(args) > 2 else 0.0
            cy = args[2] if len(args) > 2 else 0.0
            cos_a, sin_a = math.cos(angle), math.sin(angle)
            rotation = np.array(
                [[cos_a, -sin_a, 0], [sin_a, cos_a, 0], [0, 0, 1]], dtype=np.float64
            )
            to = np.array([[1, 0, cx], [0, 1, cy], [0, 0, 1]], dtype=np.float64)
            back = np.array([[1, 0, -cx], [0, 1, -cy], [0, 0, 1]], dtype=np.float64)
            step = to @ rotation @ back
        elif name == "matrix" and len(args) == 6:
            a, b, c, d, e, f = args
            step = np.array([[a, c, e], [b, d, f], [0, 0, 1]], dtype=np.float64)
        else:
            raise ValueError(f"Unsupported SVG transform: {name}")
        matrix = matrix @ step
    return matrix


def _apply_matrix(subpaths: tuple[Subpath, ...], matrix: np.ndarray) -> tuple[Subpath, ...]:
    result = []
    for subpath in subpaths:
        points = []
        for x, y in subpath.points:
            vector = matrix @ np.array([x, y, 1.0])
            points.append((float(vector[0]), float(vector[1])))
        result.append(Subpath(points=tuple(points), closed=subpath.closed))
    return tuple(result)


def _rounded_rect_subpath(x: float, y: float, w: float, h: float, rx: float, ry: float) -> Subpath:
    rx = min(max(rx, 0.0), w / 2)
    ry = min(max(ry, 0.0), h / 2)
    if rx == 0 and ry == 0:
        return Subpath(points=((x, y), (x + w, y), (x + w, y + h), (x, y + h)), closed=True)
    points: list[tuple[float, float]] = []

    def corner(cx, cy, start_angle, end_angle):
        for step in range(9):
            angle = start_angle + (end_angle - start_angle) * step / 8
            points.append((cx + rx * math.cos(angle), cy + ry * math.sin(angle)))

    corner(x + rx, y + ry, math.pi, 1.5 * math.pi)
    corner(x + w - rx, y + ry, 1.5 * math.pi, 2 * math.pi)
    corner(x + w - rx, y + h - ry, 0.0, 0.5 * math.pi)
    corner(x + rx, y + h - ry, 0.5 * math.pi, math.pi)
    return Subpath(points=tuple(points), closed=True)


def _svg_color(value: str | None, opacity: float = 1.0) -> tuples_rgba | None:
    if value is None:
        return None
    value = value.strip()
    if value in ("none", "transparent"):
        return None
    channels = rgba(value)
    alpha = int(round(channels[3] * max(0.0, min(1.0, opacity))))
    return (channels[0], channels[1], channels[2], alpha)


tuples_rgba = tuple[int, int, int, int]


def _parse_style(value: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if not value:
        return result
    for item in value.split(";"):
        if ":" in item:
            key, raw = item.split(":", 1)
            result[key.strip()] = raw.strip()
    return result


def _parse_svg_element(element, inherited: dict[str, str], matrix: np.ndarray, opacity: float):
    """Yield `(subpaths, fill, stroke, stroke_width, opacity, matrix_relative)` records."""
    local_tag = element.tag.split("}")[-1]
    attrs = {key.split("}")[-1]: value for key, value in element.attrib.items()}
    for name in attrs:
        if name.lower().startswith("on") or name.lower().endswith("href"):
            raise ValueError(f"Unsupported SVG attribute: {name}")
    if attrs.get("style"):
        merged = {**attrs, **_parse_style(attrs["style"])}
        attrs = merged
    style = dict(inherited)
    for key in (
        "fill",
        "stroke",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "opacity",
        "fill-opacity",
        "stroke-opacity",
    ):
        if key in attrs:
            style[key] = attrs[key]
    local_matrix = matrix
    if "transform" in attrs:
        local_matrix = matrix @ _parse_transform(attrs["transform"])
    local_opacity = opacity * float(style.get("opacity", 1.0))

    def appended(subpaths: tuple[Subpath, ...]):
        fill = _svg_color(
            style.get("fill", "#000000"),
            float(style.get("fill-opacity", 1.0)),
        )
        stroke_value = style.get("stroke", "none")
        stroke = _svg_color(stroke_value, float(style.get("stroke-opacity", 1.0))) if stroke_value else None
        stroke_width = float(style.get("stroke-width", 1.0))
        return subpaths, fill, stroke, stroke_width, local_matrix

    if local_tag in ("svg", "g"):
        children = list(element)
        return ("group", local_opacity, children, style, local_matrix)
    if local_tag == "path":
        return appended(parse_path(attrs.get("d", ""))) + (local_opacity,)
    if local_tag == "rect":
        x = float(attrs.get("x", 0.0))
        y = float(attrs.get("y", 0.0))
        w = float(attrs.get("width", 0.0))
        h = float(attrs.get("height", 0.0))
        if w <= 0 or h <= 0:
            return appended(()) + (local_opacity,)
        rx = float(attrs.get("rx", attrs.get("ry", 0.0)))
        ry = float(attrs.get("ry", attrs.get("rx", 0.0)))
        return appended((_rounded_rect_subpath(x, y, w, h, rx, ry),)) + (local_opacity,)
    if local_tag in ("circle", "ellipse"):
        cx = float(attrs.get("cx", 0.0))
        cy = float(attrs.get("cy", 0.0))
        if local_tag == "circle":
            rx = ry = float(attrs.get("r", 0.0))
        else:
            rx = float(attrs.get("rx", 0.0))
            ry = float(attrs.get("ry", 0.0))
        if rx <= 0 or ry <= 0:
            return appended(()) + (local_opacity,)
        points = tuple(
            (cx + rx * math.cos(2 * math.pi * step / 64), cy + ry * math.sin(2 * math.pi * step / 64))
            for step in range(64)
        )
        return appended((Subpath(points=points, closed=True),)) + (local_opacity,)
    if local_tag == "line":
        points = (
            (float(attrs.get("x1", 0.0)), float(attrs.get("y1", 0.0))),
            (float(attrs.get("x2", 0.0)), float(attrs.get("y2", 0.0))),
        )
        style = {**style, "fill": "none"}
        return appended((Subpath(points=points, closed=False),)) + (local_opacity,)
    if local_tag in ("polyline", "polygon"):
        numbers = _svg_numbers(attrs.get("points", ""))
        if len(numbers) % 2:
            raise ValueError("SVG polyline points require x,y pairs")
        points = tuple((numbers[i], numbers[i + 1]) for i in range(0, len(numbers), 2))
        if local_tag == "polygon":
            style = {**style, "fill": style.get("fill", "#000000")}
        else:
            style = {**style, "fill": "none"}
        return appended((Subpath(points=points, closed=local_tag == "polygon"),)) + (local_opacity,)
    raise ValueError(f"Unsupported SVG element: {local_tag}")


def _render_svg(
    markup: str,
    box: Box,
    width: int,
    height: int,
) -> np.ndarray:
    from xml.etree import ElementTree as ET

    try:
        root = ET.fromstring(markup)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid SVG markup: {exc}") from exc
    local_name = root.tag.split("}")[-1]
    if local_name != "svg":
        raise ValueError("SVG markup must have an svg root element")
    attrs = {key.split("}")[-1]: value for key, value in root.attrib.items()}
    view_box_raw = attrs.get("viewBox", attrs.get("viewbox"))
    if view_box_raw:
        view = _svg_numbers(view_box_raw)
        if len(view) != 4 or view[2] <= 0 or view[3] <= 0:
            raise ValueError("SVG viewBox requires four positive values")
        view_box = (view[0], view[1], view[2], view[3])
    else:
        view_w = _svg_numbers(attrs.get("width", "100"))[0]
        view_h = _svg_numbers(attrs.get("height", "100"))[0]
        view_box = (0.0, 0.0, view_w, view_h)
    box_px = _shape_box(box, width, height)
    vx, vy, vw, vh = view_box
    bx, by, bw, bh = box_px
    sx, sy = bw / vw, bh / vh
    scale = min(sx, sy)
    sx = sy = scale
    offset_x = bx + (bw - vw * sx) / 2
    offset_y = by + (bh - vh * sy) / 2
    base_matrix = np.array(
        [
            [sx, 0, offset_x - vx * sx],
            [0, sy, offset_y - vy * sy],
            [0, 0, 1],
        ],
        dtype=np.float64,
    )
    ss = _ss(width, height)
    high_w, high_h = width * ss, height * ss
    result = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))

    def visit(node, style_inherited: dict[str, str], matrix: np.ndarray, opacity: float):
        nonlocal result
        parsed = _parse_svg_element(node, style_inherited, matrix, opacity)
        if parsed[0] == "group":
            _, group_opacity, children, style, group_matrix = parsed
            style = {key: value for key, value in style.items() if key != "opacity"}
            group = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))
            previous = result
            result = group
            for child in children:
                visit(child, style, group_matrix, opacity)
            rendered = result
            result = previous
            if group_opacity < 1:
                array = np.asarray(rendered).astype(np.float32)
                array[:, :, 3] *= group_opacity
                rendered = Image.fromarray(np.uint8(np.clip(array + 0.5, 0, 255)), "RGBA")
            result = Image.alpha_composite(result, rendered)
            return
        subpaths, fill_rgba, stroke_rgba, stroke_width, local_matrix, _ = parsed
        # Apply SVG user -> pixel matrix in high resolution coordinates.
        high_matrix = np.array(
            [
                [base_matrix[0, 0] * ss, 0, base_matrix[0, 2] * ss],
                [0, base_matrix[1, 1] * ss, base_matrix[1, 2] * ss],
                [0, 0, 1],
            ],
            dtype=np.float64,
        ) @ local_matrix
        mapped = _apply_matrix(subpaths, high_matrix)
        fill = None if fill_rgba is None else np.asarray(fill_rgba, dtype=np.uint8)
        stroke = None if stroke_rgba is None else np.asarray(stroke_rgba, dtype=np.uint8)
        stroke_px = stroke_width * scale * ss
        layer = _rasterize_subpaths(
            mapped,
            width=high_w,
            height=high_h,
            ss=1,
            fill=fill,
            stroke=stroke,
            stroke_width_px=stroke_px,
            linecap="round",
            linejoin="round",
        )
        layer_image = Image.fromarray(layer, "RGBA")
        if opacity < 1:
            array = np.asarray(layer_image).astype(np.float32)
            array[:, :, 3] *= opacity
            layer_image = Image.fromarray(np.uint8(np.clip(array + 0.5, 0, 255)), "RGBA")
        result = Image.alpha_composite(result, layer_image)

    root_attrs = {key.split("}")[-1]: value for key, value in root.attrib.items()}
    if any(name.lower().startswith("on") or name.lower().endswith("href") for name in root_attrs):
        raise ValueError("Unsupported SVG attribute on root element")
    inherited = {}
    if root_attrs.get("style"):
        inherited.update(_parse_style(root_attrs["style"]))
        inherited.pop("opacity", None)
    for key in (
        "fill",
        "stroke",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "fill-opacity",
        "stroke-opacity",
    ):
        if key in root_attrs:
            inherited[key] = root_attrs[key]
    root_opacity = float(
        _parse_style(root_attrs.get("style")).get("opacity", root_attrs.get("opacity", 1.0))
    )
    root_matrix = _parse_transform(root_attrs["transform"]) if "transform" in root_attrs else np.eye(3)
    group = Image.new("RGBA", (high_w, high_h), (0, 0, 0, 0))
    previous = result
    result = group
    for child in list(root):
        visit(child, inherited, root_matrix, 1.0)
    rendered = result
    result = previous
    if root_opacity < 1:
        array = np.asarray(rendered).astype(np.float32)
        array[:, :, 3] *= root_opacity
        rendered = Image.fromarray(np.uint8(np.clip(array + 0.5, 0, 255)), "RGBA")
    result = Image.alpha_composite(result, rendered)
    # root opacity already applied above; visit receives opacity=1.0
    if ss != 1:
        result = result.resize((width, height), Image.Resampling.LANCZOS)
    return np.asarray(result).copy()


def render_svg_content(
    layer: SvgLayer, *, width: int, height: int
) -> np.ndarray:
    return _render_svg(layer.markup, layer.box, width, height)


# ---------------------------------------------------------------------------
# Images, cards, waveform, spectrum, charts


def _fit_rect(
    source_width: int,
    source_height: int,
    box_px: tuple[float, float, float, float],
    fit: str,
) -> tuple[int, int, int, int]:
    bx, by, bw, bh = box_px
    if fit == "stretch":
        return int(round(bx)), int(round(by)), max(1, round(bw)), max(1, round(bh))
    scale = min(bw / source_width, bh / source_height)
    if fit == "cover":
        scale = max(bw / source_width, bh / source_height)
    width = max(1, round(source_width * scale))
    height = max(1, round(source_height * scale))
    x = int(round(bx + (bw - width) / 2))
    y = int(round(by + (bh - height) / 2))
    return x, y, width, height


def _place_image(
    canvas: np.ndarray,
    image: np.ndarray,
    *,
    width: int,
    height: int,
    box: Box,
    fit: str,
    interpolation: str = "bilinear",
) -> np.ndarray:
    box_px = _shape_box(box, width, height)
    source = Image.fromarray(image, "RGBA")
    target_w, target_h = source.size
    if fit == "cover":
        scale = max(box_px[2] / target_w, box_px[3] / target_h)
    elif fit == "contain":
        scale = min(box_px[2] / target_w, box_px[3] / target_h)
    else:
        scale = None
    if scale is None:
        resized = source.resize((max(1, round(box_px[2])), max(1, round(box_px[3]))), _resample(interpolation))
    else:
        resized = source.resize(
            (max(1, round(target_w * scale)), max(1, round(target_h * scale))),
            _resample(interpolation),
        )
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    x = int(round(box_px[0] + (box_px[2] - resized.width) / 2))
    y = int(round(box_px[1] + (box_px[3] - resized.height) / 2))
    if fit == "cover":
        # Crop the scaled image to the box.
        crop_left = max(0, (box_px[0] - x))
        crop_top = max(0, (box_px[1] - y))
        crop_right = min(resized.width, box_px[0] + box_px[2] - x)
        crop_bottom = min(resized.height, box_px[1] + box_px[3] - y)
        if crop_right > crop_left and crop_bottom > crop_top:
            resized = resized.crop((int(crop_left), int(crop_top), int(crop_right), int(crop_bottom)))
            x = int(round(box_px[0]))
            y = int(round(box_px[1]))
        else:
            resized = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    _alpha_composite_pil(layer, resized, x, y)
    return np.asarray(layer).copy()


def _resample(interpolation: str) -> Image.Resampling:
    if interpolation == "nearest":
        return Image.Resampling.NEAREST
    if interpolation == "lanczos":
        return Image.Resampling.LANCZOS
    return Image.Resampling.BILINEAR


def render_image_content(
    layer,
    asset: SceneAsset,
    *,
    width: int,
    height: int,
    root: Path | str,
    cache: MediaCache,
    frame: float,
    fps,
    props: dict,
) -> np.ndarray:
    path = cache.resolve(asset)
    if layer.kind == "image":
        image = cache.image(path)
    else:
        frames, durations = cache.animated(path)
        elapsed_ms = (frame / float(fps)) * layer.playback_rate * 1000.0
        total = sum(durations)
        if layer.loop and total > 0:
            elapsed_ms = elapsed_ms % total
        index = len(frames) - 1
        running = 0.0
        for i, duration in enumerate(durations):
            running += duration
            if elapsed_ms < running:
                index = i
                break
        image = frames[index]
    return _place_image(
        np.zeros((height, width, 4), dtype=np.uint8),
        image,
        width=width,
        height=height,
        box=layer.box,
        fit=layer.fit,
        interpolation=getattr(layer, "interpolation", "bilinear"),
    )


def _frame_seconds(frame: float, fps: Fraction) -> Fraction:
    value = Fraction(frame) if isinstance(frame, int) else Fraction(frame).limit_denominator(1_000_000)
    return value / fps


def render_video_content(
    layer,
    asset: SceneAsset,
    *,
    width: int,
    height: int,
    root: Path | str,
    cache: MediaCache,
    frame: float,
    fps,
    props: dict,
) -> np.ndarray:
    path = cache.resolve(asset)
    source_seconds = layer.source_start + _frame_seconds(frame, fps)
    if layer.loop:
        duration = cache.video_duration(path)
        if duration > 0:
            source_seconds = source_seconds % Fraction(str(duration))
    image = cache.video_frame(path, source_seconds, layer.sampling)
    if image.shape[2] == 3:
        image = np.dstack([image, np.full(image.shape[:2], 255, dtype=np.uint8)])
    return _place_image(
        np.zeros((height, width, 4), dtype=np.uint8),
        np.ascontiguousarray(image),
        width=width,
        height=height,
        box=layer.box,
        fit=layer.fit,
        interpolation="bilinear",
    )


def render_chart_content(
    layer: ChartLayer,
    *,
    width: int,
    height: int,
    root: Path | str,
    frame: float,
    fps,
    seed: int,
    props: dict,
) -> np.ndarray:
    points = list(layer.data)
    if layer.data_from_prop is not None:
        raw = props.get(layer.data_from_prop)
        if not isinstance(raw, list):
            raise ValueError(
                f"Chart prop {layer.data_from_prop} must be an array of objects"
            )
        points = []
        for item in raw:
            if not isinstance(item, dict) or "value" not in item:
                raise ValueError("Chart prop entries require label and value")
            try:
                value = float(item["value"])
                if not math.isfinite(value):
                    raise ValueError("Chart values must be finite")
            except (TypeError, ValueError) as exc:
                raise ValueError("Chart values must be finite numbers") from exc
            points.append(
                ChartPoint(
                    label=str(item.get("label", "")),
                    value=value,
                    color=item.get("color"),
                )
            )
    if not points:
        raise ValueError("Chart has no data points")
    progress = max(0.0, min(1.0, evaluate_number(layer.progress, frame, fps, seed)))
    box_px = _shape_box(layer.box, width, height)
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    background = rgba(layer.background)
    if background[3]:
        draw.rounded_rectangle(
            (
                box_px[0],
                box_px[1],
                box_px[0] + box_px[2],
                box_px[1] + box_px[3],
            ),
            radius=round(0.02 * min(width, height)),
            fill=background,
        )
    unit = min(width, height)
    padding = layer.padding * min(box_px[2], box_px[3])
    plot = (
        box_px[0] + padding,
        box_px[1] + padding,
        box_px[0] + box_px[2] - padding,
        box_px[1] + box_px[3] - padding,
    )
    title_size = max(1, round(layer.font_size * unit))
    face = load_font(layer.font_family, layer.font_file, 0, title_size, root=root)
    text_color = rgba(layer.text_color)
    label_face = load_font(
        layer.font_family,
        layer.font_file,
        0,
        max(1, round(title_size * 0.62)),
        root=root,
    )
    if layer.title:
        draw.text(
            (plot[0], box_px[1] + padding * 0.25),
            layer.title,
            font=face.font,
            fill=text_color,
        )
        plot = (plot[0], plot[1] + title_size * 1.2, plot[2], plot[3])
    if plot[2] - plot[0] <= 1 or plot[3] - plot[1] <= 1:
        return np.asarray(canvas).copy()
    colors = [rgba(color) for color in layer.colors]
    if layer.chart in ("bar", "area", "line"):
        values = [point.value for point in points]
        low = min([0.0, *values])
        high = max([0.0, *values])
        if layer.max_value is not None:
            high = max(high, layer.max_value)
        if high == low:
            high = low + 1.0
        span = high - low

        def y_of(value: float) -> float:
            return plot[3] - (value - low) / span * (plot[3] - plot[1])

        baseline = y_of(0.0)
        if layer.grid:
            for step in range(5):
                y = plot[1] + (plot[3] - plot[1]) * step / 4
                draw.line((plot[0], y, plot[2], y), fill=(255, 255, 255, 32), width=1)
        if layer.axis:
            draw.line((plot[0], baseline, plot[2], baseline), fill=text_color, width=1)
            draw.line((plot[0], plot[1], plot[0], plot[3]), fill=text_color, width=1)
        count = len(points)
        slot = (plot[2] - plot[0]) / count
        if layer.chart == "bar":
            bar_width = slot * 0.68
            for index, point in enumerate(points):
                color = rgba(point.color) if point.color else colors[index % len(colors)]
                center = plot[0] + slot * (index + 0.5)
                top = y_of(point.value * progress)
                draw.rectangle(
                    (
                        center - bar_width / 2,
                        min(top, baseline),
                        center + bar_width / 2,
                        max(top, baseline),
                    ),
                    fill=color,
                )
                label_width = label_face.font.getlength(point.label)
                draw.text(
                    (center - label_width / 2, plot[3] + title_size * 0.25),
                    point.label,
                    font=label_face.font,
                    fill=text_color,
                )
                if layer.show_values:
                    value_text = f"{point.value * progress:g}"
                    draw.text(
                        (center - label_face.font.getlength(value_text) / 2, top - title_size * 0.8),
                        value_text,
                        font=label_face.font,
                        fill=text_color,
                    )
        else:
            coordinates = [
                (
                    plot[0] + slot * (index + 0.5),
                    y_of(point.value * progress),
                )
                for index, point in enumerate(points)
            ]
            if layer.chart == "area" and len(coordinates) >= 2:
                polygon = [
                    (coordinates[0][0], baseline),
                    *coordinates,
                    (coordinates[-1][0], baseline),
                ]
                draw.polygon(polygon, fill=(colors[0][0], colors[0][1], colors[0][2], min(255, colors[0][3] // 2)))
            if len(coordinates) >= 2:
                color = colors[0]
                draw.line(coordinates, fill=color, width=max(2, round(unit * 0.004)), joint="curve")
            else:
                color = colors[0]
            for (x, y), point in zip(coordinates, points, strict=True):
                point_color = rgba(point.color) if point.color else color
                radius = max(2, round(unit * 0.008))
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=point_color)
                label_width = label_face.font.getlength(point.label)
                draw.text(
                    (x - label_width / 2, plot[3] + title_size * 0.25),
                    point.label,
                    font=label_face.font,
                    fill=text_color,
                )
    else:
        positive = [max(0.0, point.value) for point in points]
        total = sum(positive)
        if total <= 0:
            return np.asarray(canvas).copy()
        cx = (plot[0] + plot[2]) / 2
        cy = (plot[1] + plot[3]) / 2
        radius = min(plot[2] - plot[0], plot[3] - plot[1]) / 2
        bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
        cursor = -90.0
        for index, value in enumerate(positive):
            fraction = value / total
            sweep = fraction * 360.0 * progress
            if sweep > 0:
                color = rgba(points[index].color) if points[index].color else colors[index % len(colors)]
                draw.pieslice(
                    bbox,
                    start=cursor,
                    end=cursor + sweep,
                    fill=color,
                )
            cursor += fraction * 360.0
        legend_x = plot[0]
        legend_y = plot[3] - title_size * 0.9 * len(points)
        for index, point in enumerate(points):
            color = rgba(point.color) if point.color else colors[index % len(colors)]
            y = legend_y + index * title_size * 0.9
            draw.rectangle((legend_x, y, legend_x + title_size * 0.6, y + title_size * 0.6), fill=color)
            draw.text(
                (legend_x + title_size * 0.8, y - title_size * 0.1),
                f"{point.label}  {point.value:g}",
                font=label_face.font,
                fill=text_color,
            )
    return np.asarray(canvas).copy()


def render_waveform_content(
    layer: WaveformLayer,
    *,
    width: int,
    height: int,
    root: Path | str,
    cache: MediaCache,
    frame: float,
    fps,
    seed: int,
    assets: dict[str, SceneAsset],
) -> np.ndarray:
    asset = assets[layer.asset]
    path = cache.resolve(asset)
    if layer.mode == "full":
        values = cache.waveform_window(path, 0.0, 0.0, layer.bars, mode="full")
    else:
        center = frame / float(fps)
        start = max(0.0, center - layer.window_seconds / 2)
        values = cache.waveform_window(path, start, layer.window_seconds, layer.bars, mode="window")
    color = rgba(evaluate_color(layer.color, frame, fps, seed))
    box_px = _shape_box(layer.box, width, height)
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    background = rgba(layer.background)
    if background[3]:
        draw.rectangle((box_px[0], box_px[1], box_px[0] + box_px[2], box_px[1] + box_px[3]), fill=background)
    slot = box_px[2] / layer.bars
    center_y = box_px[1] + box_px[3] / 2
    max_height = box_px[3] * 0.9
    for index, value in enumerate(values):
        x = box_px[0] + slot * (index + 0.5)
        half = max(1.0, float(value) * max_height / 2)
        if half < 0.5:
            continue
        draw.rectangle(
            (x - slot * 0.32, center_y - half, x + slot * 0.32, center_y + half),
            fill=color,
        )
    return np.asarray(canvas).copy()


def render_spectrum_content(
    layer: SpectrumLayer,
    *,
    width: int,
    height: int,
    root: Path | str,
    cache: MediaCache,
    frame: float,
    fps,
    seed: int,
    assets: dict[str, SceneAsset],
) -> np.ndarray:
    asset = assets[layer.asset]
    path = cache.resolve(asset)
    center = frame / float(fps)
    start = max(0.0, center - layer.window_seconds / 2)
    values = cache.spectrum_window(
        path,
        start,
        layer.window_seconds,
        layer.bands,
        scale=layer.scale,
        min_db=layer.min_db,
    )
    color = rgba(evaluate_color(layer.color, frame, fps, seed))
    box_px = _shape_box(layer.box, width, height)
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    background = rgba(layer.background)
    if background[3]:
        draw.rectangle((box_px[0], box_px[1], box_px[0] + box_px[2], box_px[1] + box_px[3]), fill=background)
    slot = box_px[2] / layer.bands
    for index, value in enumerate(values):
        bar_height = max(0.0, float(value)) * box_px[3]
        x0 = box_px[0] + slot * index
        x1 = box_px[0] + slot * (index + 0.84)
        top = box_px[1] + box_px[3] - bar_height
        if bar_height >= 1:
            draw.rectangle((x0, top, x1, box_px[1] + box_px[3]), fill=color)
    return np.asarray(canvas).copy()


def render_solid_content(
    layer,
    *,
    width: int,
    height: int,
    frame: float,
    fps,
    seed: int,
) -> np.ndarray:
    color = rgba(evaluate_color(layer.color, frame, fps, seed))
    array = np.empty((height, width, 4), dtype=np.uint8)
    array[:] = color
    return array


def render_particles_content(
    states: tuple[tuple[float, float], ...],
    *,
    width: int,
    height: int,
    radius: float,
    colors: tuple[tuple[int, int, int, int], ...],
) -> np.ndarray:
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    unit = min(width, height)
    for index, (x, y) in enumerate(states):
        color = colors[index % len(colors)]
        px = x * width
        py = y * height
        px_radius = max(1.0, radius * unit)
        draw.ellipse(
            (px - px_radius, py - px_radius, px + px_radius, py + px_radius),
            fill=color,
        )
    return np.asarray(canvas).copy()


# ---------------------------------------------------------------------------
# RGBA compositing and transitions


def _mask_array(mask: Mask, width: int, height: int) -> np.ndarray:
    matte = np.zeros((height, width), np.float32)
    x = round(mask.x * width)
    y = round(mask.y * height)
    half_w = max(0, round(width * mask.width / 2))
    half_h = max(0, round(height * mask.height / 2))
    if mask.shape == "ellipse":
        cv2.ellipse(matte, (x, y), (half_w, half_h), 0, 0, 360, 1, -1)
    else:
        cv2.rectangle(matte, (x - half_w, y - half_h), (x + half_w, y + half_h), 1, -1)
    if mask.feather:
        matte = cv2.GaussianBlur(
            matte, (0, 0), max(0.1, mask.feather * min(width, height) / 4)
        )
    if mask.invert:
        matte = 1 - matte
    if mask.action == "clip":
        return matte
    raise ValueError(f"Scene masks support clip only, got {mask.action}")


def composite_rgba(
    base: np.ndarray,
    content: np.ndarray,
    picture: Picture,
    *,
    exclude_mask: bool = False,
) -> np.ndarray:
    """Composite one RGBA layer over an RGBA canvas with Picture transforms."""
    height, width = base.shape[:2]
    if content.shape[:2] != (height, width):
        raise ValueError("Scene layer content must match the canvas resolution")
    if picture.opacity <= 0:
        return base
    rgb = content[:, :, :3].astype(np.float32)
    alpha = content[:, :, 3].astype(np.float32) / 255.0
    if picture.mask is not None and not exclude_mask:
        alpha = alpha * _mask_array(picture.mask, width, height)
    alpha *= float(picture.opacity)
    sw, sh = width, height
    matrix = cv2.getRotationMatrix2D((0, 0), picture.rotation, picture.scale)
    matrix[:, :2] *= [1.0, 1.0]
    matrix[:, 2] = [width * picture.x, height * picture.y] - matrix[:, :2] @ [sw / 2, sh / 2]
    identity = np.allclose(matrix, np.array([[1, 0, 0], [0, 1, 0]], dtype=np.float64))
    if not identity:
        premult = rgb * alpha[:, :, None]
        alpha = cv2.warpAffine(alpha, matrix, (width, height))
        premult = cv2.warpAffine(premult, matrix, (width, height))
        rgb = premult / np.maximum(alpha[:, :, None], 1e-6)
    rgb = np.clip(rgb, 0.0, 255.0)
    base_rgb = base[:, :, :3].astype(np.float32)
    base_alpha = base[:, :, 3].astype(np.float32) / 255.0
    blend = picture.blend
    if blend == "multiply":
        effective = base_rgb * rgb / 255.0
    elif blend == "screen":
        effective = 255.0 - (255.0 - base_rgb) * (255.0 - rgb) / 255.0
    elif blend == "add":
        effective = np.minimum(255.0, base_rgb + rgb)
    elif blend == "normal":
        effective = rgb
    else:
        raise ValueError(f"Unsupported blend mode: {blend}")
    out_alpha = alpha + base_alpha * (1.0 - alpha)
    premult_out = effective * alpha[:, :, None] + base_rgb * (
        base_alpha * (1.0 - alpha)
    )[:, :, None]
    out_rgb = np.where(
        out_alpha[:, :, None] > 1e-6,
        premult_out / np.maximum(out_alpha[:, :, None], 1e-6),
        0.0,
    )
    result = np.empty_like(base)
    result[:, :, :3] = np.uint8(np.clip(out_rgb + 0.5, 0, 255))
    result[:, :, 3] = np.uint8(np.clip(out_alpha * 255.0 + 0.5, 0, 255))
    return result


def crossfade_rgba(a: np.ndarray, b: np.ndarray, mask, opacity: float = 1.0) -> np.ndarray:
    """Blend two RGBA canvases; mask is a scalar or (h, w) array in [0, 1]."""
    a_f = a.astype(np.float32)
    b_f = b.astype(np.float32)
    a_alpha = a_f[:, :, 3] / 255.0
    b_alpha = b_f[:, :, 3] / 255.0
    if np.ndim(mask) == 0:
        weight = np.full(a.shape[:2], float(mask), dtype=np.float32)
    else:
        weight = np.asarray(mask, dtype=np.float32)
    out_alpha = a_alpha * (1 - weight) + b_alpha * weight
    premult = (
        a_f[:, :, :3] * (a_alpha * (1 - weight))[:, :, None]
        + b_f[:, :, :3] * (b_alpha * weight)[:, :, None]
    ) * opacity
    out_alpha = out_alpha * opacity
    out_rgb = np.where(
        out_alpha[:, :, None] > 1e-6,
        premult / np.maximum(out_alpha[:, :, None], 1e-6),
        0.0,
    )
    result = np.empty(a.shape, dtype=np.uint8)
    result[:, :, :3] = np.uint8(np.clip(out_rgb + 0.5, 0, 255))
    result[:, :, 3] = np.uint8(np.clip(out_alpha * 255.0 + 0.5, 0, 255))
    return result


def _shift_image(image: np.ndarray, dx: int, dy: int) -> np.ndarray:
    height, width = image.shape[:2]
    result = np.zeros_like(image)
    if abs(dx) >= width or abs(dy) >= height:
        return result
    src_x0, src_x1 = max(0, -dx), min(width, width - dx)
    src_y0, src_y1 = max(0, -dy), min(height, height - dy)
    dst_x0, dst_x1 = max(0, dx), min(width, width + dx)
    dst_y0, dst_y1 = max(0, dy), min(height, height + dy)
    if src_x1 > src_x0 and src_y1 > src_y0:
        result[dst_y0:dst_y1, dst_x0:dst_x1] = image[src_y0:src_y1, src_x0:src_x1]
    return result


def transition_rgba(
    outgoing: np.ndarray,
    incoming: np.ndarray,
    transition,
    progress: float,
) -> np.ndarray:
    """Blend two RGBA frames with a scene transition presentation."""
    height, width = outgoing.shape[:2]
    t = max(0.0, min(1.0, progress))
    kind = transition.kind
    if kind == "dissolve":
        return crossfade_rgba(outgoing, incoming, t)
    if kind == "dip":
        color = rgba(transition.color)
        color_frame = np.empty((height, width, 4), dtype=np.uint8)
        color_frame[:] = color
        if t <= 0.5:
            return crossfade_rgba(outgoing, color_frame, t * 2)
        return crossfade_rgba(color_frame, incoming, (t - 0.5) * 2)
    if kind == "luma":
        luminance = cv2.cvtColor(incoming[:, :, :3], cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
        mask = np.clip((luminance + 1.2 * t - 1.0) * 5.0, 0.0, 1.0)
        return crossfade_rgba(outgoing, incoming, mask)
    if kind == "wipe":
        xs = np.linspace(0.0, 1.0, width, dtype=np.float32)
        ys = np.linspace(0.0, 1.0, height, dtype=np.float32)
        grid_x, grid_y = np.meshgrid(xs, ys)
        direction = transition.direction
        if direction == "left":
            mask = (grid_x <= t).astype(np.float32)
        elif direction == "right":
            mask = (grid_x >= 1.0 - t).astype(np.float32)
        elif direction == "up":
            mask = (grid_y <= t).astype(np.float32)
        else:
            mask = (grid_y >= 1.0 - t).astype(np.float32)
        return crossfade_rgba(outgoing, incoming, mask)
    if kind in ("slide", "push"):
        direction = transition.direction
        horizontal = direction in ("left", "right")
        extent = width if horizontal else height
        offset = int(round(extent * t))
        if direction == "left":
            incoming_dx, incoming_dy = -(extent - offset), 0
            outgoing_dx, outgoing_dy = (offset if kind == "push" else 0), 0
        elif direction == "right":
            incoming_dx, incoming_dy = extent - offset, 0
            outgoing_dx, outgoing_dy = (-offset if kind == "push" else 0), 0
        elif direction == "up":
            incoming_dx, incoming_dy = 0, -(extent - offset)
            outgoing_dx, outgoing_dy = 0, (offset if kind == "push" else 0)
        else:
            incoming_dx, incoming_dy = 0, extent - offset
            outgoing_dx, outgoing_dy = 0, (-offset if kind == "push" else 0)
        shifted = _shift_image(incoming, incoming_dx, incoming_dy)
        if kind == "push":
            outgoing = _shift_image(outgoing, outgoing_dx, outgoing_dy)
        return composite_rgba(outgoing, shifted, Picture(opacity=1.0))
    raise ValueError(f"Unsupported scene transition: {kind}")
