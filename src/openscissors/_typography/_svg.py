"""SVG preprocessing, requirement inspection, and rasterization."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import math
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

from PIL import Image

from ..colors import rgba
from ..moments import (
    atomic_write_bytes,
    normalize_region,
)
from ..scene.raster import render_svg_content
from ..scene.schema import Box, SvgLayer
from ._models import ENGINE, SVG_EFFECT_ELEMENTS, SVG_METADATA_TAGS, SVG_SUPPORTED_TAGS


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

