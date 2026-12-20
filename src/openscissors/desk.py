"""Loopback-only browser review desk built on the live preview server.

The desk exposes a self-contained browser UI (``desk.html``), timeline and
selection resolution, waveform and filmstrip endpoints, local annotations
with explicit sharing, candidate edit previews that apply through the shared
edit engine and Store, and durable handoff records. Every endpoint binds to a
loopback address only and reuses the live server's host, query and body
guards.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import sys
import wave
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import numpy as np
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from PIL import Image

from . import edit, inspection
from .live import (
    LiveError,
    LiveServer,
    LiveSession,
    _copy,
    _etag_matches,
    _json_range,
    _LiveHandler,
    _query_int,
    _require_query,
    _sha256_text,
)
from .media import render as render_media
from .store import ConflictError, Store
from .timing import FrameRange

DESK_PROTOCOL = "openscissors.desk/1"
DESK_STATE_FORMAT = "openscissors.desk.state/1"
DESK_TIMELINE_FORMAT = "openscissors.desk.timeline/1"
DESK_SELECTION_FORMAT = "openscissors.desk.selection/1"
DESK_WAVEFORM_FORMAT = "openscissors.desk.waveform/1"
DESK_FILMSTRIP_FORMAT = "openscissors.desk.filmstrip/1"
DESK_ANNOTATION_FORMAT = "openscissors.desk.annotation/1"
DESK_ANNOTATIONS_FORMAT = "openscissors.desk.annotations/1"
DESK_REFERENCE_FORMAT = "openscissors.desk.reference/1"
DESK_CANDIDATE_FORMAT = "openscissors.desk.candidate/1"
DESK_CANDIDATES_FORMAT = "openscissors.desk.candidates/1"
DESK_HANDOFF_FORMAT = "openscissors.desk.handoff/1"
DESK_HANDOFFS_FORMAT = "openscissors.desk.handoffs/1"
DESK_COORDINATES_FORMAT = "openscissors.desk.coordinates/1"
DESK_SCENES_FORMAT = "openscissors.desk.scenes/1"
DESK_CONTROLS_FORMAT = "openscissors.desk.controls/1"
DESK_CONTROLS_PATCH_FORMAT = "openscissors.desk.controls.patch/1"

DESK_CSP = (
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'"
)

MAX_ANNOTATIONS = 1000
MAX_CANDIDATES = 200
MAX_HANDOFFS = 500
MAX_COMMENT = 4000
SPACES = ("canvas_norm", "canvas_px", "source_norm", "source_px")
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HANDOFF_ID = re.compile(r"^handoff-(\d+)$")
DESK_HTML_PATH = Path(__file__).with_name("desk.html")


# ---------------------------------------------------------------------------
# Coordinate transforms
# ---------------------------------------------------------------------------


def _finite(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


def _positive_int(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _as_size(size, label: str) -> tuple[int, int]:
    if not isinstance(size, (tuple, list)) or len(size) != 2:
        raise ValueError(f"{label} must be a (width, height) pair")
    return _positive_int(size[0], f"{label} width"), _positive_int(
        size[1], f"{label} height"
    )


def _rect_values(rect, label: str) -> dict:
    if not isinstance(rect, dict):
        raise ValueError(f"{label} must be an object")
    required = ("x", "y", "width", "height")
    missing = [name for name in required if name not in rect]
    if missing:
        raise ValueError(f"{label} is missing: " + ", ".join(missing))
    extra = sorted(set(rect) - set(required))
    if extra:
        raise ValueError(f"{label} has unknown field(s): " + ", ".join(extra))
    x = _finite(rect["x"], f"{label}.x")
    y = _finite(rect["y"], f"{label}.y")
    width = _finite(rect["width"], f"{label}.width")
    height = _finite(rect["height"], f"{label}.height")
    if width <= 0 or height <= 0:
        raise ValueError(f"{label} must have positive width and height")
    return {"x": x, "y": y, "width": width, "height": height}


def _normalized_rect(rect, label: str = "geometry") -> dict:
    values = _rect_values(rect, label)
    eps = 1e-9
    x, y, width, height = (
        values["x"],
        values["y"],
        values["width"],
        values["height"],
    )
    if x < -eps or y < -eps or x + width > 1 + eps or y + height > 1 + eps:
        raise ValueError(f"{label} must lie inside normalized bounds [0, 1]")
    x0 = 0.0 if x < 0 else x
    y0 = 0.0 if y < 0 else y
    x1 = 1.0 if x + width > 1 else x + width
    y1 = 1.0 if y + height > 1 else y + height
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        raise ValueError(f"{label} must have positive area")
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def _pixel_rect(rect, width: int, height: int, label: str = "rect") -> dict:
    values = _rect_values(rect, label)
    eps = 1e-6 * max(width, height) + 1e-9
    x, y, w, h = values["x"], values["y"], values["width"], values["height"]
    if x < -eps or y < -eps or x + w > width + eps or y + h > height + eps:
        raise ValueError(
            f"{label} must lie inside pixel bounds [0, {width}] x [0, {height}]"
        )
    x0 = 0.0 if x < 0 else x
    y0 = 0.0 if y < 0 else y
    x1 = float(width) if x + w > width else x + w
    y1 = float(height) if y + h > height else y + h
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        raise ValueError(f"{label} must have positive area")
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def pixel_to_normalized(rect, width: int, height: int) -> dict:
    """Convert a rectangle in pixels on a width x height frame to [0, 1]."""
    w = _positive_int(width, "width")
    h = _positive_int(height, "height")
    values = _pixel_rect(rect, w, h)
    return {
        "x": values["x"] / w,
        "y": values["y"] / h,
        "width": values["width"] / w,
        "height": values["height"] / h,
    }


def normalized_to_pixel(rect, width: int, height: int) -> dict:
    """Convert a normalized rectangle to pixels on a width x height frame."""
    w = _positive_int(width, "width")
    h = _positive_int(height, "height")
    values = _normalized_rect(rect)
    return {
        "x": values["x"] * w,
        "y": values["y"] * h,
        "width": values["width"] * w,
        "height": values["height"] * h,
    }


def proxy_scale(rect, from_size, to_size) -> dict:
    """Rescale a pixel rectangle from one proxy frame size to another."""
    from_w, from_h = _as_size(from_size, "from_size")
    to_w, to_h = _as_size(to_size, "to_size")
    normalized = pixel_to_normalized(rect, from_w, from_h)
    return normalized_to_pixel(normalized, to_w, to_h)


def _crop_tuple(crop) -> tuple[float, float, float, float]:
    if crop is None:
        return (0.0, 0.0, 1.0, 1.0)
    if not isinstance(crop, (tuple, list)) or len(crop) != 4:
        raise ValueError("crop must have four normalized edges")
    left, top, right, bottom = (
        _finite(value, f"crop[{index}]") for index, value in enumerate(crop)
    )
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError(
            "crop edges must satisfy 0 <= left < right <= 1 and 0 <= top < bottom <= 1"
        )
    return (left, top, right, bottom)


def _point_pair(value, label: str) -> tuple[float, float]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError(f"{label} must be an (x, y) pair")
    return _finite(value[0], f"{label} x"), _finite(value[1], f"{label} y")


def _fit_scales(canvas_size, source_size, crop, fit: str) -> tuple[float, float]:
    cw, ch = canvas_size
    sw, sh = source_size
    left, top, right, bottom = crop
    frame_w = sw * (right - left)
    frame_h = sh * (bottom - top)
    scale_x = cw / frame_w
    scale_y = ch / frame_h
    if fit == "contain":
        value = min(scale_x, scale_y)
        return value, value
    if fit == "cover":
        value = max(scale_x, scale_y)
        return value, value
    if fit == "stretch":
        return scale_x, scale_y
    raise ValueError("fit must be contain, cover or stretch")


def _forward_picture(
    point,
    canvas_size,
    source_size,
    crop,
    rotation: float,
    scale: float,
    fit: str,
    position,
):
    """Mirror composite.layer's affine placement (source_norm -> canvas_norm)."""
    cw, ch = canvas_size
    sw, sh = source_size
    left, top, right, bottom = crop
    center_x = (left + right) * 0.5
    center_y = (top + bottom) * 0.5
    u = (point[0] - center_x) * sw
    v = (point[1] - center_y) * sh
    scale_x, scale_y = _fit_scales(canvas_size, source_size, crop, fit)
    theta = math.radians(rotation)
    alpha = scale * math.cos(theta)
    beta = scale * math.sin(theta)
    m00 = alpha * scale_x
    m01 = beta * scale_y
    m10 = -beta * scale_x
    m11 = alpha * scale_y
    dx = m00 * u + m01 * v
    dy = m10 * u + m11 * v
    canvas_x = cw * position[0] + dx
    canvas_y = ch * position[1] + dy
    return canvas_x / cw, canvas_y / ch


def _inverse_picture(
    point,
    canvas_size,
    source_size,
    crop,
    rotation: float,
    scale: float,
    fit: str,
    position,
):
    cw, ch = canvas_size
    sw, sh = source_size
    left, top, right, bottom = crop
    center_x = (left + right) * 0.5
    center_y = (top + bottom) * 0.5
    scale_x, scale_y = _fit_scales(canvas_size, source_size, crop, fit)
    theta = math.radians(rotation)
    alpha = scale * math.cos(theta)
    beta = scale * math.sin(theta)
    m00 = alpha * scale_x
    m01 = beta * scale_y
    m10 = -beta * scale_x
    m11 = alpha * scale_y
    det = m00 * m11 - m01 * m10
    if abs(det) < 1e-12:
        raise ValueError("Coordinate transform is degenerate")
    canvas_x = point[0] * cw - cw * position[0]
    canvas_y = point[1] * ch - ch * position[1]
    u = (m11 * canvas_x - m01 * canvas_y) / det
    v = (-m10 * canvas_x + m00 * canvas_y) / det
    return center_x + u / sw, center_y + v / sh


def reframe_window(source_size, canvas_size, *, center=(0.5, 0.5)) -> dict:
    """Largest source-normalized window that matches the canvas aspect ratio.

    This is the vertical (or horizontal) reframing window: mapping it onto the
    full canvas preserves the picture without stretching.
    """
    sw, sh = _as_size(source_size, "source_size")
    cw, ch = _as_size(canvas_size, "canvas_size")
    center_x, center_y = _point_pair(center, "center")
    source_aspect = sw / sh
    canvas_aspect = cw / ch
    if canvas_aspect >= source_aspect:
        width = 1.0
        height = source_aspect / canvas_aspect
    else:
        width = canvas_aspect / source_aspect
        height = 1.0
    x = min(max(center_x - width / 2, 0.0), 1.0 - width)
    y = min(max(center_y - height / 2, 0.0), 1.0 - height)
    return {"x": x, "y": y, "width": width, "height": height}


def _validate_space(space, label: str) -> str:
    if not isinstance(space, str) or space not in SPACES:
        raise ValueError(f"{label} must be one of: " + ", ".join(SPACES))
    return space


def _validate_transform(
    canvas_size,
    source_size,
    crop,
    rotation,
    scale,
    fit,
    position,
    reframe,
    *,
    needs_source: bool,
):
    canvas = _as_size(canvas_size, "canvas_size")
    source = _as_size(source_size, "source_size") if source_size is not None else None
    if needs_source and source is None:
        raise ValueError("source_size is required for source coordinates")
    crop_value = _crop_tuple(crop)
    rotation_value = _finite(rotation, "rotation")
    scale_value = _finite(scale, "scale")
    if scale_value <= 0:
        raise ValueError("scale must be positive")
    if fit not in ("contain", "cover", "stretch"):
        raise ValueError("fit must be contain, cover or stretch")
    position_value = _point_pair(position, "position")
    if reframe is not None:
        reframe_value = _normalized_rect(reframe, "reframe")
        if (
            crop_value != (0.0, 0.0, 1.0, 1.0)
            or abs(rotation_value) > 1e-12
            or abs(scale_value - 1.0) > 1e-12
            or fit != "contain"
            or abs(position_value[0] - 0.5) > 1e-12
            or abs(position_value[1] - 0.5) > 1e-12
        ):
            raise ValueError(
                "reframe cannot be combined with crop, rotation, scale, fit or position"
            )
    else:
        reframe_value = None
    return (
        canvas,
        source,
        crop_value,
        rotation_value,
        scale_value,
        fit,
        position_value,
        reframe_value,
    )


def map_point(
    point,
    *,
    from_space: str,
    to_space: str,
    canvas_size,
    source_size=None,
    crop=(0, 0, 1, 1),
    rotation: float = 0.0,
    scale: float = 1.0,
    fit: str = "contain",
    position=(0.5, 0.5),
    reframe=None,
) -> list[float]:
    """Map one point between canvas/source spaces preserving Picture placement.

    Spaces are ``canvas_norm``, ``canvas_px``, ``source_norm`` and
    ``source_px``. Normalized spaces use a top-left origin with x right and y
    down. ``rotation`` follows ``Picture.rotation`` (OpenCV's positive angle).
    ``reframe`` maps a normalized source window onto the full canvas and cannot
    be combined with crop, rotation, scale, fit or position overrides.
    """
    x, y = _point_pair(point, "point")
    _validate_space(from_space, "from_space")
    _validate_space(to_space, "to_space")
    needs_source = from_space.startswith("source") or to_space.startswith("source")
    (
        canvas,
        source,
        crop_value,
        rotation_value,
        scale_value,
        fit,
        position_value,
        reframe_value,
    ) = _validate_transform(
        canvas_size,
        source_size,
        crop,
        rotation,
        scale,
        fit,
        position,
        reframe,
        needs_source=needs_source,
    )
    cw, ch = canvas
    sw, sh = source if source is not None else (None, None)
    # First express the point in a normalized source or canvas space.
    if from_space == "canvas_px":
        x, y = x / cw, y / ch
        origin = "canvas_norm"
    elif from_space == "source_px":
        x, y = x / sw, y / sh
        origin = "source_norm"
    else:
        origin = from_space
    target_is_source = to_space.startswith("source")
    if origin == "canvas_norm" and target_is_source:
        if reframe_value is not None:
            x, y = (
                reframe_value["x"] + x * reframe_value["width"],
                reframe_value["y"] + y * reframe_value["height"],
            )
        else:
            x, y = _inverse_picture(
                (x, y),
                canvas,
                source,
                crop_value,
                rotation_value,
                scale_value,
                fit,
                position_value,
            )
    elif origin == "source_norm" and not target_is_source:
        if reframe_value is not None:
            x, y = (
                (x - reframe_value["x"]) / reframe_value["width"],
                (y - reframe_value["y"]) / reframe_value["height"],
            )
        else:
            x, y = _forward_picture(
                (x, y),
                canvas,
                source,
                crop_value,
                rotation_value,
                scale_value,
                fit,
                position_value,
            )
    if to_space == "canvas_px":
        x, y = x * cw, y * ch
    elif to_space == "source_px":
        x, y = x * sw, y * sh
    result = [x, y]
    if not all(math.isfinite(value) for value in result):
        raise ValueError("Coordinate transform produced a non-finite value")
    return result


