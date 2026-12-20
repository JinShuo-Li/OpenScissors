"""Replace typography while preserving SVG and font references.

Typography edits operate on ordinary project records (cards, caption cues,
styles and image assets) and keep vector masters and font files linked rather
than flattening them into picture.  SVG rasterization is content-addressed and
cached under ``.osc/editorial/raster`` with atomic writes.  Edits record owned
fields in ``.osc/editorial/typography.json`` so reapply preserves manual user
changes; saved title styles live in ``.osc/editorial/styles.json``.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import math
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any, Literal

import numpy as np
from fontTools.ttLib import TTFont, TTLibError
from PIL import Image, ImageFont
from pydantic import Field, JsonValue, model_validator

from .captions import Cue, Style
from .colors import Color, rgba
from .colors import normalize as normalize_color
from .edit import (
    Captions,
    Operation,
    Place,
    Register,
    Remove,
    Replace,
    UpdateAsset,
    Visual,
)
from .edit import apply as apply_edit
from .effects import Card, CardText
from .layers import rasterize as rasterize_card
from .model import Asset, Clip, MediaInfo, Project, Sequence
from .moments import (
    _cue_object,
    atomic_write_bytes,
    editorial_state_path,
    load_editorial_state,
    map_layer_box,
    normalize_region,
    parse_reset,
    reconcile_fields,
    region_overlap,
    save_editorial_state,
)
from .scene.raster import render_svg_content
from .scene.schema import Box, SvgLayer
from .store import ConflictError, Store
from .timing import FrameRange, Record

ENGINE = "builtin-svg/1"
FONT_SUFFIXES = {".ttf", ".otf", ".ttc", ".otc"}
SVG_SUPPORTED_TAGS = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon"}
SVG_METADATA_TAGS = {"title", "desc", "metadata"}
SVG_PAINT_ELEMENTS = {"linearGradient", "radialGradient", "pattern"}
SVG_EFFECT_ELEMENTS = {
    "filter",
    "mask",
    "clipPath",
    "marker",
    "symbol",
    "use",
    "image",
    "text",
    "tspan",
    "textPath",
    "style",
    "foreignObject",
    "script",
    "switch",
    "animate",
    "animateTransform",
    "animateMotion",
    "set",
}
OWNED_STYLE_FIELDS = (
    "font",
    "size",
    "color",
    "font_file",
    "font_index",
    "bold",
    "outline",
    "outline_color",
    "shadow",
    "shadow_color",
    "alignment",
)


class TitleStyle(Record):
    """A reusable, resolution-independent title style."""

    name: str = Field(default="Default", pattern="^[a-zA-Z0-9_-]+$")
    font: str = Field(default="DejaVu Sans", min_length=1, pattern=r"^[^,\r\n]+$")
    font_file: str | None = None
    font_index: int = Field(default=0, ge=0)
    size: float = Field(default=0.08, gt=0, le=1)
    color: Color = "#FFFFFF"
    weight: Literal["regular", "bold"] = "regular"
    align: Literal["left", "center", "right"] = "center"
    leading: float = Field(default=1.2, ge=0.5, le=3)
    outline: float = Field(default=0.0, ge=0, le=0.2)
    outline_color: Color = "#000000"
    shadow: float = Field(default=0.0, ge=0, le=0.2)
    shadow_color: Color = "#00000080"


class TypographyRequest(Record):
    action: Literal["restyle", "replace_text", "replace_art", "move"]
    sequence: str = "main"
    target: dict[str, JsonValue] = Field(default_factory=dict)
    style: TitleStyle | None = None
    style_ref: str | None = None
    text: str | None = None
    line: int | None = Field(default=None, ge=0)
    font_file: str | None = None
    font_index: int = Field(default=0, ge=0)
    svg: str | None = None
    svg_markup: str | None = None
    asset_id: str | None = None
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    scale: float = Field(default=1.0, gt=0, le=8)
    fallback_fonts: tuple[str, ...] = ()
    require_coverage: bool = False
    scope: Literal["clip", "asset"] = "clip"
    all: bool = False
    x: float | None = Field(default=None, ge=0, le=1)
    y: float | None = Field(default=None, ge=0, le=1)
    dx: float = 0.0
    dy: float = 0.0
    label: str = ""
    instance: str | None = None

    @model_validator(mode="after")
    def check_request(self):
        if self.action == "restyle" and (self.style is None) == (self.style_ref is None):
            raise ValueError("restyle requires exactly one of style or style_ref")
        if self.action == "replace_text" and self.text is None:
            raise ValueError("replace_text requires text")
        if self.action == "replace_art" and (self.svg is None) == (self.svg_markup is None):
            raise ValueError("replace_art requires exactly one of svg or svg_markup")
        if self.action == "move" and self.x is None and self.y is None and not (
            self.dx or self.dy
        ):
            raise ValueError("move requires x, y, dx or dy")
        return self


# ---------------------------------------------------------------------------
# Generic project-document paths used for durable ownership


def _resolve_list_index(items: list, selector: str) -> int | None:
    if isinstance(selector, str) and selector.startswith("@"):
        try:
            index = int(selector[1:])
        except ValueError:
            return None
        return index if 0 <= index < len(items) else None
    for index, item in enumerate(items):
        if isinstance(item, dict):
            identity = item.get("id")
            if identity is None:
                identity = item.get("name")
            if identity is not None and str(identity) == selector:
                return index
    if isinstance(selector, str) and selector.isdigit():
        index = int(selector)
        return index if 0 <= index < len(items) else None
    return None


def _tokens(path: str) -> list[str]:
    return [part for part in path.strip("/").split("/") if part]


def _doc_get(doc: dict, path: str) -> tuple[bool, Any]:
    tokens = _tokens(path)
    node: Any = doc
    pos = 0
    while pos < len(tokens):
        token = tokens[pos]
        if not isinstance(node, dict) or token not in node:
            return False, None
        node = node[token]
        pos += 1
        if isinstance(node, list):
            if pos >= len(tokens):
                return True, copy.deepcopy(node)
            selector = tokens[pos]
            pos += 1
            index = _resolve_list_index(node, selector)
            if index is None:
                return False, None
            node = node[index]
    return True, copy.deepcopy(node)


def _doc_set_node(node: Any, tokens: list[str], pos: int, value: Any, path: str) -> None:
    if pos >= len(tokens):
        raise ValueError(f"Cannot set {path}")
    token = tokens[pos]
    if not isinstance(node, dict):
        raise ValueError(f"Cannot set {path}: expected an object at {token}")
    if token not in node:
        raise ValueError(f"Cannot set {path}: missing field {token}")
    if pos == len(tokens) - 1:
        node[token] = copy.deepcopy(value)
        return
    child = node[token]
    if isinstance(child, list):
        selector = tokens[pos + 1]
        index = _resolve_list_index(child, selector)
        if index is None:
            if pos + 1 == len(tokens) - 1:
                if not isinstance(value, dict):
                    raise ValueError(f"Cannot create list item for {path}")
                child.append(copy.deepcopy(value))
                return
            raise ValueError(f"Cannot set {path}: missing list item {selector}")
        if pos + 1 == len(tokens) - 1:
            child[index] = copy.deepcopy(value)
            return
        _doc_set_node(child[index], tokens, pos + 2, value, path)
    elif isinstance(child, dict):
        _doc_set_node(child, tokens, pos + 1, value, path)
    else:
        raise ValueError(f"Cannot set {path}: {token} is not a container")


def _doc_set(doc: dict, path: str, value: Any) -> None:
    _doc_set_node(doc, _tokens(path), 0, value, path)


def _doc_delete(doc: dict, path: str) -> bool:
    tokens = _tokens(path)
    node: Any = doc
    pos = 0
    while pos < len(tokens):
        token = tokens[pos]
        if not isinstance(node, dict) or token not in node:
            return False
        child = node[token]
        if pos == len(tokens) - 1:
            del node[token]
            return True
        if isinstance(child, list):
            selector = tokens[pos + 1]
            index = _resolve_list_index(child, selector)
            if index is None:
                return False
            if pos + 1 == len(tokens) - 1:
                del child[index]
                return True
            node = child[index]
            pos += 2
        else:
            node = child
            pos += 1
    return False


def _expand_type_reset(reset: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    expanded: list[str] = []
    for pattern in parse_reset(reset):
        expanded.extend(
            [
                pattern,
                f"*/{pattern}",
                f"*/{pattern}/*",
                f"{pattern}/*",
            ]
        )
    return tuple(dict.fromkeys(expanded))


# ---------------------------------------------------------------------------
# SVG requirements, preprocessing, external rasterizer status and caching


def _local(tag: str) -> str:
    return tag.split("}")[-1]


def _attrs(element) -> dict[str, str]:
    return {key.split("}")[-1]: value for key, value in element.attrib.items()}


def _parse_style_declarations(text: str) -> dict[str, str]:
    result = {}
    for chunk in text.split(";"):
        if ":" in chunk:
            key, value = chunk.split(":", 1)
            result[key.strip().lower()] = value.strip()
    return result


def _format_style(declarations: dict[str, str]) -> str:
    return "; ".join(f"{key}: {value}" for key, value in declarations.items())


def _svg_syntax_check(markup: str) -> ET.Element:
    if not isinstance(markup, str) or not markup.strip():
        raise ValueError("SVG markup is empty")
    lowered = markup.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise ValueError("SVG markup must not include a document type or entities")
    try:
        root = ET.fromstring(markup)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid SVG markup: {exc}") from exc
    if _local(root.tag) != "svg":
        raise ValueError("SVG markup must have an svg root element")
    return root


def _first_stop_color(element) -> str | None:
    for child in element.iter():
        if _local(child.tag) == "stop":
            attrs = _attrs(child)
            style = _parse_style_declarations(attrs.get("style", ""))
            color = style.get("stop-color", attrs.get("stop-color"))
            if color:
                try:
                    rgba(color)
                except ValueError:
                    continue
                return color
    return None


def _preprocess_svg(markup: str) -> tuple[str, dict[str, Any]]:
    root = _svg_syntax_check(markup)
    gradients: dict[str, str] = {}
    gradient_ids: list[str] = []
    filter_ids: list[str] = []
    metadata: list[str] = []
    unsupported: Counter[str] = Counter()
    stripped_attributes: Counter[str] = Counter()
    gradient_fallbacks: list[dict[str, str]] = []
    defines = Counter()

    for element in root.iter():
        tag = _local(element.tag)
        attrs = _attrs(element)
        if tag in ("linearGradient", "radialGradient"):
            identity = attrs.get("id")
            if identity:
                gradient_ids.append(identity)
                color = _first_stop_color(element)
                if color:
                    gradients[identity] = color
        elif tag == "filter":
            if attrs.get("id"):
                filter_ids.append(attrs["id"])
        elif tag in ("clipPath", "mask", "pattern", "marker", "symbol"):
            if attrs.get("id"):
                defines[tag] += 1
        elif tag in SVG_METADATA_TAGS:
            metadata.append(tag)
        elif tag not in SVG_SUPPORTED_TAGS:
            unsupported[tag] += 1

    def resolve_paint(value: str, kind: str, element_id: str | None) -> str:
        text = value.strip()
        if text.startswith("url("):
            reference = text[4:].split(")", 1)[0].strip().strip("'\"")
            key = reference.lstrip("#")
            replacement = gradients.get(key) or ("#FFFFFF" if kind == "fill" else "none")
            gradient_fallbacks.append(
                {
                    "element": element_id or kind,
                    "attribute": kind,
                    "reference": reference,
                    "replacement": replacement,
                }
            )
            return replacement
        return text

    # Drop metadata, definitions and unsupported elements from a mutable copy.
    allowed = SVG_SUPPORTED_TAGS
    clean_root = _svg_syntax_check(markup)

    def children_to_keep(element):
        for child in list(element):
            tag = _local(child.tag)
            if tag in SVG_METADATA_TAGS or tag == "defs" or tag not in allowed:
                element.remove(child)
            else:
                children_to_keep(child)

    children_to_keep(clean_root)

    def sanitize(element):
        tag = _local(element.tag)
        attrs = {key.split("}")[-1]: value for key, value in list(element.attrib.items())}
        replaced_attrs = {}
        element_id = attrs.get("id")
        for key, value in attrs.items():
            lowered_key = key.lower()
            if lowered_key.startswith("on") or lowered_key.endswith("href"):
                stripped_attributes[key] += 1
                continue
            if key.lower() == "filter":
                stripped_attributes["filter"] += 1
                continue
            if key in ("fill", "stroke") and isinstance(value, str):
                replaced_attrs[key] = resolve_paint(value, key, element_id)
                continue
            if key == "style" and isinstance(value, str):
                declarations = _parse_style_declarations(value)
                if "filter" in declarations:
                    declarations.pop("filter", None)
                    stripped_attributes["filter"] += 1
                for paint in ("fill", "stroke"):
                    if paint in declarations:
                        declarations[paint] = resolve_paint(
                            declarations[paint], paint, element_id
                        )
                replaced_attrs[key] = _format_style(declarations)
                continue
            replaced_attrs[key] = value
        # Remove attributes via local keys; namespaced attributes are rare here.
        element.attrib.clear()
        element.attrib.update(replaced_attrs)
        if tag != "svg" and tag != "g" and tag not in allowed:
            return
        for child in list(element):
            sanitize(child)

    sanitize(clean_root)
    drawable = any(
        _local(node.tag) not in ("svg", "g") for node in clean_root.iter()
    )
    unsupported_elements = sorted(unsupported)
    effect_elements = sorted(
        {tag for tag in unsupported if tag in SVG_EFFECT_ELEMENTS}
    )
    complete = not (
        unsupported
        or stripped_attributes
        or gradient_fallbacks
        or filter_ids
        or defines
    )
    requirements = []
    if filter_ids:
        requirements.append(
            "SVG filters ("
            + ", ".join(filter_ids)
            + ") require an external SVG rasterizer for full fidelity; the builtin "
            "fallback strips filter attributes and renders the unfiltered geometry."
        )
    if gradient_fallbacks:
        requirements.append(
            "Gradient or pattern paints are approximated with their first stop "
            "color by the builtin fallback."
        )
    if unsupported_elements:
        requirements.append(
            "Unsupported SVG elements are skipped by the builtin fallback: "
            + ", ".join(unsupported_elements)
            + "."
        )
    if stripped_attributes:
        requirements.append(
            "Unsupported SVG attributes were stripped: "
            + ", ".join(sorted(stripped_attributes))
            + "."
        )
    if defines:
        requirements.append(
            "Definition elements are not rendered by the builtin fallback: "
            + ", ".join(sorted(defines))
            + "."
        )
    report = {
        "kind": "svg_requirements",
        "engine": ENGINE,
        "complete": complete,
        "supported": bool(drawable),
        "drawable": bool(drawable),
        "partial": bool(drawable and not complete),
        "external_required": not complete,
        "unsupported_elements": unsupported_elements,
        "effect_elements": effect_elements,
        "stripped_metadata": sorted(set(metadata)),
        "stripped_attributes": sorted(stripped_attributes),
        "gradient_fallbacks": gradient_fallbacks,
        "filters": filter_ids,
        "gradients": gradient_ids,
        "definitions": dict(defines),
        "requirements": requirements,
        "fallback": "builtin-partial"
        if drawable
        else "unavailable: no supported drawable SVG shapes",
        "provenance": {"parser": "xml.etree", "engine": ENGINE},
    }
    clean_markup = ET.tostring(clean_root, encoding="unicode")
    return clean_markup, report


def svg_requirements(svg: str | Path, root: Path | str = ".") -> dict[str, Any]:
    """Report SVG feature support and the durable builtin fallback behavior."""
    root_path = Path(root)
    if isinstance(svg, Path):
        path = svg if svg.is_absolute() else root_path / svg
        markup = path.read_text(encoding="utf8")
    elif isinstance(svg, str) and svg.lstrip().startswith("<"):
        markup = svg
    else:
        path = Path(str(svg))
        if not path.is_absolute():
            path = root_path / path
        if not path.is_file():
            raise FileNotFoundError(f"SVG not found: {svg}")
        markup = path.read_text(encoding="utf8")
    _, report = _preprocess_svg(markup)
    return report


def rasterizer_status() -> dict[str, Any]:
    """Expose builtin SVG capabilities and optional external rasterizer detection."""
    external = {}
    for name in ("rsvg-convert", "resvg", "inkscape", "chromium", "google-chrome"):
        external[name] = shutil.which(name)
    try:
        cairosvg = importlib.util.find_spec("cairosvg") is not None
    except (ImportError, ValueError):
        cairosvg = False
    return {
        "builtin": {
            "engine": ENGINE,
            "available": True,
            "supports": sorted(SVG_SUPPORTED_TAGS),
            "attributes": [
                "viewBox",
                "transform",
                "fill",
                "stroke",
                "stroke-width",
                "stroke-linecap",
                "stroke-linejoin",
                "opacity",
                "fill-opacity",
                "stroke-opacity",
                "style (simple declarations)",
            ],
            "ignores": [
                "SVG filters (feTurbulence, feDisplacementMap, blur)",
                "gradient and pattern paint servers",
                "text, image, use, clipPath, mask, style and foreignObject elements",
            ],
            "fallback": (
                "Strips metadata/defs/filter attributes, approximates gradient paints "
                "with the first stop color and renders remaining supported geometry."
            ),
        },
        "external": {
            "required_for": [
                "SVG filters",
                "faithful gradients and patterns",
                "embedded SVG text and images",
                "clipPath, mask and use references",
            ],
            "detected": external,
            "cairosvg": cairosvg,
            "policy": (
                "Optional host tooling only. OpenScissors never downloads or executes "
                "external rasterizers automatically; use the builtin fallback or "
                "pre-rasterized artwork."
            ),
        },
        "durable_fallback": "builtin-partial",
        "provenance": {"engine": ENGINE},
    }


def _raster_cache_dir(root: Path) -> Path:
    return Path(root) / ".osc" / "editorial" / "raster"


def rasterize_svg(
    root: Path | str,
    svg: str | Path,
    width: int,
    height: int,
    *,
    scale: float = 1.0,
    box: dict[str, float] | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Rasterize SVG markup or a file through the builtin fallback with cache."""
    root_path = Path(root)
    if not isinstance(width, int) or isinstance(width, bool) or width < 1:
        raise ValueError("width must be a positive integer")
    if not isinstance(height, int) or isinstance(height, bool) or height < 1:
        raise ValueError("height must be a positive integer")
    if not isinstance(scale, (int, float)) or isinstance(scale, bool) or not (
        math.isfinite(scale) and scale > 0
    ):
        raise ValueError("scale must be a positive finite number")
    source_info: dict[str, Any]
    if isinstance(svg, Path):
        source_path = svg if svg.is_absolute() else root_path / svg
        if not source_path.is_file():
            raise FileNotFoundError(f"SVG not found: {svg}")
        raw = source_path.read_bytes()
        original = str(svg)
        source_info = {"kind": "file", "original": original}
        resolved = source_path.resolve()
        try:
            source_info["path"] = resolved.relative_to(root_path.resolve()).as_posix()
        except ValueError:
            source_info["path"] = None
        source_info["_resolved"] = resolved
    elif isinstance(svg, str) and svg.lstrip().startswith("<"):
        raw = svg.encode("utf8")
        source_info = {"kind": "inline", "original": None, "path": None}
    else:
        source_path = Path(str(svg))
        if not source_path.is_absolute():
            source_path = root_path / source_path
        if not source_path.is_file():
            raise FileNotFoundError(f"SVG not found: {svg}")
        raw = source_path.read_bytes()
        resolved = source_path.resolve()
        source_info = {"kind": "file", "original": str(svg)}
        try:
            source_info["path"] = resolved.relative_to(root_path.resolve()).as_posix()
        except ValueError:
            source_info["path"] = None
        source_info["_resolved"] = resolved
    markup = raw.decode("utf8")
    clean_markup, requirements = _preprocess_svg(markup)
    if not requirements["drawable"]:
        raise ValueError(
            "SVG has no supported drawable shapes after preprocessing: "
            + "; ".join(requirements["requirements"])
        )
    box_values = box or {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}
    box_normalized = normalize_region(box_values, "box") if box else (0.0, 0.0, 1.0, 1.0)
    out_w = max(1, round(width * scale))
    out_h = max(1, round(height * scale))
    raw_sha = hashlib.sha256(raw).hexdigest()
    key_payload = {
        "engine": ENGINE,
        "source_sha256": raw_sha,
        "width": out_w,
        "height": out_h,
        "scale": round(float(scale), 9),
        "box": [round(value, 9) for value in box_normalized],
    }
    cache_key = hashlib.sha256(
        json.dumps(key_payload, sort_keys=True, separators=(",", ":")).encode("utf8")
    ).hexdigest()
    cache_dir = _raster_cache_dir(root_path)
    cache_file = cache_dir / f"{cache_key[:32]}.png"
    cache_hit = False
    if cache_file.is_file() and not refresh:
        try:
            with Image.open(cache_file) as image:
                image.verify()
            cache_hit = True
        except Exception:  # noqa: BLE001 - a corrupt cache entry is rebuilt
            cache_hit = False
    if not cache_hit:
        try:
            layer = SvgLayer(
                id="typography-svg",
                markup=clean_markup,
                box=Box(
                    x=box_normalized[0],
                    y=box_normalized[1],
                    width=box_normalized[2],
                    height=box_normalized[3],
                ),
            )
            rendered = render_svg_content(layer, width=out_w, height=out_h)
        except ValueError as exc:
            raise ValueError(f"SVG rasterization failed: {exc}") from exc
        buffer = io.BytesIO()
        Image.fromarray(rendered, "RGBA").save(buffer, format="PNG")
        atomic_write_bytes(cache_file, buffer.getvalue())
    png_bytes = cache_file.read_bytes()
    png_sha = hashlib.sha256(png_bytes).hexdigest()
    warnings = list(requirements["requirements"])
    public_source = {key: value for key, value in source_info.items() if not key.startswith("_")}
    return {
        "kind": "svg_raster",
        "source": {**public_source, "sha256": raw_sha},
        "width": out_w,
        "height": out_h,
        "scale": float(scale),
        "box": {
            "x": box_normalized[0],
            "y": box_normalized[1],
            "width": box_normalized[2],
            "height": box_normalized[3],
        },
        "cache_key": cache_key,
        "cache_file": str(cache_file),
        "cache_hit": cache_hit,
        "png_sha256": png_sha,
        "png_bytes": len(png_bytes),
        "requirements": requirements,
        "warnings": warnings,
        "rasterizer": {
            "engine": ENGINE,
            "external_required": requirements["external_required"],
            "fallback": "builtin-partial",
        },
        "provenance": {
            "engine": ENGINE,
            "cache": ".osc/editorial/raster",
            "atomic_write": True,
        },
    }


