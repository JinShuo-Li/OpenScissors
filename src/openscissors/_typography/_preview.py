"""Multi-aspect typography preview rendering and overflow checks."""

from __future__ import annotations

import hashlib
import io
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFont

from ..colors import rgba
from ..effects import Card, CardText
from ..layers import rasterize as rasterize_card
from ..model import Asset, Project
from ..moments import (
    atomic_write_bytes,
)
from ._actions import _alignment_name, _cue_for_object
from ._fonts import choose_font_for_text
from ._models import ENGINE, TitleStyle
from ._objects import _resolve_targets, _typography_state
from ._svg import rasterize_svg

DEFAULT_ASPECTS = (
    ("16:9", 1920, 1080),
    ("9:16", 1080, 1920),
    ("1:1", 1080, 1080),
)


def _normalize_aspects(aspects) -> list[tuple[str, int, int]]:
    if aspects is None:
        return [tuple(item) for item in DEFAULT_ASPECTS]
    result = []
    for item in aspects:
        if isinstance(item, dict):
            name = str(item.get("name", ""))
            width = item.get("width")
            height = item.get("height")
        elif isinstance(item, (list, tuple)) and len(item) == 3:
            name, width, height = item
        else:
            raise ValueError("Aspects are (name, width, height) tuples or objects")
        if not name or not isinstance(width, int) or isinstance(width, bool) or width < 1:
            raise ValueError("Aspect requires a name and positive integer dimensions")
        if not isinstance(height, int) or isinstance(height, bool) or height < 1:
            raise ValueError("Aspect requires a name and positive integer dimensions")
        result.append((str(name), int(width), int(height)))
    if not result:
        raise ValueError("At least one aspect is required")
    return result


def _composite_preview(rgba_array: np.ndarray, background: str) -> Image.Image:
    red, green, blue, alpha = rgba(background)
    rgb = np.array([red, green, blue], np.float32)
    alpha_float = rgba_array[:, :, 3].astype(np.float32) / 255.0
    out = rgba_array[:, :, :3].astype(np.float32) * alpha_float[:, :, None] + rgb * (
        1 - alpha_float[:, :, None]
    )
    return Image.fromarray(np.uint8(np.clip(out + 0.5, 0, 255)), "RGB")


def _measure_line_overflow(
    text: str,
    font: ImageFont.ImageFont,
    box_width: int,
    box_height: int,
    pixel_size: int,
    leading: float,
) -> bool:
    lines = text.split("\n") or [""]
    cursor = 0
    for line in lines:
        if line:
            bounds = font.getbbox(line)
            if bounds[2] - bounds[0] > box_width:
                return True
        cursor += round(pixel_size * leading)
    return cursor > box_height