def map_geometry(
    rect,
    *,
    from_space: str,
    to_space: str,
    canvas_size,
    source_size=None,
    crop=(0, 0, 1, 1),
    rotation: float = 0.0,
    scale: float = 1.0,
    fit: str = "contain",
    position=(0.5, 0.5),
    reframe=None,
) -> dict:
    """Transform an axis-aligned rectangle across spaces, crop and rotation.

    Returns ``{"space", "rect", "corners"}`` where ``rect`` is the axis-aligned
    bounding box of the transformed corners in ``to_space``.
    """
    _validate_space(from_space, "from_space")
    _validate_space(to_space, "to_space")
    canvas = _as_size(canvas_size, "canvas_size")
    source = _as_size(source_size, "source_size") if source_size is not None else None
    if from_space == "canvas_norm" or from_space == "source_norm":
        if from_space == "source_norm" and source is None:
            raise ValueError("source_size is required for source coordinates")
        values = _normalized_rect(rect, "rect")
    elif from_space == "canvas_px":
        values = _pixel_rect(rect, canvas[0], canvas[1], "rect")
    else:
        if source is None:
            raise ValueError("source_size is required for source coordinates")
        values = _pixel_rect(rect, source[0], source[1], "rect")
    x, y = values["x"], values["y"]
    width, height = values["width"], values["height"]
    source_arg = source if source is not None else None
    corners = [
        map_point(
            point,
            from_space=from_space,
            to_space=to_space,
            canvas_size=canvas,
            source_size=source_arg,
            crop=crop,
            rotation=rotation,
            scale=scale,
            fit=fit,
            position=position,
            reframe=reframe,
        )
        for point in (
            (x, y),
            (x + width, y),
            (x + width, y + height),
            (x, y + height),
        )
    ]
    xs = [point[0] for point in corners]
    ys = [point[1] for point in corners]
    return {
        "space": to_space,
        "rect": {
            "x": min(xs),
            "y": min(ys),
            "width": max(xs) - min(xs),
            "height": max(ys) - min(ys),
        },
        "corners": corners,
    }


# ---------------------------------------------------------------------------
# Durable local stores and shared helpers
# ---------------------------------------------------------------------------