# ---------------------------------------------------------------------------
# Fonts and actual glyph coverage


def _default_font_path() -> Path | None:
    candidates = [
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
        Path("/Library/Fonts/DejaVuSans.ttf"),
        Path("C:/Windows/Fonts/DejaVuSans.ttf"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 12)
        path = getattr(font, "path", None)
        if path and Path(path).is_file():
            return Path(path)
    except OSError:
        pass
    return None


def _display_path(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


def _inspect_font(path: Path | str, root: Path, font_index: int = 0) -> dict[str, Any]:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path(root) / candidate
    candidate = candidate.resolve()
    if not candidate.is_file():
        raise ValueError(f"Font file not found: {path}")
    if candidate.suffix.lower() not in FONT_SUFFIXES:
        raise ValueError("Font must be a TrueType or OpenType font or collection")
    try:
        with TTFont(candidate, fontNumber=font_index, lazy=True) as face:
            cmap = face.getBestCmap() or {}
            try:
                family = face["name"].getBestFamilyName()
            except (KeyError, AttributeError):
                family = candidate.stem
            glyph_order = face.getGlyphOrder()
    except (TTLibError, OSError, KeyError, IndexError, ValueError) as exc:
        raise ValueError(f"Invalid font or face index for {candidate}") from exc
    return {
        "path": _display_path(root, candidate),
        "absolute_path": str(candidate),
        "family": family or candidate.stem,
        "index": font_index,
        "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
        "glyph_count": len(glyph_order),
        "_cmap": set(cmap.keys()),
    }


def _entry(codepoint: int) -> dict[str, str]:
    char = chr(codepoint)
    return {
        "char": char if char.isprintable() else f"\\u{codepoint:04x}",
        "codepoint": f"U+{codepoint:04X}",
    }


def glyph_coverage(
    text: str,
    font_file: str | None = None,
    *,
    root: Path | str = ".",
    font_index: int = 0,
    fallbacks: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Inspect actual font cmap coverage for the characters in text."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    root_path = Path(root)
    if font_file is None:
        default = _default_font_path()
        if default is None:
            return {
                "kind": "glyph_coverage",
                "text": text,
                "verified": False,
                "ok": None,
                "coverage": None,
                "required": [],
                "missing": [],
                "remaining_missing": [],
                "fallbacks": [],
                "reason": "No inspectable font was found on this host",
                "provenance": {"engine": "fontTools", "method": "cmap"},
            }
        primary = _inspect_font(default, root_path, font_index)
        requested_primary = None
    else:
        primary = _inspect_font(font_file, root_path, font_index)
        requested_primary = font_file
    codepoints: list[int] = []
    seen = set()
    for char in text:
        if char.isspace():
            continue
        value = ord(char)
        if value not in seen:
            seen.add(value)
            codepoints.append(value)
    primary_cmap = primary.pop("_cmap")
    required = [_entry(value) for value in codepoints]
    missing_codes = [value for value in codepoints if value not in primary_cmap]
    covered = len(codepoints) - len(missing_codes)
    remaining = list(missing_codes)
    fallback_rows = []
    chain_used: list[str] = []
    for fallback in fallbacks:
        fallback_font = _inspect_font(fallback, root_path, font_index=0)
        fallback_cmap = fallback_font.pop("_cmap")
        covers = [value for value in remaining if value in fallback_cmap]
        remaining = [value for value in remaining if value not in fallback_cmap]
        alone_ok = all(value in fallback_cmap for value in codepoints)
        if covers:
            chain_used.append(fallback_font["path"])
        fallback_rows.append(
            {
                "font": fallback_font,
                "requested": str(fallback),
                "covers": [_entry(value) for value in covers],
                "alone_ok": alone_ok,
                "remaining": len(remaining),
            }
        )
    verified = True
    total = len(codepoints)
    return {
        "kind": "glyph_coverage",
        "text": text,
        "verified": verified,
        "font": {**primary, "requested": requested_primary},
        "required": required,
        "missing": [_entry(value) for value in missing_codes],
        "coverage": round((total - len(remaining)) / total, 4) if total else 1.0,
        "primary_coverage": round(covered / total, 4) if total else 1.0,
        "ok": not remaining,
        "remaining_missing": [_entry(value) for value in remaining],
        "fallbacks": fallback_rows,
        "fallback_chain_used": chain_used,
        "provenance": {"engine": "fontTools", "method": "cmap"},
    }


def _font_project_source(root: Path, value: str) -> tuple[Path, str, bool, str | None]:
    """Return (inspect_path, project_relative_path, copy_needed, imported_from)."""
    base = Path(root).resolve()
    candidate = Path(value)
    if candidate.is_absolute():
        source = candidate.resolve()
        if not source.is_file():
            raise ValueError(f"Font file not found: {value}")
        if source.suffix.lower() not in FONT_SUFFIXES:
            raise ValueError("Font must be a TrueType or OpenType font or collection")
        if source.is_relative_to(base):
            return source, source.relative_to(base).as_posix(), False, None
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
        rel = f"typography-media/fonts/{digest}{source.suffix.lower()}"
        return source, rel, True, str(value)
    if ".." in candidate.parts:
        raise ValueError(f"Font path must stay inside the project root: {value}")
    source = (base / candidate).resolve()
    if not source.is_relative_to(base):
        raise ValueError(f"Font path must stay inside the project root: {value}")
    if not source.is_file():
        raise ValueError(f"Font file not found: {value}")
    if source.suffix.lower() not in FONT_SUFFIXES:
        raise ValueError("Font must be a TrueType or OpenType font or collection")
    return source, source.relative_to(base).as_posix(), False, None


def _materialize_font_copy(root: Path, source: Path, rel: str, materialize: bool) -> None:
    if not materialize:
        return
    destination = Path(root) / rel
    if destination.is_file():
        return
    atomic_write_bytes(destination, source.read_bytes())


def _with_display_path(
    coverage: dict[str, Any], rel: str | None, imported_from: str | None
) -> dict[str, Any]:
    result = copy.deepcopy(coverage)
    if result.get("verified") and rel is not None:
        result["font"]["path"] = rel
        if imported_from is not None:
            result["font"]["source_path"] = imported_from
    return result


def choose_font_for_text(
    root: Path | str,
    text: str,
    primary_font_file: str | None,
    *,
    font_index: int = 0,
    fallback_fonts: tuple[str, ...] | list[str] = (),
    materialize: bool = False,
) -> dict[str, Any]:
    """Inspect coverage and choose one renderable font (with fallback if needed)."""
    root_path = Path(root)
    warnings: list[str] = []
    fallback_used = False
    imported_from = None

    def inspect_fallback(fallback: str):
        nonlocal fallback_used, imported_from
        fsource, frel, fcopy, forigin = _font_project_source(root_path, fallback)
        alone = glyph_coverage(text, str(fsource), root=root_path, font_index=0)
        if alone.get("ok") is True:
            _materialize_font_copy(root_path, fsource, frel, materialize)
            fallback_used = True
            imported_from = forigin
            coverage = _with_display_path(alone, frel, forigin)
            return frel, coverage
        return None, None

    if primary_font_file is None:
        coverage = glyph_coverage(
            text, None, root=root_path, font_index=font_index, fallbacks=tuple(fallback_fonts)
        )
        if coverage.get("verified") is False:
            warnings.append("No inspectable default font was found for glyph coverage")
        if coverage.get("ok") is False:
            for fallback in fallback_fonts:
                chosen, alone = inspect_fallback(fallback)
                if chosen is not None:
                    alone["primary_missing"] = coverage["missing"]
                    alone["primary_font"] = coverage["font"]
                    return {
                        "font_file": chosen,
                        "font_index": font_index,
                        "coverage": alone,
                        "fallback_used": True,
                        "imported_from": imported_from,
                        "ok": True,
                        "warnings": warnings,
                    }
                try:
                    _font_project_source(root_path, fallback)
                except ValueError as exc:
                    warnings.append(str(exc))
            coverage["single_font"] = False
            coverage["ok"] = False
        return {
            "font_file": None,
            "font_index": font_index,
            "coverage": coverage,
            "fallback_used": False,
            "imported_from": None,
            "ok": coverage.get("ok") is True,
            "warnings": warnings,
        }

    source, rel, copy_needed, origin = _font_project_source(root_path, primary_font_file)
    primary = glyph_coverage(text, str(source), root=root_path, font_index=font_index)
    coverage = _with_display_path(primary, rel, origin)
    if primary.get("ok") is True:
        _materialize_font_copy(root_path, source, rel, materialize)
        return {
            "font_file": rel,
            "font_index": font_index,
            "coverage": coverage,
            "fallback_used": False,
            "imported_from": origin,
            "ok": True,
            "warnings": warnings,
        }
    for fallback in fallback_fonts:
        chosen, alone = inspect_fallback(fallback)
        if chosen is not None:
            alone["primary_missing"] = coverage["missing"]
            alone["primary_font"] = coverage["font"]
            _materialize_font_copy(root_path, source, rel, materialize)
            return {
                "font_file": chosen,
                "font_index": 0 if fallback_used else font_index,
                "coverage": alone,
                "fallback_used": True,
                "imported_from": imported_from,
                "ok": True,
                "warnings": warnings,
            }
        try:
            _font_project_source(root_path, fallback)
        except ValueError as exc:
            warnings.append(str(exc))
    chain = glyph_coverage(
        text, str(source), root=root_path, font_index=font_index, fallbacks=tuple(fallback_fonts)
    )
    chain = _with_display_path(chain, rel, origin)
    if chain.get("remaining_missing"):
        warnings.append(
            "Font lacks glyphs: "
            + ", ".join(item["codepoint"] for item in chain["remaining_missing"])
        )
    chain["single_font"] = False
    chain["ok"] = False
    _materialize_font_copy(root_path, source, rel, materialize)
    return {
        "font_file": rel,
        "font_index": font_index,
        "coverage": chain,
        "fallback_used": False,
        "imported_from": origin,
        "ok": False,
        "warnings": warnings,
    }


def _font_reference(
    root: Path, value: str | None, info: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        source, rel, copy_needed, origin = _font_project_source(root, value)
    except ValueError:
        if info is not None and info.get("path") == value and info.get("sha256"):
            return {
                "path": value,
                "sha256": info["sha256"],
                "copy_needed": bool(info.get("source_path")),
                "imported_from": info.get("source_path"),
                "materialized": False,
            }
        raise
    return {
        "path": rel,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "copy_needed": copy_needed,
        "imported_from": origin,
    }


# ---------------------------------------------------------------------------
# Reusable title styles


def _load_style_catalog(root: Path | str) -> dict[str, Any]:
    path = editorial_state_path(root, "styles.json")
    if not path.is_file():
        return {"schema_version": 1, "styles": {}}
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid title style catalog {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("styles", {}), dict):
        raise ValueError(f"Invalid title style catalog {path}")
    data.setdefault("schema_version", 1)
    data.setdefault("styles", {})
    return data


def _save_style_catalog(root: Path | str, catalog: dict[str, Any]) -> Path:
    path = editorial_state_path(root, "styles.json")
    payload = json.dumps(catalog, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    return atomic_write_bytes(path, payload.encode("utf8"))


def save_title_style(
    root: Path | str, style: TitleStyle | dict[str, Any], *, overwrite: bool = True
) -> dict[str, Any]:
    """Persist a reusable title style in the project-local style catalog."""
    if isinstance(style, TitleStyle):
        validated = style
        defaults_filled = []
    else:
        validated = TitleStyle.model_validate(style)
        defaults_filled = sorted(set(TitleStyle.model_fields) - set(style))
    catalog = _load_style_catalog(root)
    if validated.name in catalog["styles"] and not overwrite:
        raise FileExistsError(f"Title style already exists: {validated.name}")
    data = validated.model_dump(mode="json")
    catalog["styles"][validated.name] = data
    _save_style_catalog(root, catalog)
    return {
        "kind": "title_style",
        "style": data,
        "defaults_filled": defaults_filled,
        "catalog": str(editorial_state_path(root, "styles.json")),
    }


def load_title_styles(root: Path | str) -> dict[str, Any]:
    """List saved reusable title styles."""
    catalog = _load_style_catalog(root)
    validated = {}
    for name, value in sorted(catalog["styles"].items()):
        model = TitleStyle.model_validate(value)
        validated[name] = model.model_dump(mode="json")
    return {"kind": "title_styles", "styles": validated, "count": len(validated)}


def get_title_style(root: Path | str, name: str) -> TitleStyle:
    catalog = _load_style_catalog(root)
    if name not in catalog["styles"]:
        raise ValueError(f"Unknown title style: {name}")
    return TitleStyle.model_validate(catalog["styles"][name])


def _resolve_style(root: Path | str, request: TypographyRequest) -> TitleStyle:
    if request.style_ref is not None:
        return get_title_style(root, request.style_ref)
    if request.style is not None:
        return request.style
    raise ValueError("No title style provided")


# ---------------------------------------------------------------------------
# Typography object discovery and target resolution


def _typography_state(root: Path | str) -> dict[str, Any]:
    state = load_editorial_state(root, "typography.json")
    state.setdefault("assets", {})
    return state


def _asset_references(project: Project, asset_id: str) -> list[dict[str, str]]:
    refs = []
    for seq in project.sequences:
        for track in seq.tracks:
            for clip in track.clips:
                if clip.asset == asset_id:
                    refs.append(
                        {"sequence": seq.id, "track": track.id, "clip": clip.id}
                    )
    return refs


def _typography_objects(project: Project, root: Path | str, seq: Sequence) -> list[dict[str, Any]]:
    root_path = Path(root)
    state = _typography_state(root_path)
    assets_state = state.get("assets", {})
    objects: list[dict[str, Any]] = []
    for track in seq.tracks:
        if track.kind != "video":
            continue
        for clip in track.clips:
            if clip.nested:
                continue
            try:
                asset = project.asset(clip.asset)
            except ValueError:
                continue
            span = clip.span.model_dump()
            source = {
                "in": str(clip.map_time(clip.span.start, seq.fps)),
                "out": str(clip.map_time(clip.span.end, seq.fps)),
                "reversed": clip.map_time(clip.span.end, seq.fps)
                < clip.map_time(clip.span.start, seq.fps),
            }
            try:
                geometry = map_layer_box(project, seq, clip, clip.span.start, root=root)
                bbox = geometry["bbox"]
            except Exception:  # noqa: BLE001
                bbox = None
            refs = _asset_references(project, asset.id)
            if asset.kind == "card" and asset.card is not None:
                lines = [line.model_dump(mode="json") for line in asset.card.lines]
                text = "\n".join(line.text for line in asset.card.lines)
                label = next(
                    (line.text for line in asset.card.lines if line.text.strip()), asset.id
                )
                objects.append(
                    {
                        "id": f"typography:{seq.id}:{track.id}:{clip.id}",
                        "label": label,
                        "kind": "card",
                        "classification": "editable_title",
                        "editable_text": True,
                        "editable": True,
                        "replaceable": True,
                        "clip": clip.id,
                        "track": track.id,
                        "asset": asset.id,
                        "span": span,
                        "enabled": clip.enabled,
                        "source": source,
                        "lines": lines,
                        "text": text,
                        "font_references": sorted(
                            {line["font_file"] for line in lines if line.get("font_file")}
                        ),
                        "shared": len(refs) > 1,
                        "asset_references": refs,
                        "bbox": bbox,
                        "affected": [span],
                        "confidence": 0.95,
                        "provenance": {"method": "card-layer"},
                    }
                )
            elif asset.kind == "image":
                entry = assets_state.get(asset.id, {}) if isinstance(assets_state, dict) else {}
                master = entry.get("master") if isinstance(entry, dict) else None
                source_text = entry.get("source_text", "") if isinstance(entry, dict) else ""
                label = (
                    entry.get("label")
                    if isinstance(entry, dict) and entry.get("label")
                    else asset.id
                )
                objects.append(
                    {
                        "id": f"typography:{seq.id}:{track.id}:{clip.id}",
                        "label": label,
                        "kind": "art",
                        "classification": "vector_typography"
                        if master
                        else "graphic_overlay",
                        "editable_text": False,
                        "editable": False,
                        "replaceable": True,
                        "clip": clip.id,
                        "track": track.id,
                        "asset": asset.id,
                        "span": span,
                        "enabled": clip.enabled,
                        "source": source,
                        "lines": [],
                        "text": source_text,
                        "master": master,
                        "font_references": entry.get("font_references", [])
                        if isinstance(entry, dict)
                        else [],
                        "shared": len(refs) > 1,
                        "asset_references": refs,
                        "bbox": bbox,
                        "affected": [span],
                        "confidence": 0.9 if master else 0.8,
                        "provenance": {"method": "image-layer"},
                    }
                )
    for index, cue in enumerate(seq.cues):
        cue_key = cue.id if cue.id is not None else f"@{index}"
        helper = _cue_object(seq, cue, index, cue.span.start)
        style = next((item for item in seq.styles if item.name == cue.style), None)
        objects.append(
            {
                "id": f"typography:{seq.id}:captions:{cue_key}",
                "label": cue.text,
                "kind": "caption",
                "classification": "editable_caption",
                "editable_text": True,
                "editable": True,
                "replaceable": False,
                "clip": None,
                "track": "captions",
                "asset": None,
                "span": cue.span.model_dump(),
                "enabled": True,
                "source": None,
                "lines": [],
                "text": cue.text,
                "cue": cue.id,
                "cue_key": cue_key,
                "style": cue.style,
                "style_record": None
                if style is None
                else style.model_dump(mode="json"),
                "font_references": [style.font_file]
                if style is not None and style.font_file
                else [],
                "shared": False,
                "asset_references": [],
                "bbox": helper.get("bbox"),
                "region": helper.get("region"),
                "affected": [cue.span.model_dump()],
                "confidence": 0.95,
                "provenance": {"method": "caption-cue"},
            }
        )
    return objects


def find_typography(
    project: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    kind: str | None = None,
    search: str = "",
    clip: str | None = None,
    frame: int | None = None,
    region: Any = None,
) -> dict[str, Any]:
    """List editable titles, captions and SVG/raster art with coordinates."""
    seq = project.sequence(sequence)
    objects = _typography_objects(project, root, seq)
    normalized_region = normalize_region(region) if region is not None else None
    needle = search.casefold()
    rows = []
    for obj in objects:
        if kind is not None and obj["kind"] != kind and obj["classification"] != kind:
            continue
        if clip is not None and obj.get("clip") != clip:
            continue
        if needle and needle not in obj["label"].casefold() and needle not in obj["text"].casefold():
            continue
        if frame is not None:
            if not obj["span"]["start"] <= frame < obj["span"]["end"]:
                continue
        if normalized_region is not None:
            if obj.get("bbox") is None:
                continue
            if region_overlap(normalized_region, obj["bbox"]) <= 0.01:
                continue
        rows.append(obj)
    return {
        "kind": "typography_objects",
        "revision": project.revision,
        "sequence": seq.id,
        "objects": rows,
        "count": len(rows),
        "hints": [
            {
                "action": "preview_typography",
                "target": rows[0]["id"],
                "optional": True,
            }
        ]
        if rows
        else [],
        "provenance": {"method": "typography-discovery"},
    }


TARGET_KEYS = {"id", "clip", "track", "asset", "text", "search", "kind", "line", "cue"}


def _target_key(obj: dict[str, Any]) -> str:
    if obj["kind"] == "caption":
        return f"cue:{obj['cue_key']}"
    return f"clip:{obj['track']}/{obj['clip']}"


def _resolve_targets(
    project: Project,
    root: Path | str,
    seq: Sequence,
    target: dict[str, Any],
    *,
    allow_multiple: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(target, dict) or not target:
        raise ValueError(
            "Provide a target selector: id, clip, track, asset, text, search, cue or kind"
        )
    unknown = sorted(set(target) - TARGET_KEYS)
    if unknown:
        raise ValueError(f"Unknown target selector fields: {', '.join(unknown)}")
    objects = _typography_objects(project, root, seq)
    matches = []
    for obj in objects:
        if "id" in target and obj["id"] != target["id"]:
            continue
        if "clip" in target and obj.get("clip") != target["clip"]:
            continue
        if "track" in target and obj.get("track") != target["track"]:
            continue
        if "asset" in target and obj.get("asset") != target["asset"]:
            continue
        if "kind" in target and obj["kind"] != target["kind"]:
            continue
        if "cue" in target:
            if obj["kind"] != "caption":
                continue
            if str(obj.get("cue_key")) != str(target["cue"]) and str(obj.get("cue")) != str(
                target["cue"]
            ):
                continue
        if "text" in target:
            needle = str(target["text"]).casefold()
            if not needle:
                raise ValueError("text selector must not be empty")
            haystacks = [obj["text"]]
            if obj["kind"] == "card":
                haystacks = [line["text"] for line in obj["lines"]]
            if not any(haystack.casefold() == needle for haystack in haystacks):
                continue
        if "search" in target:
            needle = str(target["search"]).casefold()
            if not needle:
                raise ValueError("search selector must not be empty")
            haystack = f"{obj['label']}\n{obj['text']}".casefold()
            if needle not in haystack:
                continue
        matches.append(obj)
    if not matches:
        available = ", ".join(obj["id"] for obj in objects) or "none"
        raise ValueError(f"No typography objects match target {target} (available: {available})")
    if len(matches) > 1 and not allow_multiple:
        candidates = ", ".join(obj["id"] for obj in matches)
        raise ValueError(
            f"Ambiguous typography target matched {len(matches)} objects ({candidates}); "
            "narrow the selector or pass all=True"
        )
    return matches


def _line_indexes(
    obj: dict[str, Any], request: TypographyRequest, target_line: Any
) -> list[int]:
    if obj["kind"] != "card":
        raise ValueError("line index applies to title cards only")
    if request.line is not None and target_line is not None and request.line != target_line:
        raise ValueError("Conflicting line selectors in request and target")
    line = request.line if request.line is not None else target_line
    line_count = len(obj["lines"])
    if line is None:
        if line_count == 1:
            return [0]
        raise ValueError(
            f"Title {obj['label']!r} has {line_count} lines; specify line to choose one"
        )
    if not isinstance(line, int) or isinstance(line, bool) or not 0 <= line < line_count:
        raise ValueError(f"Line index {line} outside title with {line_count} lines")
    return [line]


# ---------------------------------------------------------------------------
# SVG media materialization


def _preserve_svg_master(
    root: Path,
    source_info: dict[str, Any],
    raw_bytes: bytes,
    *,
    materialize: bool,
) -> dict[str, Any]:
    sha = hashlib.sha256(raw_bytes).hexdigest()
    resolved = source_info.get("_resolved")
    if resolved is not None and source_info.get("path"):
        rel = source_info["path"]
        return {
            "path": rel,
            "sha256": sha,
            "source": source_info.get("original"),
            "inline": False,
            "preserved": True,
            "copied": False,
        }
    rel = f"typography-media/{sha[:16]}.svg"
    if materialize:
        destination = root / rel
        if not destination.is_file() or destination.read_bytes() != raw_bytes:
            atomic_write_bytes(destination, raw_bytes)
    return {
        "path": rel,
        "sha256": sha,
        "source": source_info.get("original"),
        "inline": source_info.get("kind") == "inline",
        "preserved": True,
        "copied": True,
    }


def _materialize_png(
    root: Path, png_bytes: bytes, png_sha: str, *, materialize: bool
) -> str:
    rel = f"typography-media/{png_sha[:16]}.png"
    if materialize:
        destination = root / rel
        if not destination.is_file() or hashlib.sha256(destination.read_bytes()).hexdigest() != png_sha:
            atomic_write_bytes(destination, png_bytes)
    return rel


def _svg_source_info(root: Path, svg: str | None, svg_markup: str | None):
    if (svg is None) == (svg_markup is None):
        raise ValueError("Provide exactly one of svg or svg_markup")
    if svg_markup is not None:
        raw = svg_markup.encode("utf8")
        markup = svg_markup
        source_info = {"kind": "inline", "original": None, "path": None}
    else:
        text = str(svg)
        if text.lstrip().startswith("<"):
            raw = text.encode("utf8")
            markup = text
            source_info = {"kind": "inline", "original": None, "path": None}
        else:
            path = Path(text)
            if not path.is_absolute():
                path = Path(root) / path
            if not path.is_file():
                raise FileNotFoundError(f"SVG not found: {svg}")
            raw = path.read_bytes()
            markup = raw.decode("utf8")
            resolved = path.resolve()
            source_info = {"kind": "file", "original": text}
            try:
                source_info["path"] = resolved.relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                source_info["path"] = None
            source_info["_resolved"] = resolved
    return markup, raw, source_info


def materialize_svg(
    root: Path | str,
    asset_id: str,
    svg: str | None = None,
    *,
    svg_markup: str | None = None,
    width: int,
    height: int,
    scale: float = 1.0,
    label: str = "",
    source_text: str = "",
    record: bool = True,
) -> dict[str, Any]:
    """Rasterize SVG, preserve its master and return a ready image Asset record."""
    root_path = Path(root)
    markup, raw, source_info = _svg_source_info(root_path, svg, svg_markup)
    clean_markup, requirements = _preprocess_svg(markup)
    if not requirements["drawable"]:
        raise ValueError(
            "SVG has no supported drawable shapes after preprocessing: "
            + "; ".join(requirements["requirements"])
        )
    out_w = max(1, round(width * scale))
    out_h = max(1, round(height * scale))
    raster = rasterize_svg(root_path, markup, width, height, scale=scale)
    png_bytes = Path(raster["cache_file"]).read_bytes()
    png_sha = raster["png_sha256"]
    master = _preserve_svg_master(root_path, source_info, raw, materialize=True)
    rel_png = _materialize_png(root_path, png_bytes, png_sha, materialize=True)
    asset = Asset(
        id=asset_id,
        kind="image",
        path=rel_png,
        info=MediaInfo(width=out_w, height=out_h, fingerprint=png_sha, alpha=True),
        tags=("typography",),
        streams=("video",),
    )
    entry = {
        "kind": "typography_asset",
        "asset": asset_id,
        "label": label or source_text or asset_id,
        "source_text": source_text,
        "master": master,
        "png": {
            "path": rel_png,
            "sha256": png_sha,
            "width": out_w,
            "height": out_h,
            "cache_key": raster["cache_key"],
            "cache_hit": raster["cache_hit"],
        },
        "font_references": [],
        "requirements": requirements,
        "rasterizer": raster["rasterizer"],
    }
    if record:
        state = _typography_state(root_path)
        state["assets"][asset_id] = entry
        save_editorial_state(root_path, "typography.json", state)
    return {
        "kind": "svg_asset",
        "asset": asset.model_dump(mode="json"),
        "asset_model": asset,
        "master": master,
        "raster": raster,
        "png": entry["png"],
        "entry": entry,
        "warnings": raster["warnings"],
    }


# ---------------------------------------------------------------------------
# Caption style helpers


def _caption_style_name(
    seq: Sequence,
    style: TitleStyle,
    target_cue_keys: list[str],
    old_paths: set[str],
) -> tuple[str, Style | None, bool]:
    """Return (style name, existing record or None, creates new record)."""
    existing = {item.name: item for item in seq.styles}
    target_keys = set(target_cue_keys)

    def cue_key(cue: Cue, index: int) -> str:
        return cue.id if cue.id is not None else f"@{index}"

    user_keys = {
        cue_key(cue, index)
        for index, cue in enumerate(seq.cues)
        if cue.style == style.name
    }
    if style.name not in existing:
        path = f"sequences/{seq.id}/styles/{style.name}"
        return style.name, None, path not in old_paths
    if user_keys <= target_keys:
        return style.name, existing[style.name], False
    digest = hashlib.sha256(
        json.dumps(
            {"name": style.name, "targets": sorted(target_keys)}, sort_keys=True
        ).encode("utf8")
    ).hexdigest()[:4]
    candidate = f"{style.name}-{digest}"
    counter = 2
    while True:
        path = f"sequences/{seq.id}/styles/{candidate}"
        if candidate in existing:
            if path in old_paths:
                return candidate, existing[candidate], False
        else:
            return candidate, None, True
        candidate = f"{style.name}-{digest}-{counter}"
        counter += 1


def _caption_style_record(
    seq: Sequence,
    name: str,
    style: TitleStyle,
    existing: Style | None,
    font_file: str | None,
    font_index: int,
) -> Style:
    base = existing.model_dump(mode="json") if existing is not None else Style(name=name).model_dump(mode="json")
    side = min(seq.width, seq.height)
    base.update(
        {
            "name": name,
            "font": style.font,
            "size": max(1, round(style.size * side)),
            "color": style.color,
            "font_file": font_file,
            "font_index": font_index,
            "bold": style.weight == "bold",
            "outline": min(30.0, max(0.0, style.outline * side)) if style.outline else 0.0,
            "outline_color": style.outline_color,
            "shadow": min(100.0, max(0.0, style.shadow * side)),
            "shadow_color": style.shadow_color,
            "alignment": {"left": 1, "center": 2, "right": 3}[style.align],
        }
    )
    return Style.model_validate(base)


def _propose(proposed: dict[str, Any], path: str, value: Any) -> None:
    value = copy.deepcopy(value)
    if path in proposed and proposed[path] != value:
        raise ValueError(f"Conflicting typography edits for {path}")
    proposed[path] = value


def _propose_style_record(
    proposed: dict[str, Any],
    old_paths: set[str],
    seq: Sequence,
    name: str,
    existing_styles: dict[str, Style],
    desired: Style,
    granular_fields: tuple[str, ...],
) -> None:
    path = f"sequences/{seq.id}/styles/{name}"
    if path in old_paths or name not in existing_styles:
        _propose(proposed, path, desired.model_dump(mode="json"))
        return
    data = desired.model_dump(mode="json")
    for field in granular_fields:
        _propose(proposed, f"{path}/{field}", data[field])


# ---------------------------------------------------------------------------
# Operation derivation from merged project documents


def _operations_for_diff(project: Project, merged: Project) -> list[Operation]:
    operations: list[Operation] = []
    original_assets = {asset.id: asset for asset in project.assets}
    for asset in merged.assets:
        previous = original_assets.get(asset.id)
        if previous is None:
            operations.append(Register(asset=asset))
        elif previous != asset:
            operations.append(UpdateAsset(asset=asset))
    for sequence in merged.sequences:
        previous = project.sequence(sequence.id)
        if sequence.cues != previous.cues or sequence.styles != previous.styles:
            operations.append(
                Captions(
                    sequence=sequence.id,
                    cues=sequence.cues,
                    styles=sequence.styles,
                    append=False,
                )
            )
        merged_tracks = {track.id: track for track in sequence.tracks}
        original_tracks = {track.id: track for track in previous.tracks}
        for track_id, track in merged_tracks.items():
            old_track = original_tracks.get(track_id)
            if old_track is None:
                for clip in track.clips:
                    operations.append(
                        Place(sequence=sequence.id, track=track_id, clip=clip)
                    )
                continue
            old_clips = {clip.id: clip for clip in old_track.clips}
            new_clips = {clip.id: clip for clip in track.clips}
            for clip_id in old_clips:
                if clip_id not in new_clips:
                    operations.append(
                        Remove(sequence=sequence.id, track=track_id, clip_id=clip_id)
                    )
            for clip in track.clips:
                old_clip = old_clips.get(clip.id)
                if old_clip is None:
                    operations.append(
                        Place(sequence=sequence.id, track=track_id, clip=clip)
                    )
                    continue
                if old_clip == clip:
                    continue
                if old_clip.model_copy(update={"picture": clip.picture}) == clip:
                    operations.append(
                        Visual(
                            sequence=sequence.id,
                            track=track_id,
                            clip_id=clip.id,
                            settings=clip.picture,
                        )
                    )
                elif old_clip.model_copy(
                    update={"asset": clip.asset, "source_in": clip.source_in}
                ) == clip:
                    operations.append(
                        Replace(
                            sequence=sequence.id,
                            track=track_id,
                            clip_id=clip.id,
                            asset=clip.asset,
                            source_in=clip.source_in,
                        )
                    )
                else:
                    operations.append(
                        Remove(sequence=sequence.id, track=track_id, clip_id=clip.id)
                    )
                    operations.append(
                        Place(sequence=sequence.id, track=track_id, clip=clip)
                    )
            if old_track.model_copy(update={"clips": track.clips}) != track:
                raise ValueError(
                    "Typography edits only modify clips, captions and asset records"
                )
        unchanged = previous.model_copy(
            update={
                "tracks": sequence.tracks,
                "cues": sequence.cues,
                "styles": sequence.styles,
            }
        )
        if unchanged != sequence:
            raise ValueError(
                "Typography edits only modify titles, captions and asset records"
            )
    if len(merged.sequences) != len(project.sequences):
        raise ValueError("Typography edits cannot add or remove sequences")
    return operations


def _apply_proposed_document(
    project: Project,
    proposed: dict[str, Any],
    old_fields: list[dict[str, Any]],
    reset_patterns: tuple[str, ...],
) -> tuple[Project, dict[str, Any]]:
    current_doc = project.model_dump(mode="json")
    current_values: dict[str, Any] = {}
    proposals: dict[str, Any] = {}
    for path, value in proposed.items():
        exists, existing = _doc_get(current_doc, path)
        if exists:
            current_values[path] = existing
        # JSON round-trip normalizes tuples/values consistently for reconciliation.
        proposals[path] = json.loads(json.dumps(value, ensure_ascii=False))
    reconciled = reconcile_fields(current_values, old_fields, proposals, reset_patterns)
    merged_doc = copy.deepcopy(current_doc)
    for item in reconciled["restored"]:
        if item["existed"]:
            _doc_set(merged_doc, item["path"], item["value"])
        else:
            _doc_delete(merged_doc, item["path"])
    for path, value in reconciled["final"].items():
        exists, existing = _doc_get(merged_doc, path)
        if exists and existing == value:
            continue
        _doc_set(merged_doc, path, value)
    merged = Project.model_validate(merged_doc)
    return merged, reconciled


def _card_asset_plan(
    project: Project,
    seq: Sequence,
    targets: list[dict[str, Any]],
    old: dict[str, Any] | None,
    old_paths: set[str],
    instance: str,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, dict[str, Any]]]:
    """Resolve card asset targets, cloning shared cards for scoped edits."""
    old_map = (old.get("metadata", {}).get("asset_map") if old else {}) or {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for obj in targets:
        if obj["kind"] == "card":
            groups.setdefault(obj["asset"], []).append(obj)
    plans: dict[tuple[str, str], dict[str, Any]] = {}
    asset_map: dict[str, dict[str, Any]] = dict(old_map)
    for current_asset_id, group in groups.items():
        old_entry = None
        for obj in group:
            candidate = old_map.get(obj["clip"])
            if candidate is not None:
                old_entry = candidate
                break
        if old_entry is not None:
            target_asset_id = old_entry["asset"]
            mode = old_entry.get("mode", "update")
            original_asset_id = old_entry.get("original_asset", current_asset_id)
            source_asset_id = (
                original_asset_id if mode == "create" else target_asset_id
            )
            if mode == "update":
                try:
                    project.asset(target_asset_id)
                except ValueError:
                    # The previously generated asset disappeared; rebuild from current.
                    mode = "create"
                    original_asset_id = current_asset_id
                    source_asset_id = current_asset_id
        else:
            target_pairs = {
                (seq.id, obj["track"], obj["clip"]) for obj in group
            }
            refs = _asset_references(project, current_asset_id)
            outside = [
                ref
                for ref in refs
                if (ref["sequence"], ref["track"], ref["clip"]) not in target_pairs
            ]
            original_asset_id = current_asset_id
            source_asset_id = current_asset_id
            if not outside:
                mode = "update"
                target_asset_id = current_asset_id
            else:
                mode = "create"
                suffix = hashlib.sha256(
                    f"{instance}:{current_asset_id}".encode()
                ).hexdigest()[:6]
                target_asset_id = f"{current_asset_id}-title-{suffix}"
                existing_ids = {a.id for a in project.assets}
                counter = 2
                while (
                    target_asset_id in existing_ids
                    and f"assets/{target_asset_id}" not in old_paths
                ):
                    target_asset_id = (
                        f"{current_asset_id}-title-{suffix}-{counter}"
                    )
                    counter += 1
        draft = None
        if mode == "create":
            try:
                base_asset = project.asset(source_asset_id)
            except ValueError:
                base_asset = project.asset(current_asset_id)
            draft_data = base_asset.model_dump(mode="json")
            draft_data["id"] = target_asset_id
            draft = Asset.model_validate(draft_data).model_dump(mode="json")
        for obj in group:
            plans[(obj["track"], obj["clip"])] = {
                "asset": target_asset_id,
                "mode": mode,
                "draft": draft,
                "source_asset": source_asset_id,
                "original_asset": original_asset_id,
            }
            entry = {
                "original_asset": original_asset_id,
                "asset": target_asset_id,
                "mode": mode,
            }
            if mode == "create":
                entry["card"] = True
            asset_map[obj["clip"]] = entry
    if not groups:
        return plans, {}
    return plans, asset_map


def _propose_card_line_fields(
    plans: dict[tuple[str, str], dict[str, Any]],
    proposed: dict[str, Any],
    pending_drafts: dict[str, dict[str, Any]],
    obj: dict[str, Any],
    line_index: int,
    fields: dict[str, Any],
) -> None:
    plan = plans[(obj["track"], obj["clip"])]
    if plan["mode"] == "create":
        lines = plan["draft"]["card"]["lines"]
        for field, value in fields.items():
            if field == "text" and not isinstance(value, str):
                value = str(value)
            elif field == "color":
                value = normalize_color(value)
            lines[line_index][field] = value
        pending_drafts[plan["asset"]] = plan["draft"]
    else:
        for field, value in fields.items():
            if field == "color":
                value = normalize_color(value)
            _propose(
                proposed,
                f"assets/{plan['asset']}/card/lines/{line_index}/{field}",
                value,
            )


def _card_line_current(project: Project, asset_id: str, line: int) -> dict[str, Any]:
    asset = project.asset(asset_id)
    if asset.kind != "card" or asset.card is None:
        raise ValueError(f"Asset {asset_id} is not a title card")
    if not 0 <= line < len(asset.card.lines):
        raise ValueError(f"Line {line} outside title card {asset_id}")
    return asset.card.lines[line].model_dump(mode="json")


def _obj_span_range(obj: dict[str, Any]) -> FrameRange:
    return FrameRange.model_validate(obj["span"])


# ---------------------------------------------------------------------------
# Planning


def _build_typography(
    project: Project,
    root: Path | str,
    request: TypographyRequest,
    *,
    reset: str | tuple[str, ...] | list[str] | None = None,
    materialize: bool = False,
) -> tuple[dict[str, Any], list[Operation], dict[str, Any]]:
    root_path = Path(root)
    seq = project.sequence(request.sequence)
    targets = _resolve_targets(
        project, root_path, seq, request.target, allow_multiple=request.all
    )
    target_keys = sorted({_target_key(obj) for obj in targets})
    identity = hashlib.sha256(
        json.dumps(
            {"action": request.action, "sequence": seq.id, "targets": target_keys},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf8")
    ).hexdigest()[:10]
    instance = request.instance or f"type-{request.action}-{identity}"
    state = _typography_state(root_path)
    old = state["instances"].get(instance)
    if old is not None:
        old_targets = old.get("metadata", {}).get("target_keys")
        if old_targets is not None and sorted(old_targets) != target_keys:
            raise ValueError(
                f"Instance {instance} belongs to targets {old_targets}, not {target_keys}"
            )
        old_action = old.get("action")
        if old_action is not None and old_action != request.action:
            raise ValueError(
                f"Instance {instance} was created by action {old_action}, not {request.action}"
            )
    old_fields = old.get("fields", []) if old else []
    old_paths = {field["path"] for field in old_fields}
    proposed: dict[str, Any] = {}
    warnings: list[str] = []
    coverage_rows: list[dict[str, Any]] = []
    hints: list[dict[str, Any]] = []
    metadata_extra: dict[str, Any] = {}
    asset_entry_updates: dict[str, Any] = {}

    allowed_kinds = {
        "restyle": {"card", "caption"},
        "replace_text": {"card", "caption"},
        "replace_art": {"card", "art"},
        "move": {"card", "art"},
    }[request.action]
    unsupported = [obj for obj in targets if obj["kind"] not in allowed_kinds]
    if unsupported:
        detail = ", ".join(f"{obj['id']} ({obj['kind']})" for obj in unsupported)
        raise ValueError(
            f"Action {request.action} does not support target kinds: {detail}"
        )

    if request.action == "restyle":
        if request.text is not None or request.svg is not None or request.svg_markup is not None:
            raise ValueError("restyle does not accept text or SVG fields")
        style = _resolve_style(root_path, request)
        target_cues = [obj for obj in targets if obj["kind"] == "caption"]
        target_cue_keys = [obj["cue_key"] for obj in target_cues]
        card_plans, card_asset_map = _card_asset_plan(
            project, seq, targets, old, old_paths, instance
        )
        pending_drafts: dict[str, dict[str, Any]] = {}
        for obj in targets:
            if obj["kind"] == "card":
                line_indexes = _line_indexes(obj, request, request.target.get("line"))
                card_plan = card_plans[(obj["track"], obj["clip"])]
                for line_index in line_indexes:
                    line = _card_line_current(
                        project, card_plan["source_asset"], line_index
                    )
                    chosen = choose_font_for_text(
                        root_path,
                        line["text"],
                        style.font_file if style.font_file is not None else line.get("font_file"),
                        font_index=0,
                        fallback_fonts=request.fallback_fonts,
                        materialize=materialize,
                    )
                    warnings.extend(chosen["warnings"])
                    coverage_rows.append(
                        {
                            "target": obj["id"],
                            "line": line_index,
                            "text": line["text"],
                            "font_file": chosen["font_file"],
                            "coverage": chosen["coverage"],
                            "fallback_used": chosen["fallback_used"],
                            "ok": chosen["ok"],
                        }
                    )
                    if style.font_index:
                        warnings.append(
                            "Title cards render font face 0; style font_index applies to "
                            "captions and coverage only"
                        )
                    if not chosen["ok"] and request.require_coverage:
                        missing = chosen["coverage"].get("remaining_missing") or chosen[
                            "coverage"
                        ].get("missing", [])
                        raise ValueError(
                            f"Font coverage is incomplete for {obj['label']!r}: "
                            + ", ".join(item["codepoint"] for item in missing)
                        )
                    if chosen["fallback_used"]:
                        hints.append(
                            {
                                "action": "font_fallback",
                                "from": style.font_file or line.get("font_file"),
                                "to": chosen["font_file"],
                            }
                        )
                    _propose_card_line_fields(
                        card_plans,
                        proposed,
                        pending_drafts,
                        obj,
                        line_index,
                        {
                            "size": style.size,
                            "color": style.color,
                            "weight": style.weight,
                            "align": style.align,
                            "leading": style.leading,
                            "font_file": chosen["font_file"],
                        },
                    )
                    if card_plan["mode"] == "create":
                        _propose(
                            proposed,
                            f"sequences/{seq.id}/tracks/{obj['track']}/clips/"
                            f"{obj['clip']}/asset",
                            card_plan["asset"],
                        )
        for asset_id in sorted(pending_drafts):
            draft = pending_drafts[asset_id]
            if not any(
                plan["asset"] == asset_id and plan["mode"] == "create"
                for plan in card_plans.values()
            ):
                continue
            _propose(proposed, f"assets/{asset_id}", draft)
        if card_asset_map:
            metadata_extra["asset_map"] = card_asset_map
        if target_cues:
            style_name, existing_style, creates_new = _caption_style_name(
                seq, style, target_cue_keys, old_paths
            )
            existing_styles = {item.name: item for item in seq.styles}
            for obj in target_cues:
                cue = _cue_for_object(seq, obj)
                base_style = existing_style or existing_styles.get(style.name)
                primary = (
                    style.font_file
                    if style.font_file is not None
                    else (base_style.font_file if base_style is not None else None)
                )
                chosen = choose_font_for_text(
                    root_path,
                    cue.text,
                    primary,
                    font_index=style.font_index,
                    fallback_fonts=request.fallback_fonts,
                    materialize=materialize,
                )
                warnings.extend(chosen["warnings"])
                coverage_rows.append(
                    {
                        "target": obj["id"],
                        "cue": obj["cue_key"],
                        "text": cue.text,
                        "font_file": chosen["font_file"],
                        "coverage": chosen["coverage"],
                        "fallback_used": chosen["fallback_used"],
                        "ok": chosen["ok"],
                    }
                )
                if not chosen["ok"] and request.require_coverage:
                    missing = chosen["coverage"].get("remaining_missing") or chosen[
                        "coverage"
                    ].get("missing", [])
                    raise ValueError(
                        f"Font coverage is incomplete for {obj['label']!r}: "
                        + ", ".join(item["codepoint"] for item in missing)
                    )
                if chosen["fallback_used"]:
                    hints.append(
                        {
                            "action": "font_fallback",
                            "from": primary,
                            "to": chosen["font_file"],
                        }
                    )
                desired = _caption_style_record(
                    seq,
                    style_name,
                    style,
                    existing_style,
                    chosen["font_file"],
                    style.font_index,
                )
                _propose_style_record(
                    proposed,
                    old_paths,
                    seq,
                    style_name,
                    existing_styles,
                    desired,
                    OWNED_STYLE_FIELDS,
                )
                _propose(
                    proposed,
                    f"sequences/{seq.id}/cues/{obj['cue_key']}/style",
                    style_name,
                )
            metadata_extra["style"] = style.model_dump(mode="json")
            metadata_extra["style_names"] = [style_name]
            metadata_extra["creates_style"] = creates_new

    elif request.action == "replace_text":
        if request.style is not None or request.style_ref is not None:
            raise ValueError("replace_text does not accept style; apply style separately")
        if request.svg is not None or request.svg_markup is not None:
            raise ValueError("replace_text does not accept SVG artwork")
        new_text = request.text if request.text is not None else ""
        if not new_text:
            raise ValueError("replace_text requires non-empty text")
        card_plans, card_asset_map = _card_asset_plan(
            project, seq, targets, old, old_paths, instance
        )
        pending_drafts = {}
        for obj in targets:
            if obj["kind"] == "card":
                line_indexes = _line_indexes(obj, request, request.target.get("line"))
                card_plan = card_plans[(obj["track"], obj["clip"])]
                for line_index in line_indexes:
                    line = _card_line_current(
                        project, card_plan["source_asset"], line_index
                    )
                    primary = (
                        request.font_file
                        if request.font_file is not None
                        else line.get("font_file")
                    )
                    chosen = choose_font_for_text(
                        root_path,
                        new_text,
                        primary,
                        font_index=0,
                        fallback_fonts=request.fallback_fonts,
                        materialize=materialize,
                    )
                    warnings.extend(chosen["warnings"])
                    coverage_rows.append(
                        {
                            "target": obj["id"],
                            "line": line_index,
                            "text": new_text,
                            "font_file": chosen["font_file"],
                            "coverage": chosen["coverage"],
                            "fallback_used": chosen["fallback_used"],
                            "ok": chosen["ok"],
                        }
                    )
                    if not chosen["ok"] and request.require_coverage:
                        missing = chosen["coverage"].get("remaining_missing") or chosen[
                            "coverage"
                        ].get("missing", [])
                        raise ValueError(
                            f"Font coverage is incomplete for {obj['label']!r}: "
                            + ", ".join(item["codepoint"] for item in missing)
                        )
                    if chosen["fallback_used"]:
                        hints.append(
                            {
                                "action": "font_fallback",
                                "from": primary,
                                "to": chosen["font_file"],
                            }
                        )
                    _propose_card_line_fields(
                        card_plans,
                        proposed,
                        pending_drafts,
                        obj,
                        line_index,
                        {"text": new_text, "font_file": chosen["font_file"]},
                    )
                    if card_plan["mode"] == "create":
                        _propose(
                            proposed,
                            f"sequences/{seq.id}/tracks/{obj['track']}/clips/"
                            f"{obj['clip']}/asset",
                            card_plan["asset"],
                        )
                    if request.font_file is not None or chosen["fallback_used"]:
                        metadata_extra.setdefault("font_references", []).append(
                            _font_reference(root_path, chosen["font_file"], chosen["coverage"].get("font"))
                        )
            else:
                if request.font_index and request.font_file is None:
                    raise ValueError("font_index requires font_file for captions")
                cue = _cue_for_object(seq, obj)
                if cue.emphasis:
                    longest = max(part.end for part in cue.emphasis)
                    if len(new_text) < longest:
                        raise ValueError(
                            "Replacement caption text is shorter than an emphasized run; "
                            "adjust emphasis first"
                        )
                existing_style = next(
                    item for item in seq.styles if item.name == cue.style
                )
                primary = (
                    request.font_file
                    if request.font_file is not None
                    else existing_style.font_file
                )
                font_index = (
                    request.font_index
                    if request.font_file is not None
                    else existing_style.font_index
                )
                chosen = choose_font_for_text(
                    root_path,
                    new_text,
                    primary,
                    font_index=font_index,
                    fallback_fonts=request.fallback_fonts,
                    materialize=materialize,
                )
                warnings.extend(chosen["warnings"])
                coverage_rows.append(
                    {
                        "target": obj["id"],
                        "cue": obj["cue_key"],
                        "text": new_text,
                        "font_file": chosen["font_file"],
                        "coverage": chosen["coverage"],
                        "fallback_used": chosen["fallback_used"],
                        "ok": chosen["ok"],
                    }
                )
                if not chosen["ok"] and request.require_coverage:
                    missing = chosen["coverage"].get("remaining_missing") or chosen[
                        "coverage"
                    ].get("missing", [])
                    raise ValueError(
                        f"Font coverage is incomplete for {obj['label']!r}: "
                        + ", ".join(item["codepoint"] for item in missing)
                    )
                if chosen["fallback_used"]:
                    hints.append(
                        {
                            "action": "font_fallback",
                            "from": primary,
                            "to": chosen["font_file"],
                        }
                    )
                _propose(
                    proposed, f"sequences/{seq.id}/cues/{obj['cue_key']}/text", new_text
                )
                font_changed = (
                    request.font_file is not None
                    or chosen["fallback_used"]
                    or chosen["font_file"] != existing_style.font_file
                    or (request.font_file is not None and font_index != existing_style.font_index)
                )
                if font_changed:
                    existing_styles = {item.name: item for item in seq.styles}
                    target_cue_keys = [item["cue_key"] for item in targets if item["kind"] == "caption"]
                    style_name, style_record, creates_new = _caption_style_name(
                        seq,
                        _title_style_from_caption(seq, existing_style),
                        target_cue_keys,
                        old_paths,
                    )
                    desired_data = (style_record or existing_style).model_dump(mode="json")
                    desired_data.update(
                        {"font_file": chosen["font_file"], "font_index": font_index}
                    )
                    if style_name != existing_style.name and style_record is None:
                        desired_data["name"] = style_name
                    desired = Style.model_validate(desired_data)
                    _propose_style_record(
                        proposed,
                        old_paths,
                        seq,
                        style_name,
                        existing_styles,
                        desired,
                        ("font_file", "font_index"),
                    )
                    if style_name != existing_style.name:
                        _propose(
                            proposed,
                            f"sequences/{seq.id}/cues/{obj['cue_key']}/style",
                            style_name,
                        )
                    metadata_extra.setdefault("font_references", []).append(
                        _font_reference(root_path, chosen["font_file"], chosen["coverage"].get("font"))
                    )
        for asset_id in sorted(pending_drafts):
            _propose(proposed, f"assets/{asset_id}", pending_drafts[asset_id])
        if card_asset_map:
            metadata_extra["asset_map"] = card_asset_map

    elif request.action == "replace_art":
        if request.text is not None or request.style is not None or request.style_ref:
            raise ValueError("replace_art edits SVG artwork only")
        markup, raw, source_info = _svg_source_info(
            root_path, request.svg, request.svg_markup
        )
        base_width = request.width or seq.width
        base_height = request.height or seq.height
        raster = rasterize_svg(
            root_path,
            markup,
            base_width,
            base_height,
            scale=request.scale,
        )
        png_bytes = Path(raster["cache_file"]).read_bytes()
        png_sha = raster["png_sha256"]
        master = _preserve_svg_master(root_path, source_info, raw, materialize=materialize)
        rel_png = _materialize_png(root_path, png_bytes, png_sha, materialize=materialize)
        out_w, out_h = raster["width"], raster["height"]
        old_asset_map = (old.get("metadata", {}).get("asset_map") if old else {}) or {}
        groups: dict[str, list[dict[str, Any]]] = {}
        for obj in targets:
            groups.setdefault(obj["asset"], []).append(obj)
        asset_map_update = dict(old_asset_map)
        for original_asset_id, group in groups.items():
            old_entry = None
            for obj in group:
                entry = old_asset_map.get(obj["clip"])
                if entry is not None:
                    old_entry = entry
                    break
            existing_asset = next(
                (a for a in project.assets if a.id == original_asset_id), None
            )
            if existing_asset is None:
                raise ValueError(
                    f"Typography target asset no longer exists: {original_asset_id}"
                )
            if old_entry is not None:
                target_asset_id = old_entry["asset"]
                mode = old_entry["mode"]
            else:
                target_clips = {obj["clip"] for obj in group}
                refs = _asset_references(project, original_asset_id)
                outside = [ref for ref in refs if ref["clip"] not in target_clips]
                in_place = (
                    existing_asset.kind == "image"
                    and (request.scope == "asset" or not outside)
                    and not (
                        request.asset_id is not None
                        and request.asset_id != original_asset_id
                    )
                )
                if in_place:
                    mode = "update"
                    target_asset_id = original_asset_id
                else:
                    mode = "create"
                    if request.asset_id is not None:
                        target_asset_id = request.asset_id
                        if target_asset_id != original_asset_id and any(
                            a.id == target_asset_id for a in project.assets
                        ) and not (old and target_asset_id in old_paths):
                            raise ValueError(
                                f"Asset ID already exists: {target_asset_id}"
                            )
                    else:
                        suffix = hashlib.sha256(
                            f"{instance}:{original_asset_id}".encode()
                        ).hexdigest()[:6]
                        target_asset_id = f"{original_asset_id}-art-{suffix}"
                        existing_ids = {a.id for a in project.assets}
                        counter = 2
                        while target_asset_id in existing_ids and not (
                            old and f"assets/{target_asset_id}" in old_paths
                        ):
                            target_asset_id = (
                                f"{original_asset_id}-art-{suffix}-{counter}"
                            )
                            counter += 1
            existing_target_asset = next(
                (a for a in project.assets if a.id == target_asset_id), None
            )
            if existing_target_asset is not None and mode == "update":
                if existing_target_asset.kind != "image":
                    raise ValueError("In-place art update requires an image asset")
                asset_data = existing_target_asset.model_dump(mode="json")
                asset_data["path"] = rel_png
                asset_data["info"] = {
                    **asset_data.get("info", {}),
                    "width": out_w,
                    "height": out_h,
                    "fingerprint": png_sha,
                    "alpha": True,
                }
                asset_data["streams"] = ["video"]
            else:
                tags = list(existing_target_asset.tags) if existing_target_asset else ["typography"]
                asset_data = {
                    "id": target_asset_id,
                    "kind": "image",
                    "path": rel_png,
                    "info": {
                        "width": out_w,
                        "height": out_h,
                        "fingerprint": png_sha,
                        "alpha": True,
                    },
                    "tags": tags,
                    "streams": ["video"],
                }
                if existing_target_asset is not None and mode == "create":
                    preserve = existing_target_asset.model_dump(mode="json")
                    preserve.update(asset_data)
                    asset_data = preserve
            asset = Asset.model_validate(asset_data)
            asset_data = asset.model_dump(mode="json")
            asset_path = f"assets/{target_asset_id}"
            if mode == "update" and asset_path not in old_paths:
                for field, value in (
                    ("path", asset.path),
                    ("info/width", asset.info.width),
                    ("info/height", asset.info.height),
                    ("info/fingerprint", asset.info.fingerprint),
                    ("info/alpha", asset.info.alpha),
                ):
                    _propose(proposed, f"{asset_path}/{field}", value)
            else:
                _propose(proposed, asset_path, asset_data)
            card_text = []
            font_refs = []
            for obj in group:
                if obj["kind"] == "card":
                    if obj["text"]:
                        card_text.append(obj["text"])
                    for ref in obj.get("font_references") or []:
                        reference = _font_reference(root_path, ref)
                        if reference is not None:
                            font_refs.append(reference)
                else:
                    previous_entry = state["assets"].get(obj["asset"], {}) if isinstance(state["assets"], dict) else {}
                    if not card_text and isinstance(previous_entry, dict):
                        if previous_entry.get("source_text"):
                            card_text.append(previous_entry["source_text"])
                        if previous_entry.get("label") and not font_refs:
                            font_refs.extend(
                                previous_entry.get("font_references", [])
                            )
                _propose(
                    proposed,
                    f"sequences/{seq.id}/tracks/{obj['track']}/clips/{obj['clip']}/asset",
                    target_asset_id,
                )
                asset_map_update[obj["clip"]] = {
                    "original_asset": old_entry["original_asset"]
                    if old_entry
                    else original_asset_id,
                    "asset": target_asset_id,
                    "mode": mode,
                    "master": master,
                    "png": rel_png,
                }
            source_text = "\n".join(dict.fromkeys(card_text))
            label = request.label or (
                source_text.splitlines()[0] if source_text else target_asset_id
            )
            asset_entry_updates[target_asset_id] = {
                "kind": "typography_asset",
                "asset": target_asset_id,
                "label": label,
                "source_text": source_text,
                "master": master,
                "png": {
                    "path": rel_png,
                    "sha256": png_sha,
                    "width": out_w,
                    "height": out_h,
                    "cache_key": raster["cache_key"],
                    "cache_hit": raster["cache_hit"],
                },
                "font_references": [
                    ref for ref in font_refs if isinstance(ref, dict) and ref.get("path")
                ],
                "requirements": raster["requirements"],
                "rasterizer": raster["rasterizer"],
                "original_asset": old_entry["original_asset"]
                if old_entry
                else original_asset_id,
                "instance": instance,
            }
        metadata_extra["asset_map"] = asset_map_update
        metadata_extra["svg"] = {
            "source": raster["source"],
            "master": master,
            "scale": raster["scale"],
            "width": out_w,
            "height": out_h,
            "requirements": raster["requirements"],
            "cache_key": raster["cache_key"],
            "cache_hit": raster["cache_hit"],
            "png_sha256": png_sha,
            "png_path": rel_png,
        }
        metadata_extra["raster"] = raster
        warnings.extend(raster["warnings"])

    elif request.action == "move":
        if (
            request.text is not None
            or request.style is not None
            or request.style_ref is not None
            or request.svg is not None
            or request.svg_markup is not None
        ):
            raise ValueError("move edits picture position only")
        base_positions = (old.get("metadata", {}).get("base_positions") if old else {}) or {}
        base_update = dict(base_positions)
        for obj in targets:
            clip = _clip_for_object(seq, obj)
            base = base_positions.get(clip.id) or {
                "x": clip.picture.x,
                "y": clip.picture.y,
            }
            base_update.setdefault(clip.id, dict(base))
            new_x = request.x if request.x is not None else base["x"] + request.dx
            new_y = request.y if request.y is not None else base["y"] + request.dy
            if not (0 <= new_x <= 1 and 0 <= new_y <= 1):
                raise ValueError("move result falls outside the normalized canvas")
            prefix = f"sequences/{seq.id}/tracks/{obj['track']}/clips/{obj['clip']}/picture"
            _propose(proposed, f"{prefix}/x", round(new_x, 9))
            _propose(proposed, f"{prefix}/y", round(new_y, 9))
        metadata_extra["base_positions"] = base_update

    reset_patterns = _expand_type_reset(reset)
    merged, reconciled = _apply_proposed_document(
        project, proposed, old_fields, reset_patterns
    )
    operations = _operations_for_diff(project, merged) if merged != project else []
    if operations:
        applied = apply_edit(project, *operations, root=root_path)
        if applied.model_dump(exclude={"revision"}) != merged.model_dump(
            exclude={"revision"}
        ):
            raise ValueError(
                "Typography proposal could not be represented as one atomic operation batch"
            )
    current_doc = project.model_dump(mode="json")
    changes = []
    for path, value in reconciled["final"].items():
        exists, before = _doc_get(current_doc, path)
        if not exists or before != value:
            changes.append(
                {
                    "path": path,
                    "before": before if exists else None,
                    "after": value,
                }
            )
    affected_spans = [_obj_span_range(obj).model_dump() for obj in targets]
    start = min(item["start"] for item in affected_spans)
    end = max(item["end"] for item in affected_spans)
    target_rows = [
        {
            "id": obj["id"],
            "label": obj["label"],
            "kind": obj["kind"],
            "classification": obj["classification"],
            "clip": obj.get("clip"),
            "track": obj.get("track"),
            "cue": obj.get("cue_key"),
            "asset": obj.get("asset"),
            "span": obj["span"],
            "source": obj.get("source"),
            "bbox": obj.get("bbox"),
            "text": obj.get("text", ""),
        }
        for obj in targets
    ]
    hints.extend(
        [
            {
                "action": "preview_typography",
                "target": targets[0]["id"],
                "aspects": ["16:9", "9:16", "1:1"],
                "optional": True,
            },
            {
                "action": "inspect",
                "kind": "sheet",
                "window": {"start": start, "end": end},
                "optional": True,
            },
        ]
    )
    report = {
        "kind": "typography",
        "revision": project.revision,
        "instance": instance,
        "action": request.action,
        "label": request.label or f"{request.action} {targets[0]['label']}",
        "sequence": seq.id,
        "targets": target_rows,
        "operations": [op.model_dump(mode="json") for op in operations],
        "proposed_changes": changes,
        "generated_paths": sorted(reconciled["final"].keys()),
        "manual_overrides": reconciled["overrides"],
        "reset": reconciled["reset"],
        "affected": [{"start": start, "end": end, "frames": end - start}],
        "glyph_coverage": coverage_rows,
        "warnings": warnings,
        "hints": hints,
        "changed": bool(operations),
        "projected_revision": project.revision + (1 if operations else 0),
        "confidence": 0.92 if not warnings else 0.8,
        "provenance": {
            "module": "typography",
            "method": "editable-typography-records",
            "base_revision": project.revision,
            "svg_engine": ENGINE,
        },
        **metadata_extra,
    }
    sidecar = {
        "kind": "typography",
        "component": "editorial.typography",
        "version": "1.0.0",
        "action": request.action,
        "label": report["label"],
        "sequence": seq.id,
        "targets": target_rows,
        "fields": reconciled["fields"],
        "overrides": reconciled["overrides"],
        "affected": report["affected"],
        "metadata": {
            "instance": instance,
            "request": request.model_dump(mode="json"),
            "target_keys": target_keys,
            "updated_revision": merged.revision,
            **{
                key: metadata_extra[key]
                for key in (
                    "style",
                    "style_names",
                    "asset_map",
                    "base_positions",
                    "font_references",
                )
                if key in metadata_extra
            },
        },
        "updated_revision": merged.revision,
    }
    return report, operations, {
        "sidecar": sidecar,
        "merged": merged,
        "asset_entries": asset_entry_updates,
    }


def _clip_for_object(seq: Sequence, obj: dict[str, Any]) -> Clip:
    if not obj.get("clip"):
        raise ValueError("Caption objects are not clips")
    for track in seq.tracks:
        for clip in track.clips:
            if clip.id == obj["clip"]:
                return clip
    raise ValueError(f"Unknown clip: {obj['clip']}")


def _cue_for_object(seq: Sequence, obj: dict[str, Any]) -> Cue:
    for index, cue in enumerate(seq.cues):
        key = cue.id if cue.id is not None else f"@{index}"
        if key == obj["cue_key"]:
            return cue
    raise ValueError(f"Unknown caption cue: {obj['cue_key']}")


def _alignment_name(alignment: int) -> str:
    column = (alignment - 1) % 3
    return {0: "left", 1: "center", 2: "right"}[column]


def _title_style_from_caption(seq: Sequence, style: Style) -> TitleStyle:
    side = max(1, min(seq.width, seq.height))
    return TitleStyle.model_validate(
        {
            "name": style.name,
            "font": style.font,
            "font_file": style.font_file,
            "font_index": style.font_index,
            "size": min(1.0, max(0.001, style.size / side)),
            "color": style.color,
            "weight": "bold"
            if style.bold or (style.weight is not None and style.weight >= 600)
            else "regular",
            "align": _alignment_name(style.alignment),
            "leading": 1.2,
            "outline": min(0.2, max(0.0, style.outline / side)),
            "outline_color": style.outline_color,
            "shadow": min(0.2, max(0.0, style.shadow / side)),
            "shadow_color": style.shadow_color,
        }
    )


def plan_typography(
    project: Project, root: Path | str, request: TypographyRequest | dict[str, Any]
) -> dict[str, Any]:
    """Return a read-only typography edit proposal with operations and hints."""
    validated = (
        request
        if isinstance(request, TypographyRequest)
        else TypographyRequest.model_validate(request)
    )
    report, _, _ = _build_typography(project, root, validated, materialize=False)
    return {**report, "dry_run": True, "applied": False}


def apply_typography(
    store: Store,
    request: TypographyRequest | dict[str, Any],
    *,
    expected: int | None = None,
    dry_run: bool = False,
    reset: str | tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Apply a typography edit in one Store revision preserving manual overrides."""
    validated = (
        request
        if isinstance(request, TypographyRequest)
        else TypographyRequest.model_validate(request)
    )
    project = store.load()
    if expected is not None and project.revision != expected:
        raise ConflictError(f"Expected revision {expected}, found {project.revision}")
    root = store.path.parent
    report, operations, internal = _build_typography(
        project, root, validated, reset=reset, materialize=not dry_run
    )
    if dry_run:
        return {
            **report,
            "dry_run": True,
            "applied": False,
            "revision": project.revision,
            "projected_revision": project.revision + (1 if operations else 0),
        }
    new_project = store.commit(*operations, expected=expected) if operations else project
    state = _typography_state(root)
    stamp = new_project.revision
    internal["sidecar"]["updated_revision"] = stamp
    internal["sidecar"]["metadata"]["updated_revision"] = stamp
    state["instances"][report["instance"]] = internal["sidecar"]
    for asset_id, entry in internal["asset_entries"].items():
        entry = dict(entry)
        entry["updated_revision"] = stamp
        state["assets"][asset_id] = entry
    save_editorial_state(root, "typography.json", state)
    return {
        **report,
        "revision": new_project.revision,
        "previous_revision": project.revision,
        "projected_revision": new_project.revision,
        "dry_run": False,
        "applied": bool(operations),
        "changed": bool(operations),
        "undo_available": new_project.revision != project.revision,
    }


# ---------------------------------------------------------------------------
# Multi-aspect previews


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