def preview_typography(
    project: Project,
    root: Path | str,
    target: str | dict[str, Any],
    *,
    sequence: str = "main",
    aspects: Any = None,
    output_dir: Path | str,
    background: str = "#101820",
    overwrite: bool = False,
    style: TitleStyle | dict[str, Any] | None = None,
    text: str | None = None,
    scale: float = 1.0,
    fallback_fonts: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Render a card, caption or SVG artwork at multiple aspect ratios."""
    root_path = Path(root)
    seq = project.sequence(sequence)
    selector = {"id": target} if isinstance(target, str) else target
    objects = _resolve_targets(project, root_path, seq, selector, allow_multiple=False)
    obj = objects[0]
    aspect_rows = _normalize_aspects(aspects)
    output_dir = Path(output_dir)
    if output_dir.exists() and not output_dir.is_dir():
        raise NotADirectoryError(f"Preview output is not a directory: {output_dir}")
    if not isinstance(scale, (int, float)) or isinstance(scale, bool) or not (
        math.isfinite(scale) and 0 < scale <= 8
    ):
        raise ValueError("scale must be between 0 and 8")
    override_style = (
        None
        if style is None
        else (style if isinstance(style, TitleStyle) else TitleStyle.model_validate(style))
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(
        char if char.isalnum() or char in "._-" else "_" for char in obj["id"]
    )[:80]
    results = []
    warnings: list[str] = []
    if obj["kind"] in ("card", "caption"):
        if obj["kind"] == "card":
            lines = [dict(line) for line in obj["lines"]]
            effective_style = override_style
        else:
            cue = _cue_for_object(seq, obj)
            style_record = next(
                item for item in seq.styles if item.name == cue.style
            )
            lines = [
                {
                    "text": cue.text,
                    "font_file": style_record.font_file,
                    "size": style_record.size / max(1, min(seq.width, seq.height)),
                    "color": style_record.color,
                    "weight": "bold" if style_record.bold else "regular",
                    "align": _alignment_name(style_record.alignment),
                    "leading": 1.2,
                }
            ]
            effective_style = override_style
        if text is not None:
            if len(lines) != 1:
                raise ValueError("Text override requires a single-line title")
            lines[0]["text"] = text
        if effective_style is not None:
            for line in lines:
                chosen = choose_font_for_text(
                    root_path,
                    line["text"],
                    effective_style.font_file
                    if effective_style.font_file is not None
                    else line.get("font_file"),
                    font_index=0,
                    fallback_fonts=fallback_fonts,
                    materialize=True,
                )
                warnings.extend(chosen["warnings"])
                line.update(
                    {
                        "font_file": chosen["font_file"],
                        "size": effective_style.size,
                        "color": effective_style.color,
                        "weight": effective_style.weight,
                        "align": effective_style.align,
                        "leading": effective_style.leading,
                    }
                )
                line["_chosen"] = chosen
        else:
            for line in lines:
                chosen = choose_font_for_text(
                    root_path,
                    line["text"],
                    line.get("font_file"),
                    font_index=0,
                    fallback_fonts=fallback_fonts,
                    materialize=True,
                )
                warnings.extend(chosen["warnings"])
                line["font_file"] = chosen["font_file"]
                line["_chosen"] = chosen
        base_box = (0.08, 0.12, 0.84, 0.76) if obj["kind"] == "card" else (0.05, 0.6, 0.9, 0.3)
        if obj["kind"] == "card":
            asset = project.asset(obj["asset"])
            base_box = asset.card.box if asset.card is not None else base_box
            padding = asset.card.padding if asset.card is not None else 0.06
            card_fill = asset.card.fill if asset.card is not None else "#00000000"
            if asset.card is not None and asset.card.gradient is not None and asset.card.fill == "#000000CC":
                card_fill = "#00000000"
        else:
            padding = 0.0
            card_fill = "#00000000"
        for name, width, height in aspect_rows:
            out_w = max(1, round(width * scale))
            out_h = max(1, round(height * scale))
            card = Card(
                box=base_box,
                radius=0,
                fill=card_fill,
                padding=padding,
                lines=tuple(
                    CardText(
                        text=line["text"],
                        font_file=line.get("font_file"),
                        size=line["size"],
                        color=line["color"],
                        weight=line["weight"],
                        align=line["align"],
                        leading=line["leading"],
                    )
                    for line in lines
                ),
            )
            preview_asset = Asset(id="preview-card", kind="card", card=card)
            buffer = rasterize_card(preview_asset, out_w, out_h, root_path)
            image = _composite_preview(buffer, background)
            destination = output_dir / f"{safe_id}-{name.replace(':', 'x')}.png"
            if destination.exists() and not overwrite:
                raise FileExistsError(destination)
            png = io.BytesIO()
            image.save(png, format="PNG")
            atomic_write_bytes(destination, png.getvalue())
            overflow_lines = []
            side = min(out_w, out_h)
            panel_width = max(1, round(base_box[2] * out_w) - 2 * round(padding * side))
            panel_height = max(1, round(base_box[3] * out_h) - 2 * round(padding * side))
            for index, line in enumerate(lines):
                pixel_size = max(1, round(line["size"] * side * 2))
                path = line.get("font_file")
                try:
                    font = (
                        ImageFont.truetype(str(root_path / path), pixel_size)
                        if path
                        else ImageFont.truetype("DejaVuSans.ttf", pixel_size)
                    )
                except OSError:
                    font = ImageFont.load_default()
                if _measure_line_overflow(
                    line["text"],
                    font,
                    panel_width * 2,
                    panel_height * 2,
                    pixel_size,
                    line["leading"],
                ):
                    overflow_lines.append(index)
            coverage_rows = [
                {
                    "line": index,
                    "text": line["text"],
                    "font_file": line.get("font_file"),
                    "coverage": line["_chosen"]["coverage"],
                    "ok": line["_chosen"]["ok"],
                    "fallback_used": line["_chosen"]["fallback_used"],
                }
                for index, line in enumerate(lines)
            ]
            results.append(
                {
                    "aspect": name,
                    "width": out_w,
                    "height": out_h,
                    "output": str(destination),
                    "overflow": bool(overflow_lines),
                    "overflow_lines": overflow_lines,
                    "glyph_coverage": coverage_rows,
                    "sha256": hashlib.sha256(png.getvalue()).hexdigest(),
                    "cache": {
                        "kind": "card-raster",
                        "cache_hit": False,
                        "key": hashlib.sha256(
                            json.dumps(
                                {
                                    "target": obj["id"],
                                    "lines": [
                                        {key: value for key, value in line.items() if key != "_chosen"}
                                        for line in lines
                                    ],
                                    "width": out_w,
                                    "height": out_h,
                                },
                                sort_keys=True,
                            ).encode("utf8")
                        ).hexdigest(),
                    },
                }
            )
        return {
            "kind": "typography_preview",
            "revision": project.revision,
            "sequence": seq.id,
            "target": {
                "id": obj["id"],
                "label": obj["label"],
                "kind": obj["kind"],
                "clip": obj.get("clip"),
                "asset": obj.get("asset"),
            },
            "output_dir": str(output_dir),
            "aspects": results,
            "warnings": warnings,
            "hints": [
                {
                    "action": "restyle" if obj["kind"] == "card" else "replace_text",
                    "target": obj["id"],
                    "optional": True,
                }
            ],
            "provenance": {"renderer": "pillow-card", "rasterizer": "builtin"},
        }

    if obj["kind"] == "art":
        entry = _typography_state(root_path).get("assets", {}).get(obj["asset"], {})
        master = entry.get("master") if isinstance(entry, dict) else None
        if not master or not master.get("path"):
            raise ValueError(
                f"Art target {obj['id']} has no preserved SVG master; replace it with "
                "replace_art before previewing"
            )
        master_path = root_path / master["path"]
        if not master_path.is_file():
            raise FileNotFoundError(f"SVG master not found: {master['path']}")
        markup = master_path.read_text(encoding="utf8")
        for name, width, height in aspect_rows:
            out_w = max(1, round(width * scale))
            out_h = max(1, round(height * scale))
            raster = rasterize_svg(root_path, markup, out_w, out_h)
            rgba_array = np.asarray(Image.open(raster["cache_file"]).convert("RGBA"))
            image = _composite_preview(rgba_array, background)
            destination = output_dir / f"{safe_id}-{name.replace(':', 'x')}.png"
            if destination.exists() and not overwrite:
                raise FileExistsError(destination)
            png = io.BytesIO()
            image.save(png, format="PNG")
            atomic_write_bytes(destination, png.getvalue())
            results.append(
                {
                    "aspect": name,
                    "width": out_w,
                    "height": out_h,
                    "output": str(destination),
                    "overflow": False,
                    "overflow_lines": [],
                    "sha256": hashlib.sha256(png.getvalue()).hexdigest(),
                    "cache": {
                        "kind": "svg-raster",
                        "cache_hit": raster["cache_hit"],
                        "key": raster["cache_key"],
                    },
                    "requirements": raster["requirements"],
                }
            )
        return {
            "kind": "typography_preview",
            "revision": project.revision,
            "sequence": seq.id,
            "target": {
                "id": obj["id"],
                "label": obj["label"],
                "kind": obj["kind"],
                "clip": obj.get("clip"),
                "asset": obj.get("asset"),
                "master": master,
            },
            "output_dir": str(output_dir),
            "aspects": results,
            "warnings": [],
            "hints": [{"action": "replace_art", "target": obj["id"], "optional": True}],
            "provenance": {"renderer": "builtin-svg", "rasterizer": ENGINE},
        }
    raise ValueError(f"Unsupported preview target kind: {obj['kind']}")