def _reject_constant(value: str):
    raise ValueError(f"Non-finite JSON value is not allowed: {value}")


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (
        json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    ).encode("utf8")
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def _read_json_file(path: Path):
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf8")
        return json.loads(text, parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Unreadable desk store {path.name}: {exc}") from exc


def _digest_of_project(project) -> str:
    return hashlib.sha256(project.model_dump_json().encode()).hexdigest()


def desk_paths(root: Path | str) -> tuple[Path, Path]:
    """Return the durable annotation and handoff store paths for a project."""
    base = Path(root).resolve() / ".osc" / "desk"
    return base / "annotations.json", base / "handoffs.json"


def _load_records(path: Path, format_name: str, key: str) -> list[dict]:
    data = _read_json_file(path)
    if data is None:
        return []
    if (
        not isinstance(data, dict)
        or data.get("format") != format_name
        or not isinstance(data.get(key), list)
    ):
        raise ValueError(f"Invalid desk store format in {path.name}")
    records = data[key]
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise ValueError(f"Invalid record in {path.name}")
    return records


def load_annotations(root: Path | str) -> list[dict]:
    """Load persisted desk annotations without starting a server."""
    annotations_path, _ = desk_paths(root)
    return _copy(_load_records(annotations_path, DESK_ANNOTATIONS_FORMAT, "annotations"))


def load_handoffs(root: Path | str) -> list[dict]:
    """Load persisted handoff records without starting a server."""
    _, handoffs_path = desk_paths(root)
    return _copy(_load_records(handoffs_path, DESK_HANDOFFS_FORMAT, "handoffs"))


def compact_reference(annotation: dict) -> dict:
    """Build the compact reviewer-to-agent reference from an annotation."""
    geometry = annotation["geometry"]
    geo = {
        "normalized": _copy(geometry["normalized"]),
        "pixel": _copy(geometry["pixel"]),
        "canvas": _copy(geometry["canvas"]),
    }
    if geometry.get("proxy"):
        geo["proxy"] = _copy(geometry["proxy"])
    reference = {
        "format": DESK_REFERENCE_FORMAT,
        "id": annotation["id"],
        "sequence": annotation["sequence"],
        "frame": annotation["frame"],
        "span": _copy(annotation["span"]),
        "timecode": annotation["timecode"],
        "revision": annotation["revision"],
        "comment": annotation["comment"],
        "object": _copy(annotation["object"]),
        "geometry": geo,
    }
    if annotation.get("source") is not None:
        reference["source"] = _copy(annotation["source"])
    if annotation.get("source_time") is not None:
        reference["source_time"] = _copy(annotation["source_time"])
    if annotation.get("transform") is not None:
        reference["transform"] = _copy(annotation["transform"])
    return reference


def _require_mapping(value, label: str) -> dict:
    if not isinstance(value, dict):
        raise LiveError(400, "invalid_request", f"{label} must be a JSON object")
    return value


def _unknown_fields(data: dict, allowed: set[str], label: str = "request") -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise LiveError(
            400, "invalid_request", f"Unknown {label} field(s): " + ", ".join(unknown)
        )


def _parse_client_id(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise LiveError(
            400,
            "invalid_request",
            "client_id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}",
        )
    return value


def _parse_comment(value) -> str:
    if not isinstance(value, str):
        raise LiveError(400, "invalid_annotation", "comment must be a string")
    if not value.strip():
        raise LiveError(400, "invalid_annotation", "comment must not be empty")
    if len(value) > MAX_COMMENT:
        raise LiveError(
            400,
            "invalid_annotation",
            f"comment must be at most {MAX_COMMENT} characters",
        )
    return value


def _metadata_only_operation(op) -> bool:
    ignored = (
        edit.Mark,
        edit.Select,
        edit.Protect,
        edit.Lock,
        edit.Register,
        edit.UpdateAsset,
        edit.CreateSequence,
        edit.AddTrack,
        edit.ObservationEdit,
        edit.AnalysisEdit,
    )
    return isinstance(op, ignored)


def _find_clip_in_sequence(seq, track_id: str | None, clip_id: str):
    for track in seq.tracks:
        if track_id is not None and track.id != track_id:
            continue
        for clip in track.clips:
            if clip.id == clip_id:
                return track, clip
    return None


def _operation_spans(seq, ops) -> tuple[list[FrameRange], bool]:
    """Return affected candidate spans and whether the whole sequence changed."""
    spans: list[FrameRange] = []
    full = False
    for op in ops:
        if _metadata_only_operation(op):
            continue
        if isinstance(op, edit.Trim):
            spans.append(op.span)
            pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
            if pair is not None:
                spans.append(pair[1].span)
        elif isinstance(op, edit.Move):
            pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
            if pair is None:
                full = True
            else:
                clip = pair[1]
                spans.append(clip.span)
                spans.append(
                    FrameRange(start=op.at, end=op.at + clip.span.length)
                )
        elif isinstance(op, (edit.Visual, edit.Enable)):
            pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
            if pair is None:
                full = True
            else:
                spans.append(pair[1].span)
        elif isinstance(op, edit.Mixdown):
            if op.clip_id and op.track:
                pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
                if pair is None:
                    full = True
                else:
                    spans.append(pair[1].span)
            else:
                full = True
        elif isinstance(op, edit.Captions):
            cue_spans = [cue.span for cue in op.cues]
            if cue_spans:
                spans.extend(cue_spans)
            else:
                full = True
        else:
            full = True
    return spans, full


# ---------------------------------------------------------------------------
# Desk session
# ---------------------------------------------------------------------------


class DeskSession(LiveSession):
    """Live session extended with desk review state."""

    def __init__(
        self,
        store: Store,
        *,
        sequence: str = "main",
        session_id: str | None = None,
        root: Path | str | None = None,
        session_dir: Path | str | None = None,
        default_window: FrameRange | dict | None = None,
        collab_broker=None,
        annotations_path: Path | str | None = None,
        handoffs_path: Path | str | None = None,
        candidates_path: Path | str | None = None,
    ):
        super().__init__(
            store,
            sequence=sequence,
            session_id=session_id,
            root=root,
            session_dir=session_dir,
            default_window=default_window,
            collab_broker=collab_broker,
        )
        default_annotations, default_handoffs = desk_paths(self.root)
        self.annotations_path = self._desk_store_path(
            annotations_path, default_annotations, "annotations_path"
        )
        self.handoffs_path = self._desk_store_path(
            handoffs_path, default_handoffs, "handoffs_path"
        )
        self.candidates_path = self._desk_store_path(
            candidates_path, self.session_dir / "candidates.json", "candidates_path"
        )
        for path in (self.annotations_path, self.handoffs_path, self.candidates_path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._annotation_lock = FileLock(f"{self.annotations_path}.lock", timeout=10)
        self._handoff_lock = FileLock(f"{self.handoffs_path}.lock", timeout=10)
        self._waveforms: dict[str, dict] = {}
        self._filmstrips: dict[str, dict] = {}
        self._candidates: dict[str, dict] = {}
        if self.candidates_path.is_file():
            data = _read_json_file(self.candidates_path)
            if (
                not isinstance(data, dict)
                or data.get("format") != DESK_CANDIDATES_FORMAT
                or not isinstance(data.get("candidates"), list)
            ):
                raise ValueError("Invalid candidates store format")
            for record in data["candidates"]:
                if not isinstance(record, dict) or not isinstance(record.get("id"), str):
                    raise ValueError("Invalid candidate record")
                self._candidates[record["id"]] = record

    def _desk_store_path(self, value, default: Path, label: str) -> Path:
        if value is None:
            return default.resolve()
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.root) or resolved == self.root:
            raise ValueError(f"{label} must be a file inside the project root")
        return resolved

    def _read_annotations_file(self) -> list[dict]:
        try:
            return _load_records(
                self.annotations_path, DESK_ANNOTATIONS_FORMAT, "annotations"
            )
        except ValueError as exc:
            raise LiveError(500, "storage_error", str(exc)) from exc

    def _write_annotations_file(self, records: list[dict]) -> None:
        _write_json_atomic(
            self.annotations_path,
            {"format": DESK_ANNOTATIONS_FORMAT, "annotations": records},
        )

    def _read_handoffs_file(self) -> list[dict]:
        try:
            return _load_records(
                self.handoffs_path, DESK_HANDOFFS_FORMAT, "handoffs"
            )
        except ValueError as exc:
            raise LiveError(500, "storage_error", str(exc)) from exc

    def _write_handoffs_file(self, records: list[dict]) -> None:
        _write_json_atomic(
            self.handoffs_path,
            {"format": DESK_HANDOFFS_FORMAT, "handoffs": records},
        )

    def _save_candidates_file(self) -> None:
        _write_json_atomic(
            self.candidates_path,
            {
                "format": DESK_CANDIDATES_FORMAT,
                "candidates": list(self._candidates.values()),
            },
        )

    def _sequence_or_404(self, project, name: str | None):
        name = name or self.sequence
        return name, self._require_sequence(project, name)

    # -- state, timeline, selection ----------------------------------------

    def desk_state(self) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        seq = self._require_sequence(project, self.sequence)
        with self._annotation_lock:
            annotations = self._read_annotations_file()
        with self._handoff_lock:
            handoffs = self._read_handoffs_file()
        candidates = list(self._candidates.values())
        shared = sum(1 for item in annotations if item.get("shared"))
        open_candidates = sum(
            1 for item in candidates if item.get("status") == "open"
        )
        collaboration = self._collaboration_summary()
        return {
            "format": DESK_STATE_FORMAT,
            "protocol": DESK_PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": self.sequence,
            "sequences": [item.id for item in project.sequences],
            "duration_frames": seq.duration_frames,
            "frame_rate": str(seq.fps),
            "fps": float(seq.fps),
            "width": seq.width,
            "height": seq.height,
            "timecode": seq.timecode(0) if seq.duration_frames else None,
            "capabilities": {
                "monitor": True,
                "filmstrip": True,
                "waveform": True,
                "tracks": True,
                "zoom": True,
                "annotations": True,
                "shared_annotations": True,
                "candidates": True,
                "candidate_wipe": True,
                "handoff": True,
                "scenes": True,
                "controls": True,
                "scene_controls": True,
                "sse": True,
                "hot_reload": True,
                "collaboration": self.collab_broker is not None,
                "editing_independent": True,
                "loopback_only": True,
            },
            "endpoints": {
                "desk": "/api/desk/state",
                "timeline": "/api/desk/timeline",
                "selection": "/api/desk/selection",
                "waveform": "/api/desk/waveform",
                "filmstrip": "/api/desk/filmstrip",
                "filmstrip_image": "/api/desk/filmstrip.png",
                "annotations": "/api/desk/annotations",
                "candidates": "/api/desk/candidates",
                "candidate": "/api/desk/candidates/{id}",
                "candidate_media": "/api/desk/candidates/{id}/media",
                "handoff": "/api/desk/handoff",
                "scenes": "/api/desk/scenes",
                "controls": "/api/desk/controls",
                "events": "/api/events",
                "index": "/api/index",
                "manifest": "/api/manifest",
                "render": "/api/render",
                "media": "/api/media",
                "frame": "/api/frame/{frame}",
                "thumbnail": "/api/thumbnail/{frame}",
                "render_events": "/api/events",
                "collaboration_state": collaboration["state_url"],
                "collaboration_submit": collaboration["submit_url"],
                "collaboration_events": collaboration["events_url"],
            },
            "counts": {
                "annotations": len(annotations),
                "local_annotations": len(annotations) - shared,
                "shared_annotations": shared,
                "candidates": len(candidates),
                "open_candidates": open_candidates,
                "handoffs": len(handoffs),
            },
            "handoff_latest": _copy(handoffs[-1]) if handoffs else None,
            "markers": [m.model_dump(mode="json") for m in seq.markers],
            "protected": [p.model_dump(mode="json") for p in seq.protected],
            "collaboration": collaboration,
            "security": {
                "host": "loopback-only",
                "path_scoping": "project-root",
                "annotations": "local-unless-shared",
                "external_assets": False,
            },
        }

    # -- native scene inspection and validated patching --------------------

    def _scene_path(self, scene) -> Path:
        if not isinstance(scene, str) or not scene:
            raise LiveError(
                400,
                "invalid_scene",
                "scene must be a non-empty project-relative path",
            )
        if "\x00" in scene or "\\" in scene:
            raise LiveError(
                400,
                "invalid_scene",
                "scene must be a project-relative POSIX path",
            )
        raw = Path(scene)
        if raw.is_absolute() or any(part == ".." for part in raw.parts):
            raise LiveError(
                403,
                "path_escape",
                "Scene path must stay inside the project root",
            )
        resolved = (self.root / raw).resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise LiveError(
                403,
                "path_escape",
                "Scene path must stay inside the project root",
            )
        if not resolved.is_file():
            raise LiveError(404, "scene_not_found", f"Scene not found: {scene}")
        return resolved

    def desk_scenes(self) -> dict:
        from .scene.schema import SceneRegistry

        self.refresh()
        _, revision, digest = self._snapshot()
        registry = SceneRegistry([self.root])
        rows = []
        for summary in registry.scan():
            item = summary.model_dump(mode="json")
            item["path"] = Path(item["path"]).as_posix()
            rows.append(item)
        folders: dict[str, list[str]] = {}
        for item in rows:
            if item.get("error") is None:
                folders.setdefault(item.get("folder", ""), []).append(item["id"])
        return {
            "ok": True,
            "format": DESK_SCENES_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "count": len(rows),
            "scenes": rows,
            "folders": {
                folder: sorted(ids) for folder, ids in sorted(folders.items())
            },
            "event_seq": self.hub.last_seq,
        }

    def desk_controls(self, scene) -> dict:
        from .scene.patch import native_controls
        from .scene.schema import canonical_scene_json, load_scene

        if not isinstance(scene, str) or not scene:
            raise LiveError(
                400, "invalid_query", "Query parameter scene is required"
            )
        path = self._scene_path(scene)
        self.refresh()
        _, revision, digest = self._snapshot()
        try:
            loaded = load_scene(path)
        except (ValueError, OSError) as exc:
            raise LiveError(
                400, "invalid_scene", f"Invalid scene in {scene}: {exc}"
            ) from exc
        canonical = canonical_scene_json(loaded)
        scene_digest = hashlib.sha256(canonical.encode("utf8")).hexdigest()
        relative = path.relative_to(self.root).as_posix()
        return {
            "ok": True,
            "format": DESK_CONTROLS_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "scene": relative,
            "scene_path": relative,
            "scene_digest": scene_digest,
            "controls": native_controls(loaded),
            "document": json.loads(canonical),
            "event_seq": self.hub.last_seq,
        }

    def patch_scene_controls(self, body: dict) -> dict:
        from .scene.patch import native_controls, patch_scene_many
        from .scene.schema import canonical_scene_json, dump_scene, load_scene

        if not isinstance(body, dict):
            raise LiveError(
                400, "invalid_request", "request must be a JSON object"
            )
        allowed = {
            "scene",
            "patches",
            "dry_run",
            "expected_revision",
            "expected_scene_digest",
            "expected_digest",
        }
        unknown = sorted(set(body) - allowed)
        if unknown:
            raise LiveError(
                400,
                "invalid_request",
                "Unknown request field(s): " + ", ".join(unknown),
            )
        scene_value = body.get("scene")
        if not isinstance(scene_value, str) or not scene_value:
            raise LiveError(
                400,
                "invalid_scene",
                "scene must be a non-empty project-relative path",
            )
        path = self._scene_path(scene_value)
        patches = body.get("patches")
        if not isinstance(patches, dict) or not patches:
            raise LiveError(
                400, "invalid_request", "patches must be a non-empty JSON object"
            )
        for key in patches:
            if not isinstance(key, str) or not key:
                raise LiveError(
                    400,
                    "invalid_request",
                    "Patch paths must be non-empty strings",
                )
        try:
            json.dumps(patches, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise LiveError(
                400,
                "invalid_value",
                "Patches must contain finite JSON values",
            ) from exc
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise LiveError(400, "invalid_request", "dry_run must be a boolean")
        expected_revision = body.get("expected_revision")
        if expected_revision is not None and (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
        ):
            raise LiveError(
                400, "invalid_request", "expected_revision must be an integer"
            )
        expected_scene_digest = body.get("expected_scene_digest")
        expected_digest_alias = body.get("expected_digest")
        if (
            expected_scene_digest is not None
            and expected_digest_alias is not None
            and expected_scene_digest != expected_digest_alias
        ):
            raise LiveError(
                400,
                "invalid_request",
                "expected_scene_digest and expected_digest must agree",
            )
        expected_digest = (
            expected_scene_digest
            if expected_scene_digest is not None
            else expected_digest_alias
        )
        if expected_digest is not None and (
            not isinstance(expected_digest, str) or not expected_digest
        ):
            raise LiveError(
                400,
                "invalid_request",
                "expected_scene_digest must be a non-empty string",
            )
        self.refresh()
        _, revision, project_digest = self._snapshot()
        if expected_revision is not None and expected_revision != revision:
            raise LiveError(
                409,
                "revision_conflict",
                f"Expected revision {expected_revision}, current revision is {revision}",
                details={
                    "expected_revision": expected_revision,
                    "current_revision": revision,
                    "reason": "expected_revision_mismatch",
                },
            )
        try:
            with FileLock(str(path) + ".lock", timeout=10):
                try:
                    loaded = load_scene(path)
                except (ValueError, OSError) as exc:
                    raise LiveError(
                        400,
                        "invalid_scene",
                        f"Invalid scene in {scene_value}: {exc}",
                    ) from exc
                canonical_before = canonical_scene_json(loaded)
                current_scene_digest = hashlib.sha256(
                    canonical_before.encode("utf8")
                ).hexdigest()
                if expected_digest is not None and expected_digest != current_scene_digest:
                    raise LiveError(
                        409,
                        "scene_conflict",
                        "Scene digest does not match the current scene",
                        details={
                            "expected_scene_digest": expected_digest,
                            "current_scene_digest": current_scene_digest,
                            "reason": "expected_scene_digest_mismatch",
                        },
                    )
                try:
                    patched = patch_scene_many(loaded, patches)
                except ValueError as exc:
                    raise LiveError(400, "invalid_patch", str(exc)) from exc
                changed = patched != loaded
                canonical_after = canonical_scene_json(patched)
                scene_digest = hashlib.sha256(
                    canonical_after.encode("utf8")
                ).hexdigest()
                written = changed and not dry_run
                if written:
                    try:
                        dump_scene(patched, path)
                    except OSError as exc:
                        raise LiveError(
                            500,
                            "storage_error",
                            f"Could not write scene: {exc}",
                        ) from exc
        except FileLockTimeout as exc:
            raise LiveError(
                409, "scene_locked", "Scene file is locked by another writer"
            ) from exc
        relative = path.relative_to(self.root).as_posix()
        return {
            "ok": True,
            "format": DESK_CONTROLS_PATCH_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": project_digest,
            "scene": relative,
            "scene_path": relative,
            "changed": changed,
            "dry_run": dry_run,
            "written": written,
            "patches": _copy(patches),
            "paths": list(patches),
            "current_scene_digest": current_scene_digest,
            "scene_digest": scene_digest,
            "controls": native_controls(patched),
            "document": json.loads(canonical_after),
            "event_seq": self.hub.last_seq,
        }

    def _clip_summary(self, project, seq, track, clip) -> dict:
        picture = clip.picture
        return {
            "id": clip.id,
            "track": track.id,
            "asset": clip.asset,
            "nested": clip.nested,
            "label": clip.id,
            "span": _json_range(clip.span),
            "enabled": clip.enabled,
            "locked": track.locked,
            "track_muted": track.muted,
            "source_in": str(clip.source_in),
            "source_in_seconds": float(clip.source_in),
            "rate": str(clip.rate),
            "end_rate": None if clip.end_rate is None else str(clip.end_rate),
            "picture": {
                "x": picture.x,
                "y": picture.y,
                "scale": picture.scale,
                "rotation": picture.rotation,
                "opacity": picture.opacity,
                "fit": picture.fit,
                "crop": [float(value) for value in picture.crop],
                "key_count": len(picture.keys),
                "key_channels": sorted({key.channel for key in picture.keys}),
            },
            "mix": {
                "gain_db": clip.mix.gain_db,
                "pan": clip.mix.pan,
                "fade_in": clip.mix.fade_in,
                "fade_out": clip.mix.fade_out,
                "gain_key_count": len(clip.mix.gain_keys),
            },
            "transition": (
                clip.transition.model_dump(mode="json")
                if clip.transition is not None
                else None
            ),
        }

    def desk_timeline(self, *, sequence: str | None = None) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, sequence)
        tracks = []
        for track in seq.tracks:
            clips = [
                self._clip_summary(project, seq, track, clip)
                for clip in track.clips
            ]
            tracks.append(
                {
                    "id": track.id,
                    "kind": track.kind,
                    "label": track.id,
                    "muted": track.muted,
                    "locked": track.locked,
                    "clip_count": len(clips),
                    "clips": clips,
                }
            )
        return {
            "format": DESK_TIMELINE_FORMAT,
            "protocol": DESK_PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": name,
            "duration_frames": seq.duration_frames,
            "frame_rate": str(seq.fps),
            "fps": float(seq.fps),
            "width": seq.width,
            "height": seq.height,
            "background": seq.background,
            "tracks": tracks,
            "markers": [m.model_dump(mode="json") for m in seq.markers],
            "protected": [p.model_dump(mode="json") for p in seq.protected],
            "cues": [cue.model_dump(mode="json") for cue in seq.cues],
            "styles": [style.name for style in seq.styles],
            "selections": [item.model_dump(mode="json") for item in seq.selections],
            "event_seq": self.hub.last_seq,
        }

    def _picture_settings_at(self, clip, frame: int | None) -> dict:
        picture = clip.picture
        local = 0
        if frame is not None and clip.span.start <= frame < clip.span.end:
            local = frame - clip.span.start
        return {
            "crop": tuple(float(value) for value in picture.crop),
            "rotation": float(picture.at("rotation", local, picture.rotation)),
            "scale": float(picture.at("scale", local, picture.scale)),
            "fit": picture.fit,
            "x": float(picture.at("x", local, picture.x)),
            "y": float(picture.at("y", local, picture.y)),
            "opacity": float(picture.at("opacity", local, picture.opacity)),
            "reframe": None,
        }

    def _clip_source_info(self, project, seq, clip) -> dict | None:
        if clip.nested:
            try:
                child = project.sequence(clip.asset)
            except ValueError:
                return None
            return {
                "width": child.width,
                "height": child.height,
                "kind": "nested",
                "asset": clip.asset,
            }
        try:
            asset = project.asset(clip.asset)
        except ValueError:
            return None
        if asset.kind == "media":
            width, height = asset.info.width, asset.info.height
            if width and height:
                return {
                    "width": int(width),
                    "height": int(height),
                    "kind": "media",
                    "asset": clip.asset,
                }
            return None
        if asset.kind == "image":
            width, height = asset.info.width, asset.info.height
            if not (width and height) and asset.path:
                try:
                    path = (self.root / asset.path).resolve(strict=True)
                    if path.is_relative_to(self.root):
                        with Image.open(path) as image:
                            width, height = image.size
                except Exception:
                    width, height = None, None
            if width and height:
                return {
                    "width": int(width),
                    "height": int(height),
                    "kind": "image",
                    "asset": clip.asset,
                }
            return None
        return {
            "width": seq.width,
            "height": seq.height,
            "kind": asset.kind,
            "asset": clip.asset,
        }

    def _active_clip(self, seq, track, frame: int):
        for clip in track.clips:
            if clip.span.start <= frame < clip.span.end:
                return clip
        return None

    def _topmost_active(self, seq, frame: int, kind: str = "video"):
        for track in reversed(seq.tracks):
            if track.kind != kind or track.muted:
                continue
            for clip in track.clips:
                if clip.enabled and clip.span.start <= frame < clip.span.end:
                    return track, clip
        return None

    def _hit_clip(self, project, seq, frame: int, x: float, y: float):
        for track in reversed(seq.tracks):
            if track.kind != "video" or track.muted:
                continue
            for clip in track.clips:
                if not clip.enabled or not clip.span.start <= frame < clip.span.end:
                    continue
                settings = self._picture_settings_at(clip, frame)
                if settings["opacity"] <= 0:
                    continue
                info = self._clip_source_info(project, seq, clip)
                source_size = (
                    (info["width"], info["height"])
                    if info is not None
                    else (seq.width, seq.height)
                )
                try:
                    source_x, source_y = map_point(
                        (x, y),
                        from_space="canvas_norm",
                        to_space="source_norm",
                        canvas_size=(seq.width, seq.height),
                        source_size=source_size,
                        crop=settings["crop"],
                        rotation=settings["rotation"],
                        scale=settings["scale"],
                        fit=settings["fit"],
                        position=(settings["x"], settings["y"]),
                    )
                except ValueError:
                    continue
                left, top, right, bottom = settings["crop"]
                eps = 1e-9
                if (
                    left - eps <= source_x <= right + eps
                    and top - eps <= source_y <= bottom + eps
                ):
                    return track, clip
        return None

    def selection(
        self,
        frame=None,
        *,
        sequence: str | None = None,
        track: str | None = None,
        x=None,
        y=None,
    ) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, sequence)
        if seq.duration_frames <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {name} has no timeline frames",
                details={"sequence": name},
            )
        if frame is None:
            frame = 0
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise LiveError(400, "invalid_frame", "frame must be an integer")
        if frame < 0 or frame >= seq.duration_frames:
            raise LiveError(
                400,
                "frame_out_of_range",
                f"Frame {frame} is outside sequence duration {seq.duration_frames}",
                details={"duration_frames": seq.duration_frames},
            )
        hit_point = None
        if x is not None or y is not None:
            if x is None or y is None:
                raise LiveError(
                    400,
                    "invalid_coordinates",
                    "Provide both x and y canvas-normalized coordinates",
                )
            try:
                x_value = _finite(x, "x")
                y_value = _finite(y, "y")
            except ValueError as exc:
                raise LiveError(400, "invalid_coordinates", str(exc)) from exc
            if not (0 <= x_value <= 1 and 0 <= y_value <= 1):
                raise LiveError(
                    400,
                    "invalid_coordinates",
                    "x and y must lie inside normalized canvas bounds [0, 1]",
                )
            hit_point = {"x": x_value, "y": y_value}
        if track is not None and not isinstance(track, str):
            raise LiveError(400, "invalid_request", "track must be a string")
        selected = None
        selected_track = None
        if track is not None:
            selected_track = next(
                (item for item in seq.tracks if item.id == track), None
            )
            if selected_track is None:
                raise LiveError(
                    404,
                    "unknown_track",
                    f"Unknown track: {track}",
                    details={"track": track},
                )
            clip = self._active_clip(seq, selected_track, frame)
            if clip is not None:
                selected = (selected_track, clip)
        elif hit_point is not None:
            selected = self._hit_clip(
                project, seq, frame, hit_point["x"], hit_point["y"]
            )
        else:
            selected = self._topmost_active(seq, frame, "video")
            if selected is None:
                selected = self._topmost_active(seq, frame, "audio")
        layers = []
        for z, candidate_track in enumerate(seq.tracks):
            if candidate_track.muted:
                continue
            for clip in candidate_track.clips:
                if (
                    clip.enabled
                    and clip.span.start <= frame < clip.span.end
                ):
                    layers.append(
                        {
                            "track": candidate_track.id,
                            "kind": candidate_track.kind,
                            "z": z,
                            "clip": self._clip_summary(
                                project, seq, candidate_track, clip
                            ),
                        }
                    )
        clip_doc = None
        track_doc = None
        object_doc = None
        span = None
        source_time = None
        if selected is not None:
            sel_track, sel_clip = selected
            clip_doc = self._clip_summary(project, seq, sel_track, sel_clip)
            track_doc = {
                "id": sel_track.id,
                "kind": sel_track.kind,
                "label": sel_track.id,
                "locked": sel_track.locked,
                "muted": sel_track.muted,
            }
            object_doc = {
                "kind": "clip",
                "id": sel_clip.id,
                "track": sel_track.id,
                "label": sel_clip.id,
            }
            span = _json_range(sel_clip.span)
            if sel_clip.span.start <= frame <= sel_clip.span.end:
                try:
                    seconds = sel_clip.map_time(frame, seq.fps)
                    source_time = {
                        "rational": str(seconds),
                        "seconds": float(seconds),
                    }
                except ValueError:
                    source_time = None
        return {
            "format": DESK_SELECTION_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name,
            "frame": frame,
            "timecode": seq.timecode(frame),
            "time_seconds": float(frame / seq.fps),
            "hit": hit_point,
            "object": object_doc,
            "clip": clip_doc,
            "track": track_doc,
            "span": span,
            "source_time": source_time,
            "layers": layers,
            "cues": [
                cue.model_dump(mode="json")
                for cue in seq.cues
                if cue.span.start <= frame < cue.span.end
            ],
            "markers": [
                marker.model_dump(mode="json")
                for marker in seq.markers
                if marker.at == frame
            ],
            "protected": [
                item.model_dump(mode="json")
                for item in seq.protected
                if item.span.start <= frame < item.span.end
            ],
        }


    # -- waveform and filmstrip --------------------------------------------

    def _waveform_audio_active(self, seq, window: FrameRange, solo) -> bool:
        tracks = [
            track
            for track in seq.tracks
            if track.kind == "audio"
            and not track.muted
            and (solo is None or track.id == solo)
        ]
        return any(
            clip.enabled
            and clip.span.start < window.end
            and clip.span.end > window.start
            for track in tracks
            for clip in track.clips
        )

    def _waveform_cache_key(
        self, digest: str, sequence_name: str, window: FrameRange, solo
    ) -> str:
        raw = (
            f"{digest}:{sequence_name}:{window.start}:{window.end}:{solo or ''}"
        )
        return _sha256_text(raw)[:24]

    def _render_waveform_wav(
        self,
        project,
        seq,
        sequence_name: str,
        digest: str,
        window: FrameRange,
        solo,
    ) -> Path:
        key = self._waveform_cache_key(digest, sequence_name, window, solo)
        directory = self._artifact_path("waveform")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{key}.wav"
        if target.is_file():
            return target
        temp = directory / f".{key}.{uuid4().hex}.tmp.wav"
        try:
            inspection._audio(
                project, seq, self.root, window, temp, solo, overwrite=True
            )
            os.replace(temp, target)
        except Exception as exc:
            try:
                temp.unlink()
            except OSError:
                pass
            raise LiveError(
                500, "waveform_failed", f"Could not render waveform audio: {exc}"
            ) from exc
        return target

    def _decode_waveform(self, path: Path, bins: int) -> dict:
        try:
            with wave.open(str(path), "rb") as handle:
                channels = handle.getnchannels()
                sample_width = handle.getsampwidth()
                sample_rate = handle.getframerate()
                frame_count = handle.getnframes()
                raw = handle.readframes(frame_count)
        except (OSError, wave.Error, EOFError) as exc:
            raise LiveError(
                500, "waveform_failed", f"Could not decode waveform audio: {exc}"
            ) from exc
        if channels <= 0:
            raise LiveError(500, "waveform_failed", "Waveform audio has no channels")
        if sample_width == 3:
            octets = np.frombuffer(raw, dtype=np.uint8)
            usable = (octets.size // 3) * 3
            triples = octets[:usable].reshape(-1, 3)
            values = (
                triples[:, 0].astype(np.int32)
                | (triples[:, 1].astype(np.int32) << 8)
                | (triples[:, 2].astype(np.int32) << 16)
            )
            values = (values << 8) >> 8
            samples = values.astype(np.float64) / 8388608.0
        elif sample_width == 2:
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
        elif sample_width == 1:
            samples = (
                np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0
            ) / 128.0
        else:
            raise LiveError(
                500,
                "waveform_failed",
                f"Unsupported waveform sample width: {sample_width}",
            )
        sample_total = samples.size // channels
        samples = samples[: sample_total * channels].reshape(sample_total, channels)
        total = int(sample_total)
        if total == 0:
            peak_db = [-120.0] * min(bins, 1)
            rms_db = [-120.0] * min(bins, 1)
            return {
                "sample_rate": sample_rate,
                "channels": channels,
                "samples": 0,
                "bins": len(peak_db),
                "peak_db": peak_db,
                "rms_db": rms_db,
                "silent": True,
            }
        actual_bins = min(bins, total)
        magnitude = np.max(np.abs(samples), axis=1)
        energy = np.mean(samples * samples, axis=1)
        edges = np.linspace(0, total, actual_bins + 1).astype(np.int64)
        peak_db = []
        rms_db = []
        for index in range(actual_bins):
            start = int(edges[index])
            end = int(edges[index + 1])
            if end <= start:
                peak = 0.0
                rms_value = 0.0
            else:
                peak = float(np.max(magnitude[start:end]))
                rms_value = float(math.sqrt(float(np.mean(energy[start:end]))))
            peak_db.append(
                round(20 * math.log10(max(peak, 1e-6)), 4)
            )
            rms_db.append(
                round(20 * math.log10(max(rms_value, 1e-6)), 4)
            )
        silent = max(peak_db) <= -120.0
        return {
            "sample_rate": sample_rate,
            "channels": channels,
            "samples": total,
            "bins": actual_bins,
            "peak_db": peak_db,
            "rms_db": rms_db,
            "silent": silent,
        }

    def waveform(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        bins: int = 256,
        solo: str | None = None,
    ) -> dict:
        if isinstance(bins, bool) or not isinstance(bins, int) or not 8 <= bins <= 4096:
            raise LiveError(
                400,
                "invalid_query",
                "bins must be an integer between 8 and 4096",
            )
        if solo is not None and not isinstance(solo, str):
            raise LiveError(400, "invalid_query", "solo must be a track id")
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            name, seq = self._sequence_or_404(project, sequence)
            range_obj = self._resolve_window(
                seq, name, start=start, end=end, window=window
            )
            if solo is not None:
                available = [
                    track.id
                    for track in seq.tracks
                    if track.kind == "audio" and not track.muted
                ]
                if solo not in available:
                    raise LiveError(
                        400,
                        "invalid_query",
                        f"Unknown or muted audio track: {solo}",
                    )
            cache_key = (
                self._waveform_cache_key(digest, name, range_obj, solo)
                + f":{bins}"
            )
            cached = self._waveforms.get(cache_key)
            if cached is None:
                if not self._waveform_audio_active(seq, range_obj, solo):
                    cached = {
                        "sample_rate": seq.sample_rate,
                        "channels": 2,
                        "samples": seq.sample_at(range_obj.end)
                        - seq.sample_at(range_obj.start),
                        "bins": bins,
                        "peak_db": [-120.0] * bins,
                        "rms_db": [-120.0] * bins,
                        "silent": True,
                    }
                else:
                    wav_path = self._render_waveform_wav(
                        project, seq, name, digest, range_obj, solo
                    )
                    cached = self._decode_waveform(wav_path, bins)
                if len(self._waveforms) >= 64:
                    self._waveforms.pop(next(iter(self._waveforms)))
                self._waveforms[cache_key] = cached
            return {
                "format": DESK_WAVEFORM_FORMAT,
                "protocol": DESK_PROTOCOL,
                "revision": revision,
                "digest": digest,
                "sequence": name,
                "window": _json_range(range_obj),
                "sample_rate": cached["sample_rate"],
                "channels": cached["channels"],
                "bins": cached["bins"],
                "requested_bins": bins,
                "samples": cached["samples"],
                "start_sample": seq.sample_at(range_obj.start),
                "end_sample": seq.sample_at(range_obj.end),
                "peak_db": list(cached["peak_db"]),
                "rms_db": list(cached["rms_db"]),
                "silent": cached["silent"],
            }

    def _filmstrip_frames(
        self, window: FrameRange, count: int
    ) -> list[int]:
        if count == 1 or window.length == 1:
            return [window.start]
        if window.length < count:
            return list(range(window.start, window.end))
        span = window.length - 1
        slots = count - 1
        return [
            window.start + (index * span) // slots for index in range(count)
        ]

    def filmstrip(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        count: int = 8,
        width: int = 160,
    ) -> dict:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 32:
            raise LiveError(
                400, "invalid_query", "count must be an integer between 1 and 32"
            )
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or not 32 <= width <= 1024
        ):
            raise LiveError(
                400,
                "invalid_query",
                "width must be an integer between 32 and 1024",
            )
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, sequence)
        range_obj = self._resolve_window(
            seq, name, start=start, end=end, window=window
        )
        frames = self._filmstrip_frames(range_obj, count)
        encoded = quote(name, safe="")
        items = [
            {
                "frame": frame,
                "timecode": seq.timecode(frame),
                "time_seconds": float(frame / seq.fps),
                "thumbnail_url": (
                    f"/api/thumbnail/{frame}?sequence={encoded}&w={width}"
                ),
                "frame_url": f"/api/frame/{frame}?sequence={encoded}",
            }
            for frame in frames
        ]
        return {
            "format": DESK_FILMSTRIP_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name,
            "window": _json_range(range_obj),
            "fps": float(seq.fps),
            "width": width,
            "count": len(items),
            "requested_count": count,
            "frames": items,
        }

    def filmstrip_png(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        count: int = 8,
        width: int = 160,
        columns: int | None = None,
    ) -> dict:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 32:
            raise LiveError(
                400, "invalid_query", "count must be an integer between 1 and 32"
            )
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or not 32 <= width <= 1024
        ):
            raise LiveError(
                400,
                "invalid_query",
                "width must be an integer between 32 and 1024",
            )
        if columns is not None and (
            isinstance(columns, bool)
            or not isinstance(columns, int)
            or not 1 <= columns <= 32
        ):
            raise LiveError(
                400,
                "invalid_query",
                "columns must be an integer between 1 and 32",
            )
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            name, seq = self._sequence_or_404(project, sequence)
            range_obj = self._resolve_window(
                seq, name, start=start, end=end, window=window
            )
            frames = self._filmstrip_frames(range_obj, count)
            column_count = columns if columns is not None else len(frames)
            column_count = max(1, min(column_count, len(frames)))
            key = _sha256_text(
                f"{digest}:{name}:{range_obj.start}:{range_obj.end}:{count}:"
                f"{width}:{column_count}"
            )[:24]
            cached = self._filmstrips.get(key)
            if cached is None:
                images = []
                for frame in frames:
                    artifact = self.thumbnail_artifact(
                        frame, sequence=name, width=width
                    )
                    with Image.open(io.BytesIO(artifact["data"])) as image:
                        images.append(image.convert("RGB"))
                cell_width, cell_height = images[0].size
                gap = 2
                rows = (len(images) + column_count - 1) // column_count
                sheet = Image.new(
                    "RGB",
                    (
                        column_count * cell_width + gap * (column_count - 1),
                        rows * cell_height + gap * (rows - 1),
                    ),
                    (17, 17, 17),
                )
                for index, image in enumerate(images):
                    row, column = divmod(index, column_count)
                    sheet.paste(
                        image,
                        (
                            column * (cell_width + gap),
                            row * (cell_height + gap),
                        ),
                    )
                buffer = io.BytesIO()
                sheet.save(buffer, format="PNG")
                data = buffer.getvalue()
                etag = hashlib.sha256(data).hexdigest()
                directory = self._artifact_path("filmstrips")
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / f"{key}.png"
                temp = directory / f".{key}.{uuid4().hex}.tmp.png"
                try:
                    temp.write_bytes(data)
                    os.replace(temp, target)
                except OSError as exc:
                    try:
                        temp.unlink()
                    except OSError:
                        pass
                    raise LiveError(
                        500, "filmstrip_failed", f"Could not store filmstrip: {exc}"
                    ) from exc
                cached = {
                    "data": data,
                    "etag": etag,
                    "width": sheet.width,
                    "height": sheet.height,
                    "frame_count": len(images),
                }
                if len(self._filmstrips) >= 32:
                    self._filmstrips.pop(next(iter(self._filmstrips)))
                self._filmstrips[key] = cached
            return {
                "data": cached["data"],
                "etag": cached["etag"],
                "content_type": "image/png",
                "width": cached["width"],
                "height": cached["height"],
                "frames": frames,
                "frame_count": cached["frame_count"],
                "revision": revision,
                "digest": digest,
                "sequence": name,
                "window": _json_range(range_obj),
            }

    # -- annotations -------------------------------------------------------

    def _parse_annotation_span(self, seq, body: dict) -> tuple[int, dict]:
        duration = seq.duration_frames
        if duration <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {seq.id} has no timeline frames",
                details={"sequence": seq.id},
            )
        raw_span = body.get("span")
        raw_frame = body.get("frame")
        if raw_span is None and raw_frame is None:
            raise LiveError(
                400, "invalid_span", "Provide an annotation frame or span"
            )
        span = None
        if raw_span is not None:
            if not isinstance(raw_span, dict):
                raise LiveError(
                    400, "invalid_span", "span must be an object with start and end"
                )
            unknown = sorted(set(raw_span) - {"start", "end"})
            if unknown:
                raise LiveError(
                    400,
                    "invalid_span",
                    "Unknown span field(s): " + ", ".join(unknown),
                )
            start = raw_span.get("start")
            end = raw_span.get("end")
            for label, value in (("start", start), ("end", end)):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise LiveError(
                        400, "invalid_span", f"span.{label} must be an integer frame"
                    )
            if start < 0 or end <= start:
                raise LiveError(
                    400,
                    "invalid_span",
                    "span must satisfy 0 <= start < end",
                )
            if end > duration:
                raise LiveError(
                    400,
                    "invalid_span",
                    f"span.end {end} exceeds sequence duration {duration}",
                    details={"duration_frames": duration},
                )
            span = {"start": start, "end": end, "length": end - start}
            frame = start
        else:
            frame = raw_frame
        if raw_frame is not None:
            if isinstance(raw_frame, bool) or not isinstance(raw_frame, int):
                raise LiveError(
                    400, "invalid_frame", "frame must be an integer"
                )
            if raw_frame < 0 or raw_frame >= duration:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {raw_frame} is outside sequence duration {duration}",
                    details={"duration_frames": duration},
                )
            if span is None:
                span = {
                    "start": raw_frame,
                    "end": raw_frame + 1,
                    "length": 1,
                }
            elif not span["start"] <= raw_frame < span["end"]:
                raise LiveError(
                    400,
                    "invalid_span",
                    "frame must lie inside the annotation span",
                )
            frame = raw_frame
        return frame, span

    def _parse_annotation_geometry(self, seq, raw) -> dict:
        if not isinstance(raw, dict):
            raise LiveError(
                400,
                "invalid_geometry",
                "geometry must be an object with normalized and/or pixel rects",
            )
        unknown = sorted(set(raw) - {"normalized", "pixel", "canvas", "proxy"})
        if unknown:
            raise LiveError(
                400,
                "invalid_geometry",
                "Unknown geometry field(s): " + ", ".join(unknown),
            )
        cw, ch = seq.width, seq.height
        try:
            canvas = raw.get("canvas")
            if canvas is not None:
                if not isinstance(canvas, dict) or set(canvas) != {"width", "height"}:
                    raise ValueError("canvas must contain width and height")
                canvas_w = _positive_int(canvas["width"], "canvas.width")
                canvas_h = _positive_int(canvas["height"], "canvas.height")
                if (canvas_w, canvas_h) != (cw, ch):
                    raise ValueError(
                        f"canvas must match sequence size {cw}x{ch}"
                    )
            proxy = raw.get("proxy")
            proxy_size = None
            if proxy is not None:
                if not isinstance(proxy, dict) or set(proxy) != {"width", "height"}:
                    raise ValueError("proxy must contain width and height")
                proxy_size = (
                    _positive_int(proxy["width"], "proxy.width"),
                    _positive_int(proxy["height"], "proxy.height"),
                )
                if proxy_size[0] > 16384 or proxy_size[1] > 16384:
                    raise ValueError("proxy dimensions are too large")
            normalized_raw = raw.get("normalized")
            pixel_raw = raw.get("pixel")
            if normalized_raw is None and pixel_raw is None:
                raise ValueError("geometry requires normalized or pixel")
            normalized = None
            if normalized_raw is not None:
                normalized = _normalized_rect(
                    normalized_raw, "geometry.normalized"
                )
            if pixel_raw is not None:
                pixel = _rect_values(pixel_raw, "geometry.pixel")
                ref_w, ref_h = proxy_size if proxy_size else (cw, ch)
                from_pixel = pixel_to_normalized(pixel, ref_w, ref_h)
                if normalized is None:
                    normalized = from_pixel
                else:
                    expected = normalized_to_pixel(normalized, ref_w, ref_h)
                    tolerance = max(0.05, max(ref_w, ref_h) * 1e-5)
                    for field in ("x", "y", "width", "height"):
                        if abs(expected[field] - pixel[field]) > tolerance:
                            raise ValueError(
                                f"geometry.normalized and geometry.pixel "
                                f"disagree on {field}"
                            )
            if normalized is None:
                raise ValueError("geometry requires normalized or pixel")
            geometry = {
                "normalized": normalized,
                "pixel": normalized_to_pixel(normalized, cw, ch),
                "canvas": {"width": cw, "height": ch},
            }
            if proxy_size is not None:
                geometry["proxy"] = {
                    "width": proxy_size[0],
                    "height": proxy_size[1],
                    "pixel": normalized_to_pixel(
                        normalized, proxy_size[0], proxy_size[1]
                    ),
                }
            return geometry
        except ValueError as exc:
            raise LiveError(400, "invalid_geometry", str(exc)) from exc

    def _parse_annotation_transform(self, raw) -> dict | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise LiveError(
                400, "invalid_geometry", "transform must be a JSON object"
            )
        unknown = sorted(
            set(raw) - {"crop", "rotation", "scale", "fit", "x", "y", "reframe"}
        )
        if unknown:
            raise LiveError(
                400,
                "invalid_geometry",
                "Unknown transform field(s): " + ", ".join(unknown),
            )
        try:
            crop = _crop_tuple(raw.get("crop", (0, 0, 1, 1)))
            rotation = _finite(raw.get("rotation", 0.0), "rotation")
            scale = _finite(raw.get("scale", 1.0), "scale")
            if scale <= 0:
                raise ValueError("scale must be positive")
            fit = raw.get("fit", "contain")
            if fit not in ("contain", "cover", "stretch"):
                raise ValueError("fit must be contain, cover or stretch")
            x = _finite(raw.get("x", 0.5), "x")
            y = _finite(raw.get("y", 0.5), "y")
            reframe_raw = raw.get("reframe")
            reframe = None
            if reframe_raw is not None:
                reframe = _normalized_rect(reframe_raw, "reframe")
                if (
                    crop != (0.0, 0.0, 1.0, 1.0)
                    or rotation != 0.0
                    or scale != 1.0
                    or fit != "contain"
                    or x != 0.5
                    or y != 0.5
                ):
                    raise ValueError(
                        "reframe cannot be combined with crop, rotation, "
                        "scale, fit, x or y"
                    )
        except ValueError as exc:
            raise LiveError(400, "invalid_geometry", str(exc)) from exc
        return {
            "crop": [crop[0], crop[1], crop[2], crop[3]],
            "rotation": rotation,
            "scale": scale,
            "fit": fit,
            "x": x,
            "y": y,
            "reframe": reframe,
        }

    def _resolve_annotation_object(self, project, seq, body: dict, frame: int):
        raw = body.get("object")
        label = body.get("label")

        def clean_label(value):
            if value is None:
                return None
            if not isinstance(value, str) or len(value) > 200:
                raise LiveError(
                    400,
                    "invalid_object",
                    "label must be a string of at most 200 characters",
                )
            stripped = value.strip()
            return stripped or None

        label = clean_label(label)
        if raw is None or raw == "canvas":
            pair = self._topmost_active(seq, frame, "video")
            if raw == "canvas" or pair is None:
                return (
                    {
                        "kind": "canvas",
                        "id": None,
                        "track": None,
                        "label": label or "canvas",
                    },
                    pair,
                )
            track, clip = pair
            return (
                {
                    "kind": "clip",
                    "id": clip.id,
                    "track": track.id,
                    "label": label or clip.id,
                },
                pair,
            )
        if isinstance(raw, str):
            raw = {"kind": "clip", "id": raw}
        if not isinstance(raw, dict):
            raise LiveError(
                400, "invalid_object", "object must be clip, track, canvas or an id"
            )
        unknown = sorted(set(raw) - {"kind", "id", "track", "label"})
        if unknown:
            raise LiveError(
                400,
                "invalid_object",
                "Unknown object field(s): " + ", ".join(unknown),
            )
        kind = raw.get("kind")
        object_label = label if label is not None else clean_label(raw.get("label"))
        if kind == "canvas":
            if raw.get("id") not in (None, ""):
                raise LiveError(
                    400, "invalid_object", "A canvas object cannot have an id"
                )
            pair = self._topmost_active(seq, frame, "video")
            return (
                {
                    "kind": "canvas",
                    "id": None,
                    "track": None,
                    "label": object_label or "canvas",
                },
                pair,
            )
        if kind not in ("clip", "track"):
            raise LiveError(
                400, "invalid_object", "object.kind must be clip, track or canvas"
            )
        ident = raw.get("id")
        if not isinstance(ident, str) or not ident or len(ident) > 128:
            raise LiveError(
                400, "invalid_object", "object.id must be a non-empty string"
            )
        if kind == "track":
            if raw.get("track") not in (None, ident):
                raise LiveError(
                    400, "invalid_object", "track object id and track must match"
                )
            track = next((item for item in seq.tracks if item.id == ident), None)
            if track is None:
                raise LiveError(
                    404, "unknown_track", f"Unknown track: {ident}"
                )
            clip = self._active_clip(seq, track, frame)
            pair = (track, clip) if clip is not None else None
            return (
                {
                    "kind": "track",
                    "id": track.id,
                    "track": track.id,
                    "label": object_label or track.id,
                },
                pair,
            )
        track_id = raw.get("track")
        if track_id is not None and not isinstance(track_id, str):
            raise LiveError(400, "invalid_object", "object.track must be a string")
        pair = _find_clip_in_sequence(seq, track_id, ident)
        if pair is None:
            raise LiveError(404, "unknown_clip", f"Unknown clip: {ident}")
        track, clip = pair
        return (
            {
                "kind": "clip",
                "id": clip.id,
                "track": track.id,
                "label": object_label or clip.id,
            },
            pair,
        )

    def _transform_doc(self, settings: dict) -> dict:
        return {
            "crop": [float(value) for value in settings["crop"]],
            "rotation": float(settings["rotation"]),
            "scale": float(settings["scale"]),
            "fit": settings["fit"],
            "x": float(settings["x"]),
            "y": float(settings["y"]),
            "reframe": _copy(settings.get("reframe")),
        }

    def _annotation_source(
        self,
        project,
        seq,
        frame: int,
        normalized_rect: dict,
        pair,
        override: dict | None,
    ):
        source_time = None
        source = None
        used_transform = None
        if pair is None:
            return source, source_time, used_transform
        track, clip = pair
        if clip.span.start <= frame <= clip.span.end:
            try:
                seconds = clip.map_time(frame, seq.fps)
                source_time = {
                    "rational": str(seconds),
                    "seconds": float(seconds),
                }
            except ValueError:
                source_time = None
        if track.kind != "video":
            return source, source_time, used_transform
        info = self._clip_source_info(project, seq, clip)
        if info is None:
            return source, source_time, used_transform
        if override is not None:
            settings = {
                "crop": tuple(override["crop"]),
                "rotation": override["rotation"],
                "scale": override["scale"],
                "fit": override["fit"],
                "x": override["x"],
                "y": override["y"],
                "reframe": override.get("reframe"),
            }
        else:
            settings = self._picture_settings_at(clip, frame)
        try:
            mapped = map_geometry(
                normalized_rect,
                from_space="canvas_norm",
                to_space="source_norm",
                canvas_size=(seq.width, seq.height),
                source_size=(info["width"], info["height"]),
                crop=settings["crop"],
                rotation=settings["rotation"],
                scale=settings["scale"],
                fit=settings["fit"],
                position=(settings["x"], settings["y"]),
                reframe=settings.get("reframe"),
            )
        except ValueError as exc:
            raise LiveError(
                400,
                "invalid_geometry",
                f"Could not map annotation to source coordinates: {exc}",
            ) from exc
        rect = mapped["rect"]
        source_w, source_h = info["width"], info["height"]
        eps = 1e-6
        within = (
            rect["x"] >= -eps
            and rect["y"] >= -eps
            and rect["x"] + rect["width"] <= 1 + eps
            and rect["y"] + rect["height"] <= 1 + eps
        )
        source = {
            "space": "source_norm",
            "normalized": rect,
            "pixel": {
                "x": rect["x"] * source_w,
                "y": rect["y"] * source_h,
                "width": rect["width"] * source_w,
                "height": rect["height"] * source_h,
            },
            "width": source_w,
            "height": source_h,
            "asset": clip.asset,
            "clip_id": clip.id,
            "track": track.id,
            "within_source": bool(within),
        }
        used_transform = self._transform_doc(settings)
        return source, source_time, used_transform

    def _annotation_public(self, record: dict) -> dict:
        public = _copy(record)
        public["reference"] = compact_reference(record)
        return public

    def _publish_annotation(self, action: str, record: dict) -> None:
        self.hub.publish(
            "annotation",
            revision=self.revision,
            action=action,
            annotation_id=record["id"],
            shared=True,
            annotation=self._annotation_public(record),
            reference=compact_reference(record),
        )

    def create_annotation(self, body: dict) -> dict:
        body = _require_mapping(body, "request")
        _unknown_fields(
            body,
            {
                "comment",
                "text",
                "frame",
                "span",
                "geometry",
                "object",
                "label",
                "shared",
                "client_id",
                "sequence",
                "transform",
                "expected_revision",
            },
            "annotation",
        )
        with self._annotation_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            expected = body.get("expected_revision")
            if expected is not None:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                        },
                    )
            if "comment" not in body and "text" not in body:
                raise LiveError(
                    400, "invalid_annotation", "An annotation requires a comment"
                )
            if (
                "comment" in body
                and "text" in body
                and body["comment"] != body["text"]
            ):
                raise LiveError(
                    400,
                    "invalid_annotation",
                    "Provide comment or text, not conflicting values",
                )
            comment = _parse_comment(body.get("comment", body.get("text")))
            shared = body.get("shared", False)
            if not isinstance(shared, bool):
                raise LiveError(
                    400, "invalid_annotation", "shared must be a boolean"
                )
            client_id = _parse_client_id(body.get("client_id"))
            name, seq = self._sequence_or_404(project, body.get("sequence"))
            frame, span = self._parse_annotation_span(seq, body)
            geometry = self._parse_annotation_geometry(seq, body.get("geometry"))
            object_doc, pair = self._resolve_annotation_object(
                project, seq, body, frame
            )
            override = self._parse_annotation_transform(body.get("transform"))
            source, source_time, used_transform = self._annotation_source(
                project,
                seq,
                frame,
                geometry["normalized"],
                pair,
                override,
            )
            records = self._read_annotations_file()
            if len(records) >= MAX_ANNOTATIONS:
                raise LiveError(
                    409,
                    "limit_exceeded",
                    f"Annotation store is limited to {MAX_ANNOTATIONS} records",
                )
            existing_ids = {item.get("id") for item in records}
            annotation_id = f"ann-{uuid4().hex[:12]}"
            while annotation_id in existing_ids:
                annotation_id = f"ann-{uuid4().hex[:12]}"
            record = {
                "format": DESK_ANNOTATION_FORMAT,
                "id": annotation_id,
                "sequence": name,
                "frame": frame,
                "span": span,
                "timecode": seq.timecode(frame),
                "revision": revision,
                "digest": digest,
                "created_revision": revision,
                "updated_revision": revision,
                "comment": comment,
                "object": object_doc,
                "geometry": geometry,
                "transform": used_transform,
                "transform_override": override,
                "source": source,
                "source_time": source_time,
                "shared": shared,
                "client_id": client_id,
            }
            records.append(record)
            self._write_annotations_file(records)
        if record["shared"]:
            self._publish_annotation("created", record)
        return {
            "ok": True,
            "annotation": self._annotation_public(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }

    def update_annotation(self, annotation_id: str, body: dict) -> dict:
        body = _require_mapping(body, "request")
        if not isinstance(annotation_id, str) or not IDENTIFIER.fullmatch(
            annotation_id
        ):
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        action = body.get("action", "update")
        if action not in ("update", "delete"):
            raise LiveError(
                400, "invalid_request", "action must be update or delete"
            )
        if action == "delete":
            _unknown_fields(body, {"action", "client_id"}, "annotation")
            if "client_id" in body:
                _parse_client_id(body["client_id"])
            with self._annotation_lock:
                records = self._read_annotations_file()
                index = next(
                    (
                        position
                        for position, item in enumerate(records)
                        if item.get("id") == annotation_id
                    ),
                    None,
                )
                if index is None:
                    raise LiveError(
                        404,
                        "annotation_not_found",
                        f"Unknown annotation: {annotation_id}",
                    )
                removed = records.pop(index)
                self._write_annotations_file(records)
                self.refresh()
                _, revision, digest = self._snapshot()
            if removed.get("shared"):
                self.hub.publish(
                    "annotation",
                    revision=revision,
                    action="deleted",
                    annotation_id=annotation_id,
                    shared=True,
                )
            return {
                "ok": True,
                "deleted": annotation_id,
                "annotation_id": annotation_id,
                "revision": revision,
                "digest": digest,
                "event_seq": self.hub.last_seq,
            }
        _unknown_fields(
            body,
            {
                "action",
                "comment",
                "text",
                "frame",
                "span",
                "geometry",
                "object",
                "label",
                "shared",
                "client_id",
                "sequence",
                "transform",
                "expected_revision",
            },
            "annotation",
        )
        with self._annotation_lock:
            records = self._read_annotations_file()
            index = next(
                (
                    position
                    for position, item in enumerate(records)
                    if item.get("id") == annotation_id
                ),
                None,
            )
            if index is None:
                raise LiveError(
                    404,
                    "annotation_not_found",
                    f"Unknown annotation: {annotation_id}",
                )
            existing = records[index]
            old_shared = bool(existing.get("shared"))
            self.refresh()
            project, revision, digest = self._snapshot()
            expected = body.get("expected_revision")
            if expected is not None:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                        },
                    )
            if (
                "sequence" in body
                and body["sequence"] != existing["sequence"]
            ):
                raise LiveError(
                    400,
                    "invalid_request",
                    "Annotation sequence cannot be changed",
                )
            name = existing["sequence"]
            seq = self._require_sequence(project, name)
            comment = existing["comment"]
            if "comment" in body or "text" in body:
                if (
                    "comment" in body
                    and "text" in body
                    and body["comment"] != body["text"]
                ):
                    raise LiveError(
                        400,
                        "invalid_annotation",
                        "Provide comment or text, not conflicting values",
                    )
                comment = _parse_comment(body.get("comment", body.get("text")))
            shared = existing["shared"]
            if "shared" in body:
                if not isinstance(body["shared"], bool):
                    raise LiveError(
                        400, "invalid_annotation", "shared must be a boolean"
                    )
                shared = body["shared"]
            client_id = existing.get("client_id")
            if "client_id" in body:
                client_id = _parse_client_id(body["client_id"])
            frame = existing["frame"]
            span = _copy(existing["span"])
            if "span" in body or "frame" in body:
                if "span" in body and "frame" not in body:
                    updated_frame, updated_span = self._parse_annotation_span(
                        seq, {"span": body["span"]}
                    )
                    if not (
                        updated_span["start"] <= existing["frame"] < updated_span["end"]
                    ):
                        updated_frame = updated_span["start"]
                    frame, span = updated_frame, updated_span
                else:
                    merged = {}
                    if "span" in body:
                        merged["span"] = body["span"]
                    if "frame" in body:
                        merged["frame"] = body["frame"]
                    if "span" not in body:
                        merged["span"] = {
                            "start": existing["span"]["start"],
                            "end": existing["span"]["end"],
                        }
                    frame, span = self._parse_annotation_span(seq, merged)
            geometry = existing["geometry"]
            if "geometry" in body:
                geometry = self._parse_annotation_geometry(
                    seq, body["geometry"]
                )
            override = existing.get("transform_override")
            if "transform" in body:
                override = self._parse_annotation_transform(body["transform"])
            if "object" in body or "label" in body:
                obj_body = {}
                if "object" in body:
                    obj_body["object"] = body["object"]
                else:
                    current = existing["object"]
                    if current["kind"] == "canvas":
                        obj_body["object"] = "canvas"
                    else:
                        obj_body["object"] = {
                            "kind": current["kind"],
                            "id": current.get("id"),
                            "track": current.get("track"),
                        }
                if "label" in body:
                    obj_body["label"] = body["label"]
                object_doc, pair = self._resolve_annotation_object(
                    project, seq, obj_body, frame
                )
            else:
                current = existing["object"]
                obj_ref = {
                    "kind": current["kind"],
                    "id": current.get("id"),
                    "track": current.get("track"),
                    "label": current.get("label"),
                }
                object_doc, pair = self._resolve_annotation_object(
                    project, seq, {"object": obj_ref}, frame
                )
            source, source_time, used_transform = self._annotation_source(
                project,
                seq,
                frame,
                geometry["normalized"],
                pair,
                override,
            )
            record = {
                **existing,
                "frame": frame,
                "span": span,
                "timecode": seq.timecode(frame),
                "revision": revision,
                "digest": digest,
                "updated_revision": revision,
                "comment": comment,
                "object": object_doc,
                "geometry": geometry,
                "transform": used_transform,
                "transform_override": override,
                "source": source,
                "source_time": source_time,
                "shared": shared,
                "client_id": client_id,
            }
            records[index] = record
            self._write_annotations_file(records)
        if record["shared"]:
            self._publish_annotation("updated", record)
        elif old_shared:
            self.hub.publish(
                "annotation",
                revision=revision,
                action="unshared",
                annotation_id=annotation_id,
                shared=False,
            )
        return {
            "ok": True,
            "annotation": self._annotation_public(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }

    def list_annotations(
        self,
        *,
        sequence: str | None = None,
        frame: int | None = None,
        scope: str = "all",
        client_id: str | None = None,
    ) -> dict:
        if scope not in ("all", "local", "shared"):
            raise LiveError(
                400, "invalid_query", "scope must be all, local or shared"
            )
        if frame is not None and (
            isinstance(frame, bool) or not isinstance(frame, int) or frame < 0
        ):
            raise LiveError(
                400, "invalid_frame", "frame must be a non-negative integer"
            )
        client_value = _parse_client_id(client_id)
        self.refresh()
        project, revision, digest = self._snapshot()
        name = None
        if sequence is not None:
            name, seq = self._sequence_or_404(project, sequence)
            if frame is not None and frame >= seq.duration_frames:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {frame} is outside sequence duration "
                    f"{seq.duration_frames}",
                    details={"duration_frames": seq.duration_frames},
                )
        with self._annotation_lock:
            records = self._read_annotations_file()
        selected = []
        for item in records:
            if name is not None and item.get("sequence") != name:
                continue
            if scope == "local" and item.get("shared"):
                continue
            if scope == "shared" and not item.get("shared"):
                continue
            if client_value is not None and not item.get("shared"):
                if item.get("client_id") != client_value:
                    continue
            if frame is not None:
                span = item.get("span") or {}
                if not span.get("start", 0) <= frame < span.get("end", 0):
                    continue
            selected.append(self._annotation_public(item))
        return {
            "format": DESK_ANNOTATIONS_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name or self.sequence,
            "count": len(selected),
            "annotations": selected,
            "event_seq": self.hub.last_seq,
        }

    def get_annotation(
        self, annotation_id: str, *, client_id: str | None = None
    ) -> dict:
        if not isinstance(annotation_id, str) or not IDENTIFIER.fullmatch(
            annotation_id
        ):
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        client_value = _parse_client_id(client_id)
        self.refresh()
        _, revision, digest = self._snapshot()
        with self._annotation_lock:
            records = self._read_annotations_file()
        record = next(
            (item for item in records if item.get("id") == annotation_id), None
        )
        if record is None:
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        if (
            client_value is not None
            and not record.get("shared")
            and record.get("client_id") != client_value
        ):
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        return {
            "ok": True,
            "annotation": self._annotation_public(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }


    # -- candidate edits ---------------------------------------------------

    def _parse_operations(self, raw):
        if not isinstance(raw, list) or not raw:
            raise LiveError(
                400,
                "invalid_operations",
                "operations must be a non-empty JSON array",
            )
        try:
            ops = edit.Batch.validate_python(raw)
        except ValueError as exc:
            raise LiveError(400, "invalid_operations", str(exc)) from exc
        ops_json = [op.model_dump(mode="json") for op in ops]
        return ops, ops_json

    def _candidate_title(self, value, fallback: str) -> str:
        if value is None:
            return fallback
        if not isinstance(value, str):
            raise LiveError(400, "invalid_request", "title must be a string")
        text = value.strip()
        if not text:
            raise LiveError(400, "invalid_request", "title must not be empty")
        if len(text) > 200:
            raise LiveError(
                400, "invalid_request", "title must be at most 200 characters"
            )
        return text

    def _candidate_description(self, value, fallback: str) -> str:
        if value is None:
            return fallback
        if not isinstance(value, str):
            raise LiveError(400, "invalid_request", "description must be a string")
        if len(value) > 2000:
            raise LiveError(
                400,
                "invalid_request",
                "description must be at most 2000 characters",
            )
        return value

    def _candidate_window(
        self,
        seq,
        name: str,
        ops,
        *,
        raw_window=None,
        raw_start=None,
        raw_end=None,
    ) -> FrameRange:
        if raw_window is not None and (
            raw_start is not None or raw_end is not None
        ):
            raise LiveError(
                400,
                "invalid_range",
                "Provide either window or start/end, not both",
            )
        if raw_window is not None:
            return self._resolve_window(seq, name, window=raw_window)
        if raw_start is not None or raw_end is not None:
            for label, value in (("start", raw_start), ("end", raw_end)):
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int)
                ):
                    raise LiveError(
                        400,
                        "invalid_range",
                        f"{label} must be an integer frame",
                    )
            return self._resolve_window(
                seq, name, start=raw_start, end=raw_end
            )
        if seq.duration_frames <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {name} has no timeline frames",
                details={"sequence": name},
            )
        spans, full = _operation_spans(seq, ops)
        if full or not spans:
            return FrameRange(start=0, end=seq.duration_frames)
        start = max(0, min(span.start for span in spans))
        end = min(seq.duration_frames, max(span.end for span in spans))
        if end <= start:
            raise LiveError(
                400,
                "invalid_range",
                "Candidate operations do not affect the sequence window",
            )
        return FrameRange(start=start, end=end)

    def _candidate_public(
        self, record: dict, *, current_revision: int, current_digest: str
    ) -> dict:
        public = _copy(record)
        stale = public.get("status") == "open" and (
            public.get("base_revision") != current_revision
            or public.get("base_digest") != current_digest
        )
        public["stale"] = bool(stale)
        if stale:
            public["stale_reason"] = (
                "project_changed"
                if public.get("base_revision") == current_revision
                else "revision_changed"
            )
        else:
            public["stale_reason"] = None
        public["current_revision"] = current_revision
        public["current_digest"] = current_digest
        cid = public["id"]
        public["media_urls"] = {
            "base": f"/api/desk/candidates/{cid}/media?side=base",
            "candidate": f"/api/desk/candidates/{cid}/media?side=candidate",
        }
        preview = public.get("preview")
        if isinstance(preview, dict):
            preview["stale"] = bool(stale)
            for side in ("base", "candidate"):
                meta = preview.get(side)
                if isinstance(meta, dict):
                    meta["media_url"] = (
                        f"/api/desk/candidates/{cid}/media?side={side}"
                    )
        return public

    def _publish_candidate(
        self,
        action: str,
        record: dict,
        *,
        current_revision: int,
        current_digest: str,
        include_candidate: bool = True,
        **fields,
    ) -> None:
        payload = {
            "action": action,
            "candidate_id": record["id"],
            "version": record["version"],
            "sequence": record["sequence"],
            **fields,
        }
        if include_candidate:
            payload["candidate"] = self._candidate_public(
                record,
                current_revision=current_revision,
                current_digest=current_digest,
            )
        self.hub.publish("candidate", revision=current_revision, **payload)

    def _render_candidate_side(
        self, record: dict, side: str, project, window: FrameRange
    ):
        candidate_id = record["id"]
        version = record["version"]

        def publish_progress(**fields):
            self.hub.publish(
                "candidate",
                revision=self.revision,
                action="progress",
                candidate_id=candidate_id,
                version=version,
                sequence=record["sequence"],
                side=side,
                **fields,
            )

        publish_progress(phase="start", rendered=0, total=window.length)
        directory = self._artifact_path(f"candidates/{candidate_id}")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{side}.mp4"
        temp = directory / f".{side}.{uuid4().hex}.tmp.mp4"
        stats = {"hits": 0, "misses": 0}

        def on_progress(payload):
            publish_progress(
                phase=str(payload.get("phase") or "progress"),
                rendered=payload.get("rendered"),
                total=payload.get("total", window.length),
            )

        try:
            rendered_plan = render_media(
                project,
                record["sequence"],
                temp,
                root=self.root,
                window=window,
                preview=True,
                stats=stats,
                overwrite=True,
                progress=on_progress,
            )
            os.replace(temp, target)
        except Exception as exc:
            try:
                temp.unlink()
            except OSError:
                pass
            return None, f"{type(exc).__name__}: {exc}"
        etag = _sha256_text(
            f"{candidate_id}:{version}:{side}:{window.start}:{window.end}"
        )[:32]
        meta = {
            "file": f"candidates/{candidate_id}/{side}.mp4",
            "bytes": target.stat().st_size,
            "etag": etag,
            "width": rendered_plan.width,
            "height": rendered_plan.height,
            "window": _json_range(window),
            "revision": project.revision,
            "digest": _digest_of_project(project),
            "version": version,
        }
        publish_progress(
            phase="complete", rendered=window.length, total=window.length
        )
        return meta, None

    def _render_candidate_previews(
        self, record: dict, base_project, candidate_project
    ) -> None:
        window = FrameRange(
            start=record["window"]["start"], end=record["window"]["end"]
        )
        preview = {
            "status": "pending",
            "base": None,
            "candidate": None,
            "error": None,
        }
        record["preview"] = preview
        errors = []
        for side, project in (
            ("base", base_project),
            ("candidate", candidate_project),
        ):
            meta, error = self._render_candidate_side(
                record, side, project, window
            )
            if meta is not None:
                preview[side] = meta
            if error:
                errors.append(f"{side}: {error}")
        if errors:
            preview["status"] = "error"
            preview["error"] = "; ".join(errors)
        else:
            preview["status"] = "ready"

    def create_candidate(self, body: dict) -> dict:
        body = _require_mapping(body, "request")
        _unknown_fields(
            body,
            {
                "title",
                "description",
                "operations",
                "expected_revision",
                "window",
                "start",
                "end",
                "sequence",
                "render",
            },
            "candidate",
        )
        render = body.get("render", True)
        if not isinstance(render, bool):
            raise LiveError(400, "invalid_request", "render must be a boolean")
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            expected = body.get("expected_revision")
            if expected is None:
                expected = revision
            else:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                            "reason": "expected_revision_mismatch",
                        },
                    )
            if len(self._candidates) >= MAX_CANDIDATES:
                raise LiveError(
                    409,
                    "limit_exceeded",
                    f"Candidate store is limited to {MAX_CANDIDATES} records",
                )
            if "operations" not in body:
                raise LiveError(
                    400, "invalid_operations", "operations is required"
                )
            ops, ops_json = self._parse_operations(body["operations"])
            name, seq = self._sequence_or_404(project, body.get("sequence"))
            try:
                projected = edit.apply(project, *ops, root=self.root)
            except ValueError as exc:
                raise LiveError(400, "invalid_operations", str(exc)) from exc
            changed = projected != project
            window = self._candidate_window(
                seq,
                name,
                ops,
                raw_window=body.get("window"),
                raw_start=body.get("start"),
                raw_end=body.get("end"),
            )
            kinds = [op.op for op in ops]
            title = self._candidate_title(
                body.get("title"), f"Edit ({', '.join(kinds)})"
            )
            description = self._candidate_description(
                body.get("description"), ""
            )
            candidate_id = f"cand-{uuid4().hex[:12]}"
            while candidate_id in self._candidates:
                candidate_id = f"cand-{uuid4().hex[:12]}"
            record = {
                "format": DESK_CANDIDATE_FORMAT,
                "id": candidate_id,
                "sequence": name,
                "title": title,
                "description": description,
                "version": 1,
                "base_revision": revision,
                "base_digest": digest,
                "expected_revision": expected,
                "operations": ops_json,
                "operation_kinds": kinds,
                "changed": changed,
                "window": _json_range(window),
                "status": "open",
                "accepted_revision": None,
                "accepted_digest": None,
                "resolution": None,
                "created_revision": revision,
                "preview": {
                    "status": "pending" if render else "not_rendered",
                    "base": None,
                    "candidate": None,
                    "error": None,
                },
            }
            self._candidates[candidate_id] = record
            self._save_candidates_file()
            self._publish_candidate(
                "created",
                record,
                current_revision=revision,
                current_digest=digest,
            )
            if render:
                self._render_candidate_previews(record, project, projected)
                self._save_candidates_file()
                self.refresh()
                current_revision = self.revision
                current_digest = self.digest
                action = (
                    "ready"
                    if record["preview"]["status"] == "ready"
                    else "preview_error"
                )
                self._publish_candidate(
                    action,
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                public = self._candidate_public(
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                return {
                    "ok": True,
                    "candidate": public,
                    "revision": current_revision,
                    "digest": current_digest,
                    "event_seq": self.hub.last_seq,
                }
            public = self._candidate_public(
                record,
                current_revision=self.revision,
                current_digest=self.digest,
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": self.revision,
                "digest": self.digest,
                "event_seq": self.hub.last_seq,
            }

    def _fine_tune_candidate(self, candidate_id: str, body: dict) -> dict:
        _unknown_fields(
            body,
            {
                "action",
                "operations",
                "window",
                "start",
                "end",
                "title",
                "description",
                "expected_revision",
                "rebase",
                "render",
                "client_id",
            },
            "candidate",
        )
        if not any(
            field in body
            for field in ("operations", "window", "start", "end", "title", "description")
        ):
            raise LiveError(
                400,
                "invalid_request",
                "fine_tune requires operations, window, title or description",
            )
        rebase = body.get("rebase", False)
        if not isinstance(rebase, bool):
            raise LiveError(400, "invalid_request", "rebase must be a boolean")
        render = body.get("render", True)
        if not isinstance(render, bool):
            raise LiveError(400, "invalid_request", "render must be a boolean")
        client_id = None
        if "client_id" in body:
            client_id = _parse_client_id(body["client_id"])
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            record = self._candidates.get(candidate_id)
            if record is None:
                raise LiveError(
                    404,
                    "candidate_not_found",
                    f"Unknown candidate: {candidate_id}",
                )
            if record.get("status") != "open":
                raise LiveError(
                    409,
                    "candidate_closed",
                    f"Candidate {candidate_id} is {record.get('status')}",
                    details={
                        "candidate_id": candidate_id,
                        "status": record.get("status"),
                        "accepted_revision": record.get("accepted_revision"),
                    },
                )
            expected = body.get("expected_revision")
            if expected is not None:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                            "candidate_id": candidate_id,
                        },
                    )
            stale = (
                record.get("base_revision") != revision
                or record.get("base_digest") != digest
            )
            if stale and not rebase:
                raise LiveError(
                    409,
                    "stale_preview",
                    f"Candidate {candidate_id} is stale; fine-tune with "
                    "rebase=true to preview against the current revision",
                    details={
                        "candidate_id": candidate_id,
                        "base_revision": record.get("base_revision"),
                        "current_revision": revision,
                        "base_digest": record.get("base_digest"),
                        "current_digest": digest,
                        "rebase_required": True,
                    },
                )
            ops_source = (
                body["operations"]
                if "operations" in body
                else record["operations"]
            )
            ops, ops_json = self._parse_operations(ops_source)
            name, seq = self._sequence_or_404(project, record["sequence"])
            try:
                projected = edit.apply(project, *ops, root=self.root)
            except ValueError as exc:
                if stale:
                    raise LiveError(
                        409,
                        "rebase_failed",
                        str(exc),
                        details={
                            "candidate_id": candidate_id,
                            "base_revision": record.get("base_revision"),
                            "current_revision": revision,
                        },
                    ) from exc
                raise LiveError(400, "invalid_operations", str(exc)) from exc
            changed = projected != project
            has_window_fields = any(
                field in body for field in ("window", "start", "end")
            )
            if has_window_fields:
                window = self._candidate_window(
                    seq,
                    name,
                    ops,
                    raw_window=body.get("window"),
                    raw_start=body.get("start"),
                    raw_end=body.get("end"),
                )
            elif "operations" in body:
                window = self._candidate_window(seq, name, ops)
            else:
                window = self._resolve_window(
                    seq,
                    name,
                    window={
                        "start": record["window"]["start"],
                        "end": record["window"]["end"],
                    },
                )
            title = record["title"]
            if "title" in body:
                title = self._candidate_title(body["title"], title)
            description = record["description"]
            if "description" in body:
                description = self._candidate_description(
                    body["description"], description
                )
            record.update(
                {
                    "version": int(record.get("version", 1)) + 1,
                    "base_revision": revision,
                    "base_digest": digest,
                    "expected_revision": revision,
                    "operations": ops_json,
                    "operation_kinds": [op.op for op in ops],
                    "changed": changed,
                    "window": _json_range(window),
                    "title": title,
                    "description": description,
                    "preview": {
                        "status": "pending" if render else "not_rendered",
                        "base": None,
                        "candidate": None,
                        "error": None,
                    },
                }
            )
            if client_id is not None:
                record["last_client_id"] = client_id
            self._save_candidates_file()
            self._publish_candidate(
                "updated",
                record,
                current_revision=revision,
                current_digest=digest,
            )
            if render:
                self._render_candidate_previews(record, project, projected)
                self._save_candidates_file()
                self.refresh()
                current_revision = self.revision
                current_digest = self.digest
                action = (
                    "ready"
                    if record["preview"]["status"] == "ready"
                    else "preview_error"
                )
                self._publish_candidate(
                    action,
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                public = self._candidate_public(
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                return {
                    "ok": True,
                    "candidate": public,
                    "revision": current_revision,
                    "digest": current_digest,
                    "event_seq": self.hub.last_seq,
                }
            public = self._candidate_public(
                record,
                current_revision=self.revision,
                current_digest=self.digest,
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": self.revision,
                "digest": self.digest,
                "event_seq": self.hub.last_seq,
            }

    def _accept_candidate(self, candidate_id: str, body: dict) -> dict:
        _unknown_fields(
            body, {"action", "expected_revision", "client_id"}, "candidate"
        )
        if body.get("expected_revision") is None:
            raise LiveError(
                400,
                "invalid_request",
                "expected_revision is required to accept a candidate",
            )
        expected = body["expected_revision"]
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise LiveError(
                400, "invalid_request", "expected_revision must be an integer"
            )
        client_id = _parse_client_id(body.get("client_id"))
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            record = self._candidates.get(candidate_id)
            if record is None:
                raise LiveError(
                    404,
                    "candidate_not_found",
                    f"Unknown candidate: {candidate_id}",
                )
            if record.get("status") != "open":
                raise LiveError(
                    409,
                    "candidate_closed",
                    f"Candidate {candidate_id} is {record.get('status')}",
                    details={
                        "candidate_id": candidate_id,
                        "status": record.get("status"),
                        "accepted_revision": record.get("accepted_revision"),
                    },
                )
            if expected != revision:
                raise LiveError(
                    409,
                    "revision_conflict",
                    f"Expected revision {expected}, current revision is {revision}",
                    details={
                        "expected_revision": expected,
                        "current_revision": revision,
                        "candidate_id": candidate_id,
                        "base_revision": record.get("base_revision"),
                        "reason": "expected_revision_mismatch",
                    },
                )
            if (
                record.get("base_revision") != revision
                or record.get("base_digest") != digest
            ):
                raise LiveError(
                    409,
                    "stale_preview",
                    f"Candidate {candidate_id} was previewed against revision "
                    f"{record.get('base_revision')}; current revision is {revision}",
                    details={
                        "candidate_id": candidate_id,
                        "base_revision": record.get("base_revision"),
                        "current_revision": revision,
                        "base_digest": record.get("base_digest"),
                        "current_digest": digest,
                        "rebase_required": True,
                    },
                )
            try:
                ops = edit.Batch.validate_python(record["operations"])
            except ValueError as exc:
                raise LiveError(
                    409,
                    "operation_conflict",
                    f"Stored candidate operations no longer validate: {exc}",
                    details={"candidate_id": candidate_id},
                ) from exc
            try:
                committed = self.store.commit(*ops, expected=expected)
            except ConflictError as exc:
                raise LiveError(
                    409,
                    "revision_conflict",
                    str(exc),
                    details={
                        "expected_revision": expected,
                        "candidate_id": candidate_id,
                    },
                ) from exc
            except ValueError as exc:
                raise LiveError(
                    409,
                    "operation_conflict",
                    str(exc),
                    details={
                        "candidate_id": candidate_id,
                        "expected_revision": expected,
                    },
                ) from exc
            self.refresh()
            current_revision = self.revision
            current_digest = self.digest
            record["status"] = "accepted"
            record["accepted_revision"] = committed.revision
            record["accepted_digest"] = _digest_of_project(committed)
            record["resolution"] = {
                "action": "accept",
                "expected_revision": expected,
                "revision": committed.revision,
                "client_id": client_id,
                "changed": bool(record.get("changed")),
            }
            self._save_candidates_file()
            public = self._candidate_public(
                record,
                current_revision=current_revision,
                current_digest=current_digest,
            )
            self.hub.publish(
                "candidate",
                revision=current_revision,
                action="accepted",
                candidate_id=candidate_id,
                version=record["version"],
                sequence=record["sequence"],
                candidate=public,
                committed_revision=committed.revision,
                changed=bool(record.get("changed")),
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": committed.revision,
                "digest": current_digest,
                "changed": bool(record.get("changed")),
                "event_seq": self.hub.last_seq,
            }

    def _reject_candidate(self, candidate_id: str, body: dict) -> dict:
        _unknown_fields(
            body,
            {"action", "reason", "client_id", "expected_revision"},
            "candidate",
        )
        reason = body.get("reason")
        if reason is not None:
            if not isinstance(reason, str) or len(reason) > 500:
                raise LiveError(
                    400,
                    "invalid_request",
                    "reason must be a string of at most 500 characters",
                )
        client_id = _parse_client_id(body.get("client_id"))
        expected = body.get("expected_revision")
        if expected is not None and (
            isinstance(expected, bool) or not isinstance(expected, int)
        ):
            raise LiveError(
                400, "invalid_request", "expected_revision must be an integer"
            )
        with self._render_lock:
            self.refresh()
            _, revision, digest = self._snapshot()
            record = self._candidates.get(candidate_id)
            if record is None:
                raise LiveError(
                    404,
                    "candidate_not_found",
                    f"Unknown candidate: {candidate_id}",
                )
            if record.get("status") != "open":
                raise LiveError(
                    409,
                    "candidate_closed",
                    f"Candidate {candidate_id} is {record.get('status')}",
                    details={
                        "candidate_id": candidate_id,
                        "status": record.get("status"),
                        "accepted_revision": record.get("accepted_revision"),
                    },
                )
            record["status"] = "rejected"
            record["resolution"] = {
                "action": "reject",
                "reason": reason,
                "client_id": client_id,
                "expected_revision": expected,
                "revision": revision,
            }
            self._save_candidates_file()
            public = self._candidate_public(
                record,
                current_revision=revision,
                current_digest=digest,
            )
            self.hub.publish(
                "candidate",
                revision=revision,
                action="rejected",
                candidate_id=candidate_id,
                version=record["version"],
                sequence=record["sequence"],
                candidate=public,
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": revision,
                "digest": digest,
                "event_seq": self.hub.last_seq,
            }

    def candidate_action(self, candidate_id: str, body: dict) -> dict:
        body = _require_mapping(body, "request")
        if not isinstance(candidate_id, str) or not IDENTIFIER.fullmatch(
            candidate_id
        ):
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        action = body.get("action")
        if not isinstance(action, str) or not action:
            raise LiveError(
                400, "invalid_request", "Candidate action is required"
            )
        if action == "accept":
            return self._accept_candidate(candidate_id, body)
        if action == "reject":
            return self._reject_candidate(candidate_id, body)
        if action in ("fine_tune", "fine-tune"):
            return self._fine_tune_candidate(candidate_id, body)
        raise LiveError(
            400,
            "invalid_request",
            "action must be accept, reject or fine_tune",
        )

    def candidate_media(self, candidate_id: str, side: str | None) -> dict:
        if side not in ("base", "candidate"):
            raise LiveError(
                400, "invalid_query", "side must be base or candidate"
            )
        if not isinstance(candidate_id, str) or not IDENTIFIER.fullmatch(
            candidate_id
        ):
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        record = self._candidates.get(candidate_id)
        if record is None:
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        preview = record.get("preview") or {}
        meta = preview.get(side)
        if not isinstance(meta, dict):
            raise LiveError(
                404,
                "preview_not_ready",
                f"Candidate {side} preview is not rendered",
                details={
                    "candidate_id": candidate_id,
                    "side": side,
                    "status": preview.get("status"),
                },
            )
        relative = meta.get("file")
        if not isinstance(relative, str):
            raise LiveError(
                404,
                "preview_not_ready",
                f"Candidate {side} preview is not rendered",
                details={"candidate_id": candidate_id, "side": side},
            )
        try:
            resolved = self._artifact_path(relative).resolve(strict=True)
        except (OSError, LiveError) as exc:
            raise LiveError(
                404,
                "preview_not_ready",
                f"Candidate {side} preview file is missing",
                details={"candidate_id": candidate_id, "side": side},
            ) from exc
        if not resolved.is_relative_to(self.session_dir.resolve()):
            raise LiveError(
                403, "path_escape", "Preview path escapes the session root"
            )
        return {
            "path": resolved,
            "bytes": resolved.stat().st_size,
            "etag": meta["etag"],
            "content_type": "video/mp4",
            "cache_key": f"{candidate_id}:{side}:v{record.get('version', 1)}",
            "sequence": record["sequence"],
            "window": _copy(meta["window"]),
            "revision": meta["revision"],
            "digest": meta["digest"],
            "width": meta.get("width"),
            "height": meta.get("height"),
            "candidate_id": candidate_id,
            "side": side,
            "version": record.get("version", 1),
        }

    def list_candidates(
        self, *, status: str | None = None, sequence: str | None = None
    ) -> dict:
        if status is not None and status not in (
            "open",
            "accepted",
            "rejected",
        ):
            raise LiveError(
                400, "invalid_query", "status must be open, accepted or rejected"
            )
        self.refresh()
        project, revision, digest = self._snapshot()
        name = None
        if sequence is not None:
            name, _ = self._sequence_or_404(project, sequence)
        selected = []
        for record in self._candidates.values():
            if status is not None and record.get("status") != status:
                continue
            if name is not None and record.get("sequence") != name:
                continue
            selected.append(
                self._candidate_public(
                    record,
                    current_revision=revision,
                    current_digest=digest,
                )
            )
        return {
            "format": DESK_CANDIDATES_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name or self.sequence,
            "count": len(selected),
            "candidates": selected,
            "event_seq": self.hub.last_seq,
        }

    def get_candidate(self, candidate_id: str) -> dict:
        if not isinstance(candidate_id, str) or not IDENTIFIER.fullmatch(
            candidate_id
        ):
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        self.refresh()
        _, revision, digest = self._snapshot()
        record = self._candidates.get(candidate_id)
        if record is None:
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        return {
            "ok": True,
            "candidate": self._candidate_public(
                record,
                current_revision=revision,
                current_digest=digest,
            ),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }


    # -- handoffs ----------------------------------------------------------

    def _party_doc(self, value, label: str) -> dict:
        if isinstance(value, str):
            ident = value.strip()
            if not ident or len(ident) > 80:
                raise LiveError(
                    400,
                    "invalid_handoff",
                    f"{label} must be a non-empty party id of at most 80 characters",
                )
            role = "agent" if "agent" in ident.lower() else "human"
            return {"id": ident, "role": role, "name": ident}
        if not isinstance(value, dict):
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label} must be a party id or object",
            )
        unknown = sorted(set(value) - {"id", "role", "name"})
        if unknown:
            raise LiveError(
                400,
                "invalid_handoff",
                f"Unknown {label} field(s): " + ", ".join(unknown),
            )
        ident = value.get("id")
        if not isinstance(ident, str) or not ident.strip() or len(ident) > 80:
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label}.id must be a non-empty string of at most 80 characters",
            )
        ident = ident.strip()
        name = value.get("name", ident)
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label}.name must be a non-empty string of at most 120 characters",
            )
        role = value.get("role")
        if role is None:
            role = "agent" if "agent" in f"{ident} {name}".lower() else "human"
        if role not in ("human", "agent", "reviewer", "editor", "other"):
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label}.role must be human, agent, reviewer, editor or other",
            )
        return {"id": ident, "role": role, "name": name.strip()}

    def create_handoff(self, body: dict) -> dict:
        body = _require_mapping(body, "request")
        _unknown_fields(
            body,
            {
                "from",
                "to",
                "note",
                "direction",
                "sequence",
                "frame",
                "playhead",
                "span",
                "annotations",
                "reply_to",
                "client_id",
            },
            "handoff",
        )
        if "from" not in body or "to" not in body:
            raise LiveError(
                400, "invalid_handoff", "Handoff requires from and to parties"
            )
        from_doc = self._party_doc(body["from"], "from")
        to_doc = self._party_doc(body["to"], "to")
        direction = body.get("direction")
        if direction is not None:
            if direction not in ("human_to_agent", "agent_to_human"):
                raise LiveError(
                    400,
                    "invalid_handoff",
                    "direction must be human_to_agent or agent_to_human",
                )
        elif from_doc["role"] == "agent" and to_doc["role"] == "human":
            direction = "agent_to_human"
        elif from_doc["role"] == "human" and to_doc["role"] == "agent":
            direction = "human_to_agent"
        elif to_doc["role"] == "agent":
            direction = "human_to_agent"
        elif from_doc["role"] == "agent":
            direction = "agent_to_human"
        else:
            raise LiveError(
                400,
                "invalid_handoff",
                "direction is required when neither party has a human or agent role",
            )
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > 4000:
            raise LiveError(
                400,
                "invalid_handoff",
                "note must be a string of at most 4000 characters",
            )
        if "client_id" in body:
            _parse_client_id(body["client_id"])
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, body.get("sequence"))
        duration = seq.duration_frames
        frame_raw = body.get("frame")
        playhead_raw = body.get("playhead")
        frame = None
        if frame_raw is not None:
            if isinstance(frame_raw, bool) or not isinstance(frame_raw, int):
                raise LiveError(
                    400, "invalid_frame", "frame must be an integer"
                )
            frame = frame_raw
        if playhead_raw is not None:
            if isinstance(playhead_raw, dict):
                unknown = sorted(set(playhead_raw) - {"frame"})
                if unknown:
                    raise LiveError(
                        400,
                        "invalid_handoff",
                        "Unknown playhead field(s): " + ", ".join(unknown),
                    )
                playhead_frame = playhead_raw.get("frame")
            elif isinstance(playhead_raw, int) and not isinstance(
                playhead_raw, bool
            ):
                playhead_frame = playhead_raw
            else:
                raise LiveError(
                    400,
                    "invalid_frame",
                    "playhead must be a frame integer or object with frame",
                )
            if isinstance(playhead_frame, bool) or not isinstance(
                playhead_frame, int
            ):
                raise LiveError(
                    400, "invalid_frame", "playhead.frame must be an integer"
                )
            if frame is not None and frame != playhead_frame:
                raise LiveError(
                    400,
                    "invalid_frame",
                    "frame and playhead.frame must agree",
                )
            frame = playhead_frame
        if frame is None:
            frame = 0
        if frame < 0 or (duration > 0 and frame >= duration):
            raise LiveError(
                400,
                "frame_out_of_range",
                f"Frame {frame} is outside sequence duration {duration}",
                details={"duration_frames": duration},
            )
        if duration == 0 and frame != 0:
            raise LiveError(
                400,
                "frame_out_of_range",
                "An empty sequence only accepts playhead frame 0",
            )
        playhead_doc = {
            "frame": frame,
            "timecode": seq.timecode(frame),
            "time_seconds": float(frame / seq.fps),
        }
        selection_doc = None
        if duration > 0:
            selection_doc = self.selection(frame=frame, sequence=name)
        span_doc = None
        if "span" in body and body["span"] is not None:
            raw_span = body["span"]
            if not isinstance(raw_span, dict):
                raise LiveError(
                    400,
                    "invalid_span",
                    "span must be an object with start and end",
                )
            unknown = sorted(set(raw_span) - {"start", "end"})
            if unknown:
                raise LiveError(
                    400,
                    "invalid_span",
                    "Unknown span field(s): " + ", ".join(unknown),
                )
            start = raw_span.get("start")
            end = raw_span.get("end")
            for label, value in (("start", start), ("end", end)):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise LiveError(
                        400,
                        "invalid_span",
                        f"span.{label} must be an integer frame",
                    )
            if start < 0 or end <= start or end > duration:
                raise LiveError(
                    400,
                    "invalid_span",
                    "span must satisfy 0 <= start < end <= sequence duration",
                )
            span_doc = {"start": start, "end": end, "length": end - start}
        with self._annotation_lock:
            annotations = self._read_annotations_file()
        annotation_map = {item["id"]: item for item in annotations}
        references = []
        if "annotations" in body:
            raw_ids = body["annotations"]
            if not isinstance(raw_ids, list):
                raise LiveError(
                    400,
                    "invalid_handoff",
                    "annotations must be an array of annotation ids",
                )
            seen = set()
            for value in raw_ids:
                if not isinstance(value, str) or not value:
                    raise LiveError(
                        400,
                        "invalid_handoff",
                        "annotation ids must be non-empty strings",
                    )
                if value in seen:
                    continue
                seen.add(value)
                item = annotation_map.get(value)
                if item is None:
                    raise LiveError(
                        400,
                        "unknown_annotation",
                        f"Unknown annotation: {value}",
                        details={"annotation_id": value},
                    )
                if not item.get("shared"):
                    raise LiveError(
                        400,
                        "annotation_not_shared",
                        f"Annotation {value} is local and has not been shared",
                        details={"annotation_id": value},
                    )
                references.append(compact_reference(item))
        else:
            references = [
                compact_reference(item)
                for item in annotations
                if item.get("shared") and item.get("sequence") == name
            ]
        open_candidates = []
        for candidate in self._candidates.values():
            if candidate.get("status") != "open":
                continue
            if candidate.get("sequence") != name:
                continue
            public = self._candidate_public(
                candidate,
                current_revision=revision,
                current_digest=digest,
            )
            open_candidates.append(
                {
                    "id": public["id"],
                    "title": public.get("title"),
                    "version": public.get("version"),
                    "base_revision": public.get("base_revision"),
                    "changed": public.get("changed"),
                    "operation_kinds": _copy(public.get("operation_kinds", [])),
                    "stale": public.get("stale", False),
                    "window": _copy(public.get("window")),
                    "media_urls": _copy(public.get("media_urls")),
                }
            )
        reply_to = body.get("reply_to")
        if reply_to is not None and not isinstance(reply_to, str):
            raise LiveError(
                400, "invalid_handoff", "reply_to must be a handoff id string"
            )
        with self._handoff_lock:
            records = self._read_handoffs_file()
            if reply_to is not None and not any(
                item.get("id") == reply_to for item in records
            ):
                raise LiveError(
                    400,
                    "unknown_handoff",
                    f"Unknown handoff: {reply_to}",
                )
            if len(records) >= MAX_HANDOFFS:
                raise LiveError(
                    409,
                    "limit_exceeded",
                    f"Handoff store is limited to {MAX_HANDOFFS} records",
                )
            used = []
            for item in records:
                match = HANDOFF_ID.fullmatch(str(item.get("id", "")))
                if match:
                    used.append(int(match.group(1)))
            handoff_id = f"handoff-{max(used, default=0) + 1}"
            record = {
                "format": DESK_HANDOFF_FORMAT,
                "id": handoff_id,
                "sequence": name,
                "direction": direction,
                "from": from_doc,
                "to": to_doc,
                "note": note,
                "reply_to": reply_to,
                "revision": revision,
                "digest": digest,
                "playhead": playhead_doc,
                "selection": selection_doc,
                "span": span_doc,
                "annotations": references,
                "candidates": open_candidates,
            }
            records.append(record)
            self._write_handoffs_file(records)
        self.hub.publish(
            "handoff",
            revision=revision,
            action="created",
            handoff_id=handoff_id,
            direction=direction,
            handoff=_copy(record),
        )
        return {
            "ok": True,
            "handoff": _copy(record),
            "count": len(records),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }

    def list_handoffs(
        self,
        *,
        sequence: str | None = None,
        limit: int | None = None,
        direction: str | None = None,
    ) -> dict:
        if direction is not None and direction not in (
            "human_to_agent",
            "agent_to_human",
        ):
            raise LiveError(
                400,
                "invalid_query",
                "direction must be human_to_agent or agent_to_human",
            )
        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 500
        ):
            raise LiveError(
                400,
                "invalid_query",
                "limit must be an integer between 1 and 500",
            )
        self.refresh()
        project, revision, digest = self._snapshot()
        name = None
        if sequence is not None:
            name, _ = self._sequence_or_404(project, sequence)
        with self._handoff_lock:
            records = self._read_handoffs_file()
        selected = [
            item
            for item in records
            if (name is None or item.get("sequence") == name)
            and (direction is None or item.get("direction") == direction)
        ]
        total = len(selected)
        if limit is not None:
            selected = selected[-limit:]
        copied = _copy(selected)
        return {
            "format": DESK_HANDOFFS_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name or self.sequence,
            "count": len(copied),
            "total": total,
            "handoffs": copied,
            "latest": _copy(copied[-1]) if copied else None,
            "event_seq": self.hub.last_seq,
        }

    def get_handoff(self, handoff_id: str) -> dict:
        if not isinstance(handoff_id, str) or not HANDOFF_ID.fullmatch(
            handoff_id
        ):
            raise LiveError(
                404, "handoff_not_found", f"Unknown handoff: {handoff_id}"
            )
        self.refresh()
        _, revision, digest = self._snapshot()
        with self._handoff_lock:
            records = self._read_handoffs_file()
        record = next(
            (item for item in records if item.get("id") == handoff_id), None
        )
        if record is None:
            raise LiveError(
                404, "handoff_not_found", f"Unknown handoff: {handoff_id}"
            )
        return {
            "ok": True,
            "handoff": _copy(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }


# ---------------------------------------------------------------------------
# HTTP handler, server and CLI wiring
# ---------------------------------------------------------------------------


def _query_float(query: dict[str, str], name: str) -> float | None:
    if name not in query:
        return None
    raw = query[name]
    if not re.fullmatch(
        r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", raw
    ):
        raise LiveError(
            400, "invalid_query", f"Query parameter {name} must be a finite number"
        )
    value = float(raw)
    if not math.isfinite(value):
        raise LiveError(
            400, "invalid_query", f"Query parameter {name} must be a finite number"
        )
    return value


_DESK_GET_ONLY = {
    "/api/desk/state",
    "/api/desk/timeline",
    "/api/desk/selection",
    "/api/desk/waveform",
    "/api/desk/filmstrip",
    "/api/desk/filmstrip.png",
    "/api/desk/scenes",
}


class _DeskHandler(_LiveHandler):
    server_version = "OpenScissorsDesk/1"

    def _serve_desk_html(self, query: dict[str, str], *, head: bool):
        _require_query(query, set())
        try:
            data = DESK_HTML_PATH.read_bytes()
        except OSError as exc:
            raise LiveError(
                500,
                "desk_asset_missing",
                f"Review desk HTML is unavailable: {exc}",
            ) from exc
        self._send_bytes(
            200,
            data,
            "text/html; charset=utf-8",
            head=head,
            headers={"Content-Security-Policy": DESK_CSP},
        )

    def _handle_get(
        self, path: str, query: dict[str, str], *, head: bool = False
    ):
        if path == "/":
            self._serve_desk_html(query, head=head)
            return
        if path.startswith("/api/desk/"):
            self._handle_desk_get(path, query, head=head)
            return
        super()._handle_get(path, query, head=head)

    def _handle_desk_get(
        self, path: str, query: dict[str, str], *, head: bool = False
    ):
        session = self.session
        if path == "/api/desk/state":
            _require_query(query, set())
            self._send_json(200, session.desk_state(), head=head)
            return
        if path == "/api/desk/scenes":
            _require_query(query, set())
            self._send_json(200, session.desk_scenes(), head=head)
            return
        if path == "/api/desk/controls":
            _require_query(query, {"scene"})
            if "scene" not in query:
                raise LiveError(
                    400, "invalid_query", "Query parameter scene is required"
                )
            self._send_json(
                200, session.desk_controls(query.get("scene")), head=head
            )
            return
        if path == "/api/desk/timeline":
            _require_query(query, {"sequence"})
            self._send_json(
                200,
                session.desk_timeline(sequence=query.get("sequence")),
                head=head,
            )
            return
        if path == "/api/desk/selection":
            _require_query(query, {"sequence", "frame", "track", "x", "y"})
            self._send_json(
                200,
                session.selection(
                    frame=_query_int(query, "frame"),
                    sequence=query.get("sequence"),
                    track=query.get("track"),
                    x=_query_float(query, "x"),
                    y=_query_float(query, "y"),
                ),
                head=head,
            )
            return
        if path == "/api/desk/waveform":
            _require_query(query, {"sequence", "start", "end", "bins", "solo"})
            bins = _query_int(query, "bins")
            self._send_json(
                200,
                session.waveform(
                    start=_query_int(query, "start"),
                    end=_query_int(query, "end"),
                    sequence=query.get("sequence"),
                    bins=256 if bins is None else bins,
                    solo=query.get("solo"),
                ),
                head=head,
            )
            return
        if path == "/api/desk/filmstrip":
            _require_query(query, {"sequence", "start", "end", "count", "width"})
            count = _query_int(query, "count")
            width = _query_int(query, "width")
            self._send_json(
                200,
                session.filmstrip(
                    start=_query_int(query, "start"),
                    end=_query_int(query, "end"),
                    sequence=query.get("sequence"),
                    count=8 if count is None else count,
                    width=160 if width is None else width,
                ),
                head=head,
            )
            return
        if path == "/api/desk/filmstrip.png":
            _require_query(
                query, {"sequence", "start", "end", "count", "width", "columns"}
            )
            count = _query_int(query, "count")
            width = _query_int(query, "width")
            artifact = session.filmstrip_png(
                start=_query_int(query, "start"),
                end=_query_int(query, "end"),
                sequence=query.get("sequence"),
                count=8 if count is None else count,
                width=160 if width is None else width,
                columns=_query_int(query, "columns"),
            )
            if _etag_matches(
                self.headers.get("If-None-Match"), artifact["etag"]
            ):
                self.send_response(304)
                self.send_header("ETag", f'"{artifact["etag"]}"')
                self._security_headers()
                self.end_headers()
                return
            self._send_bytes(
                200,
                artifact["data"],
                "image/png",
                head=head,
                etag=artifact["etag"],
            )
            return
        if path == "/api/desk/annotations":
            _require_query(
                query, {"sequence", "frame", "scope", "client_id"}
            )
            self._send_json(
                200,
                session.list_annotations(
                    sequence=query.get("sequence"),
                    frame=_query_int(query, "frame"),
                    scope=query.get("scope", "all"),
                    client_id=query.get("client_id"),
                ),
                head=head,
            )
            return
        match = re.fullmatch(r"/api/desk/annotations/([^/]+)", path)
        if match:
            _require_query(query, {"client_id"})
            self._send_json(
                200,
                session.get_annotation(
                    match.group(1), client_id=query.get("client_id")
                ),
                head=head,
            )
            return
        if path == "/api/desk/candidates":
            _require_query(query, {"status", "sequence"})
            self._send_json(
                200,
                session.list_candidates(
                    status=query.get("status"),
                    sequence=query.get("sequence"),
                ),
                head=head,
            )
            return
        match = re.fullmatch(r"/api/desk/candidates/([^/]+)/media", path)
        if match:
            _require_query(query, {"side"})
            if "side" not in query:
                raise LiveError(
                    400, "invalid_query", "Query parameter side is required"
                )
            info = session.candidate_media(match.group(1), query.get("side"))
            self._send_media(info, head=head)
            return
        match = re.fullmatch(r"/api/desk/candidates/([^/]+)", path)
        if match:
            _require_query(query, set())
            self._send_json(
                200, session.get_candidate(match.group(1)), head=head
            )
            return
        if path == "/api/desk/handoff":
            _require_query(query, {"sequence", "limit", "direction"})
            self._send_json(
                200,
                session.list_handoffs(
                    sequence=query.get("sequence"),
                    limit=_query_int(query, "limit"),
                    direction=query.get("direction"),
                ),
                head=head,
            )
            return
        match = re.fullmatch(r"/api/desk/handoff/([^/]+)", path)
        if match:
            _require_query(query, set())
            self._send_json(
                200, session.get_handoff(match.group(1)), head=head
            )
            return
        raise LiveError(404, "not_found", f"Unknown endpoint: {path}")

    def _handle_post(self, path: str, query: dict[str, str]):
        if path.startswith("/api/desk/"):
            if path in _DESK_GET_ONLY or re.fullmatch(
                r"/api/desk/candidates/[^/]+/media", path
            ):
                raise LiveError(
                    405, "method_not_allowed", "Use GET for this endpoint"
                )
            session = self.session
            if path == "/api/desk/annotations":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.create_annotation(body))
                return
            match = re.fullmatch(r"/api/desk/annotations/([^/]+)", path)
            if match:
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(
                    200, session.update_annotation(match.group(1), body)
                )
                return
            if path == "/api/desk/candidates":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.create_candidate(body))
                return
            match = re.fullmatch(r"/api/desk/candidates/([^/]+)", path)
            if match:
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(
                    200, session.candidate_action(match.group(1), body)
                )
                return
            if path == "/api/desk/handoff":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.create_handoff(body))
                return
            if path == "/api/desk/controls":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.patch_scene_controls(body))
                return
            if re.fullmatch(r"/api/desk/handoff/[^/]+", path):
                raise LiveError(
                    405,
                    "method_not_allowed",
                    "Handoff records are append-only; create a new handoff instead",
                )
            raise LiveError(404, "not_found", f"Unknown endpoint: {path}")
        super()._handle_post(path, query)


class DeskServer(LiveServer):
    """Loopback-only review desk server sharing the live preview core."""

    session_class = DeskSession
    handler_class = _DeskHandler


def add_commands(commands):
    """Register the optional `desk` CLI command on an argparse subparsers object."""
    cli = commands.add_parser(
        "desk",
        help="Open the opt-in loopback-only browser review desk",
    )
    cli.add_argument("--sequence", default="main")
    cli.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback host (127.0.0.1 or ::1)",
    )
    cli.add_argument("--port", type=int, default=0)
    cli.add_argument(
        "--range", dest="window", nargs=2, type=int, metavar=("START", "END")
    )
    cli.add_argument("--session-dir", type=Path)
    cli.add_argument("--session-id")
    cli.add_argument("--poll-interval", type=float, default=0.1)
    cli.add_argument("--collab-log", type=Path)
    cli.add_argument("--collab-session-id")
    cli.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="Open the desk URL in the default browser",
    )
    return cli


def execute(store: Store, args) -> dict:
    """Run the review desk until interrupted; intended for CLI wiring."""
    collab_broker = None
    collab_log = getattr(args, "collab_log", None)
    if collab_log is not None:
        from .collab import FileCollabBroker

        collab_broker = FileCollabBroker(
            store.path,
            collab_log,
            session_id=getattr(args, "collab_session_id", None),
            root=store.path.parent,
        )
    window = None
    raw_window = getattr(args, "window", None)
    if raw_window is not None:
        try:
            window = FrameRange(start=raw_window[0], end=raw_window[1])
        except ValueError as exc:
            raise ValueError(f"Invalid --range: {exc}") from exc
    server = DeskServer(
        store,
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 0),
        sequence=getattr(args, "sequence", "main"),
        session_dir=getattr(args, "session_dir", None),
        session_id=getattr(args, "session_id", None),
        default_window=window,
        poll_interval=getattr(args, "poll_interval", 0.1),
        collab_broker=collab_broker,
    )
    server.start()
    url = server.url
    print(f"OpenScissors review desk: {url}", file=sys.stderr, flush=True)
    if getattr(args, "open_browser", False):
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:
            pass
    try:
        while not server.stopped and server._thread is not None:
            server._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return {
        "url": url,
        "stopped": True,
        "desk": True,
        "session_id": server.session.session_id,
    }





