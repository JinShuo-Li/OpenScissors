"""Repair a region with a tracked, feathered patch layer.

The repair is an ordinary overlay clip on its own video track above the target.
It references source footage directly (same clip or a nearby source offset),
applies a feathered picture mask and optional tracked mask keys, and fades
through the full affected interval.  The project document stays fully editable;
``.osc/editorial/repair.json`` records generated-field ownership so reapply can
update generated fields while preserving manual user changes.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from PIL import Image, ImageDraw
from pydantic import Field, field_validator, model_validator

from .components import handle_availability
from .edit import AddTrack, Operation, Place, Remove, Visual
from .edit import apply as apply_edit
from .effects import Key, Mask, Picture
from .model import Clip, Project, Sequence
from .moments import (
    _default_font,
    _label_bar_height,
    atomic_write_bytes,
    load_editorial_state,
    normalize_region,
    parse_reset,
    reconcile_fields,
    region_dict,
    render_frames,
    save_editorial_state,
)
from .store import ConflictError, Store
from .timing import Frame, FrameRange, Rational, Record
from .video import Reader, source_frame


class OpacityKey(Record):
    """An opacity key specified in timeline frames and made clip-local on apply."""

    frame: Frame
    value: float = Field(ge=0, le=1)


class TrackCorrection(Record):
    """A manual source-space box correction at one timeline frame.

    Box fields use full-frame normalized coordinates (top-left x, y, width,
    height).  Omitted fields keep the automatically generated value.
    """

    frame: Frame
    x: float | None = Field(default=None, ge=0, le=1)
    y: float | None = Field(default=None, ge=0, le=1)
    width: float | None = Field(default=None, gt=0, le=1)
    height: float | None = Field(default=None, gt=0, le=1)

    @model_validator(mode="after")
    def check_any(self):
        if all(value is None for value in (self.x, self.y, self.width, self.height)):
            raise ValueError("Track correction requires x, y, width or height")
        if self.x is not None and self.width is not None and self.x + self.width > 1 + 1e-6:
            raise ValueError("Track correction exceeds the source frame width")
        if self.y is not None and self.height is not None and self.y + self.height > 1 + 1e-6:
            raise ValueError("Track correction exceeds the source frame height")
        return self

    def box(self) -> tuple[float, float, float, float]:
        return (
            self.x or 0.0,
            self.y or 0.0,
            self.width or 0.0,
            self.height or 0.0,
        )


class ResumeAnchor(Record):
    frame: Frame
    box: tuple[float, float, float, float] | None = None

    @model_validator(mode="after")
    def check_box(self):
        if self.box is not None:
            normalize_region(self.box, "resume box")
        return self


class RepairRequest(Record):
    sequence: str = "main"
    track: str
    clip_id: str
    region: tuple[float, float, float, float]
    span: FrameRange | None = None
    source_offset: Rational = Fraction(0)
    source_clip: str | None = None
    shift: tuple[float, float] = (0.0, 0.0)
    feather: float = Field(default=0.035, ge=0, le=0.5)
    padding: float = Field(default=0.0, ge=0, le=0.25)
    mask_shape: Literal["rectangle", "ellipse"] = "rectangle"
    opacity: tuple[OpacityKey, ...] = ()
    fade_in: Frame = 0
    fade_out: Frame = 0
    corners: tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]] | None = None
    source_box: tuple[float, float, float, float] | None = None
    track_target: bool = False
    track_weighting: Literal["uniform", "center", "histogram"] = "center"
    track_scale: bool = False
    track_step: int = Field(default=3, ge=1, le=60)
    resume_at: tuple[ResumeAnchor, ...] = ()
    corrections: tuple[TrackCorrection, ...] = ()
    instance: str | None = None
    label: str = ""
    patch_track: str | None = None

    @field_validator("region", "source_box", mode="before")
    @classmethod
    def coerce_box(cls, value):
        if isinstance(value, dict):
            return normalize_region(value)
        return value

    @field_validator("span", mode="before")
    @classmethod
    def coerce_span(cls, value):
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return {"start": value[0], "end": value[1]}
        return value

    @model_validator(mode="after")
    def check_request(self):
        normalize_region(self.region, "region")
        if self.source_box is not None:
            normalize_region(self.source_box, "source_box")
        for value in self.shift:
            if not math.isfinite(value) or abs(value) >= 1:
                raise ValueError("shift must be finite normalized full-frame offsets below 1")
        if self.corners is not None:
            for x, y in self.corners:
                if not (math.isfinite(x) and math.isfinite(y)) or not (
                    0 <= x <= 1 and 0 <= y <= 1
                ):
                    raise ValueError("corners requires four normalized canvas points")
        if self.opacity and (self.fade_in or self.fade_out):
            raise ValueError("Provide opacity keys or fade_in/fade_out, not both")
        frames = [key.frame for key in self.opacity]
        if len(frames) != len(set(frames)):
            raise ValueError("Opacity keys must have unique frames")
        if frames != sorted(frames):
            raise ValueError("Opacity keys must be sorted by frame")
        resume_frames = [anchor.frame for anchor in self.resume_at]
        if len(resume_frames) != len(set(resume_frames)):
            raise ValueError("Resume anchor frames must be unique")
        correction_frames = [item.frame for item in self.corrections]
        if len(correction_frames) != len(set(correction_frames)):
            raise ValueError("Track correction frames must be unique")
        return self


# ---------------------------------------------------------------------------
# Geometry helpers


def _source_dimensions(asset) -> tuple[float, float]:
    width = float(asset.info.width or 0)
    height = float(asset.info.height or 0)
    if width <= 0 or height <= 0:
        raise ValueError(f"Asset {asset.id} has no recorded picture dimensions")
    if asset.info.rotation % 180 == 90:
        width, height = height, width
    return width, height


def _fit_factors(
    seq: Sequence, cw: float, ch: float, fit: str, scale: float
) -> tuple[float, float]:
    sx, sy = seq.width / cw, seq.height / ch
    if fit != "stretch":
        sx = sy = (min if fit == "contain" else max)(sx, sy)
    return sx * scale, sy * scale


def _target_affine(project: Project, seq: Sequence, clip: Clip) -> dict[str, Any]:
    asset = project.asset(clip.asset)
    src_w, src_h = _source_dimensions(asset)
    picture = clip.picture
    left, top, right, bottom = picture.crop
    cw = max(1e-9, (right - left) * src_w)
    ch = max(1e-9, (bottom - top) * src_h)
    sx, sy = _fit_factors(seq, cw, ch, picture.fit, picture.scale)
    matrix = cv2.getRotationMatrix2D((0, 0), float(picture.rotation), 1.0)
    matrix[:, :2] *= [sx, sy]
    matrix[:, 2] = (
        np.array([seq.width * picture.x, seq.height * picture.y])
        - matrix[:, :2] @ (np.array([cw, ch]) / 2)
    )
    linear = matrix[:, :2].astype(np.float64)
    translation = matrix[:, 2].astype(np.float64)
    inverse = np.linalg.inv(linear)
    return {
        "asset": asset,
        "src_w": src_w,
        "src_h": src_h,
        "cw": cw,
        "ch": ch,
        "crop": (left, top, right, bottom),
        "linear": linear,
        "translation": translation,
        "inverse": inverse,
    }


def _inverse_map(geometry: dict[str, Any], x_px: float, y_px: float) -> tuple[float, float]:
    delta = np.array([x_px, y_px], np.float64) - geometry["translation"]
    q = geometry["inverse"] @ delta
    u = q[0] / geometry["src_w"] + geometry["crop"][0]
    v = q[1] / geometry["src_h"] + geometry["crop"][1]
    return float(u), float(v)


def _region_source_box(
    geometry: dict[str, Any],
    seq: Sequence,
    region: tuple[float, float, float, float],
    padding: float,
    shift: tuple[float, float],
    *,
    corners: tuple[tuple[float, float], ...] | None,
) -> tuple[float, float, float, float]:
    x, y, width, height = region
    if padding:
        x -= padding
        y -= padding
        width += 2 * padding
        height += 2 * padding
        if x < -1e-9 or y < -1e-9 or x + width > 1 + 1e-9 or y + height > 1 + 1e-9:
            raise ValueError("Padded repair region exceeds the canvas; reduce padding")
        x, y = max(0.0, x), max(0.0, y)
        width, height = min(width, 1.0 - x), min(height, 1.0 - y)
    if corners is not None:
        if any(abs(value) > 1e-9 for value in shift):
            raise ValueError("Perspective corners require source_box instead of shift")
        source = np.float32([[0, 0], [1, 0], [1, 1], [0, 1]])
        target = np.float32(corners) * np.float32([seq.width, seq.height])
        transform = cv2.getPerspectiveTransform(target, source)
        points = np.float32(
            [
                [x * seq.width, y * seq.height],
                [(x + width) * seq.width, y * seq.height],
                [(x + width) * seq.width, (y + height) * seq.height],
                [x * seq.width, (y + height) * seq.height],
            ]
        ).reshape(-1, 1, 2)
        mapped = cv2.perspectiveTransform(points, transform).reshape(-1, 2)
        u0, v0 = mapped.min(axis=0)
        u1, v1 = mapped.max(axis=0)
        return float(u0), float(v0), float(u1 - u0), float(v1 - v0)
    points = [
        _inverse_map(geometry, x * seq.width, y * seq.height),
        _inverse_map(geometry, (x + width) * seq.width, y * seq.height),
        _inverse_map(geometry, (x + width) * seq.width, (y + height) * seq.height),
        _inverse_map(geometry, x * seq.width, (y + height) * seq.height),
    ]
    us = [point[0] for point in points]
    vs = [point[1] for point in points]
    u0, u1 = min(us), max(us)
    v0, v1 = min(vs), max(vs)
    return u0 - shift[0], v0 - shift[1], u1 - u0, v1 - v0


def _validate_source_box(
    box: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    x, y, width, height = (float(value) for value in box)
    if not all(math.isfinite(value) for value in (x, y, width, height)):
        raise ValueError("Repair source box must be finite")
    if x < -1e-6 or y < -1e-6 or width <= 0 or height <= 0:
        raise ValueError("Repair source box must lie inside the source frame")
    if x + width > 1 + 1e-6 or y + height > 1 + 1e-6:
        raise ValueError(
            "Repair source box lies outside the source frame; reduce shift or padding, "
            "or supply an explicit source_box"
        )
    return max(0.0, x), max(0.0, y), min(width, 1.0 - max(0.0, x)), min(
        height, 1.0 - max(0.0, y)
    )


def _box_to_mask(
    box: tuple[float, float, float, float], crop: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    """Convert a full-frame source box to mask center/size in cropped space."""
    left, top, right, bottom = crop
    u, v, w, h = box
    cx = (u + w / 2 - left) / (right - left)
    cy = (v + h / 2 - top) / (bottom - top)
    mw = w / (right - left)
    mh = h / (bottom - top)
    return float(cx), float(cy), float(mw), float(mh)


def _clamp_mask_values(cx: float, cy: float, mw: float, mh: float):
    return (
        float(np.clip(cx, 0.0, 1.0)),
        float(np.clip(cy, 0.0, 1.0)),
        float(np.clip(mw, 1e-4, 1.0)),
        float(np.clip(mh, 1e-4, 1.0)),
    )


# ---------------------------------------------------------------------------
# Tracking helpers (optical flow on the patch source mapping)


def _feature_mask(shape, center, size):
    mask = np.zeros(shape, np.uint8)
    a, b = center.astype(int)
    dx, dy = round(size[0] / 2), round(size[1] / 2)
    cv2.rectangle(mask, (a - dx, b - dy), (a + dx, b + dy), 255, -1)
    return mask


def _weighted_median(values, weights):
    values = np.asarray(values, dtype=np.float64)
    weights = np.asarray(weights, dtype=np.float64)
    if weights.sum() <= 1e-12:
        return float(np.median(values))
    order = np.argsort(values)
    ordered_values = values[order]
    cumulative = np.cumsum(weights[order])
    cutoff = 0.5 * cumulative[-1]
    index = int(np.searchsorted(cumulative, cutoff, side="left"))
    return float(ordered_values[min(index, len(ordered_values) - 1)])


def _flow_weights(weighting, points, previous, hsv, center, size):
    if weighting == "center":
        half_x, half_y = max(1.0, size[0] / 2), max(1.0, size[1] / 2)
        dx = (points[:, 0, 0] - center[0]) / half_x
        dy = (points[:, 0, 1] - center[1]) / half_y
        return np.exp(-3.0 * (dx * dx + dy * dy))
    if weighting == "histogram" and hsv is not None:
        model = np.zeros(previous.shape, np.uint8)
        a, b = center.astype(int)
        dx, dy = round(size[0] * 0.15), round(size[1] * 0.15)
        cv2.rectangle(model, (a - dx, b - dy), (a + dx, b + dy), 255, -1)
        if not model.any():
            return np.ones(len(points), np.float64)
        histogram = cv2.calcHist([hsv], [0, 1], model, [16, 16], [0, 180, 0, 256])
        if float(histogram.sum()) <= 0:
            return np.ones(len(points), np.float64)
        norm = cv2.normalize(histogram, None, 0, 255, cv2.NORM_MINMAX)
        back = cv2.calcBackProject([hsv], [0, 1], norm, [0, 180, 0, 256], 1)
        height, width = previous.shape[:2]
        xs = np.clip(np.round(points[:, 0, 0]).astype(int), 0, width - 1)
        ys = np.clip(np.round(points[:, 0, 1]).astype(int), 0, height - 1)
        values = back[ys, xs].astype(np.float64)
        peak = float(values.max()) if len(values) else 0.0
        if peak <= 0:
            return np.ones(len(points), np.float64)
        return values + peak * 0.02
    return np.ones(len(points), np.float64)


def _box_center_size(box, width, height):
    x, y, w, h = box
    center = np.array([(x + w / 2) * width, (y + h / 2) * height], np.float64)
    size = np.array([w * width, h * height], np.float64)
    return center, size


def _center_size_box(center, size, width, height):
    x = (center[0] - size[0] / 2) / width
    y = (center[1] - size[1] / 2) / height
    w = size[0] / width
    h = size[1] / height
    return (
        float(np.clip(x, -0.25, 1.0)),
        float(np.clip(y, -0.25, 1.0)),
        float(np.clip(w, 1e-4, 1.25)),
        float(np.clip(h, 1e-4, 1.25)),
    )


def _parse_anchors(resume_at, span: FrameRange):
    anchors = []
    for anchor in resume_at:
        if not span.start <= anchor.frame < span.end:
            raise ValueError(f"Resume frame {anchor.frame} outside repair span")
        anchors.append((anchor.frame, anchor.box))
    anchors.sort(key=lambda item: item[0])
    return anchors


def _track_patch(
    project: Project,
    root: Path,
    seq: Sequence,
    asset,
    patch_clip: Clip,
    initial_box: tuple[float, float, float, float],
    *,
    weighting: str,
    scale: bool,
    step: int,
    resume_at: tuple[ResumeAnchor, ...],
) -> dict[str, Any]:
    start, end = patch_clip.span.start, patch_clip.span.end
    anchors = _parse_anchors(resume_at, patch_clip.span)
    need_color = weighting == "histogram"
    box_keys: list[tuple[int, tuple[float, float, float, float]]] = []
    segments: list[dict[str, Any]] = []
    final_lost = None
    resumed_frames: list[int] = []
    with ExitStack() as stack:
        reader = Reader(stack, root / asset.path)

        def load(n: int, color: bool):
            image = source_frame(reader, patch_clip, seq, n)
            if asset.info.rotation:
                image = np.rot90(image, asset.info.rotation // 90)
            gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
            hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV) if color else None
            return gray, hsv

        first, _ = load(start, False)
        height, width = first.shape
        center, size = _box_center_size(initial_box, width, height)
        pending = list(anchors)
        current = start
        first_segment = True
        while True:
            while pending and pending[0][0] == current:
                _, anchor_box = pending.pop(0)
                if anchor_box is not None:
                    center, size = _box_center_size(anchor_box, width, height)
            segment_end = pending[0][0] if pending else end
            resumed = not first_segment
            if resumed:
                resumed_frames.append(current)
            start_center, start_size = center.copy(), size.copy()
            anchor_box = _center_size_box(start_center, start_size, width, height)
            previous, previous_hsv = load(current, need_color)
            segment_keys = [(current, anchor_box)]
            lost = None
            tracked_until = current
            for n in range(current, segment_end):
                if n > current:
                    frame, frame_hsv = load(n, need_color)
                    mask = _feature_mask(previous.shape, center, size)
                    points = cv2.goodFeaturesToTrack(previous, 100, 0.01, 3, mask=mask)
                    if points is None or len(points) < 3:
                        lost = n
                        break
                    destination, ok, _ = cv2.calcOpticalFlowPyrLK(
                        previous, frame, points, None, winSize=(15, 15)
                    )
                    if destination is None:
                        lost = n
                        break
                    back, ok_back, _ = cv2.calcOpticalFlowPyrLK(
                        frame, previous, destination, None, winSize=(15, 15)
                    )
                    if back is None:
                        lost = n
                        break
                    good = (ok & ok_back).ravel().astype(bool) & (
                        np.linalg.norm(back - points, axis=2).ravel() < 1.5
                    )
                    if good.sum() < max(3, len(points) * 0.35):
                        lost = n
                        break
                    if scale:
                        source_points = points[good, 0].astype(np.float32)
                        target_points = destination[good, 0].astype(np.float32)
                        matrix = None
                        if len(source_points) >= 4:
                            matrix, _ = cv2.estimateAffinePartial2D(
                                source_points,
                                target_points,
                                method=cv2.RANSAC,
                                ransacReprojThreshold=2.0,
                                maxIters=2000,
                                confidence=0.99,
                            )
                        if matrix is None and len(source_points) >= 2:
                            matrix, _ = cv2.estimateAffinePartial2D(
                                source_points, target_points
                            )
                        if matrix is None or not np.all(np.isfinite(matrix)):
                            lost = n
                            break
                        linear = matrix[:, :2].astype(np.float64)
                        translation = matrix[:, 2].astype(np.float64)
                        factor = float(np.sqrt(linear[0, 0] ** 2 + linear[1, 0] ** 2))
                        if not 0.25 <= factor <= 4.0:
                            lost = n
                            break
                        center = linear @ center + translation
                        size = np.array(
                            [
                                np.clip(size[0] * factor, 2.0, width),
                                np.clip(size[1] * factor, 2.0, height),
                            ]
                        )
                    else:
                        displacements = (destination - points)[good, 0]
                        if weighting == "uniform":
                            delta = np.median(displacements, axis=0)
                        else:
                            weights = _flow_weights(
                                weighting,
                                points,
                                previous,
                                previous_hsv,
                                center,
                                size,
                            )[good]
                            delta = np.array(
                                [
                                    _weighted_median(displacements[:, axis], weights)
                                    for axis in range(2)
                                ]
                            )
                        center = center + delta
                    previous, previous_hsv = frame, frame_hsv
                tracked_until = n + 1
                if (n - current) % step == 0 or n == segment_end - 1:
                    segment_keys.append(
                        (n, _center_size_box(center, size, width, height))
                    )
            # Avoid duplicate keys at the same frame (anchor frame emitted once).
            seen_frames = {}
            for frame_number, box in segment_keys:
                seen_frames[frame_number] = box
            box_keys.extend(sorted(seen_frames.items()))
            segments.append(
                {
                    "start": current,
                    "end": tracked_until,
                    "requested_end": segment_end,
                    "lost_at": lost,
                    "resumed": resumed,
                    "anchor_box": [round(float(value), 6) for value in anchor_box],
                    "keys": len(seen_frames),
                }
            )
            first_segment = False
            final_lost = lost
            if not pending:
                break
            current = pending[0][0]
    return {
        "box_keys": box_keys,
        "segments": segments,
        "lost_at": final_lost,
        "resumed": resumed_frames,
        "weighting": weighting,
        "scale": scale,
        "step": step,
        "initial_box": [float(value) for value in initial_box],
    }


# ---------------------------------------------------------------------------
# Source alternatives and hints


def _alternate_sources(
    project: Project, seq: Sequence, target_clip: Clip, span: FrameRange
) -> list[dict[str, Any]]:
    rows = []
    for lane in seq.tracks:
        if lane.kind != "video":
            continue
        for clip in lane.clips:
            if clip.id == target_clip.id or not clip.enabled or clip.nested:
                continue
            try:
                asset = project.asset(clip.asset)
            except ValueError:
                continue
            if asset.kind != "media" or "video" not in asset.streams:
                continue
            try:
                handles = handle_availability(project, seq, clip)
            except ValueError:
                handles = {"before": 0, "after": 0, "unbounded": False}
            rows.append(
                {
                    "clip": clip.id,
                    "track": lane.id,
                    "asset": clip.asset,
                    "label": f"{clip.id} ({asset.id})",
                    "same_asset": clip.asset == target_clip.asset,
                    "span": clip.span.model_dump(),
                    "overlaps_span": bool(clip.span.intersect(span)),
                    "handles": handles,
                }
            )
    rows.sort(
        key=lambda row: (
            not row["same_asset"],
            not row["overlaps_span"],
            row["span"]["start"],
            row["clip"],
        )
    )
    return rows


# ---------------------------------------------------------------------------
# Ownership paths


def _owned_paths(seq_id: str, track_id: str, instance: str) -> tuple[str, str, dict[str, str]]:
    base = f"sequences/{seq_id}/tracks/{track_id}/clips/{instance}"
    clip_fields = [
        "asset",
        "span",
        "source_in",
        "rate",
        "end_rate",
        "interpolation",
        "enabled",
    ]
    picture_fields = [
        "x",
        "y",
        "scale",
        "rotation",
        "opacity",
        "fit",
        "crop",
        "grade",
        "mask",
        "keys",
        "corners",
    ]
    suffixes = {name: name for name in clip_fields}
    suffixes.update({f"picture/{name}": f"picture/{name}" for name in picture_fields})
    return (
        base,
        f"{base}/",
        suffixes,
    )


def _clip_leaf_values(
    clip: Clip, seq_id: str, track_id: str, instance: str
) -> dict[str, Any]:
    base, _, suffixes = _owned_paths(seq_id, track_id, instance)
    clip_data = clip.model_dump(mode="json")
    picture_data = clip.picture.model_dump(mode="json")
    values = {}
    for suffix in suffixes:
        if suffix.startswith("picture/"):
            values[f"{base}/{suffix}"] = picture_data[suffix.split("/", 1)[1]]
        else:
            values[f"{base}/{suffix}"] = clip_data[suffix]
    return values


def _suffix_of(path: str, instance: str) -> str:
    marker = f"/clips/{instance}/"
    if marker in path:
        return path.split(marker, 1)[1]
    return path


def _expand_reset(
    reset: str | tuple[str, ...] | list[str] | None,
    base: str,
) -> tuple[str, ...]:
    patterns = parse_reset(reset)
    expanded: list[str] = []
    for pattern in patterns:
        expanded.extend(
            [
                pattern,
                f"{base}/{pattern}",
                f"{base}/{pattern}/*",
                f"*/{pattern}",
                f"*/{pattern}/*",
            ]
        )
    return tuple(dict.fromkeys(expanded))


def _apply_leaf_values(
    base_clip: Clip | None,
    generated: Clip,
    final: dict[str, Any],
    restored: list[dict[str, Any]],
    seq_id: str,
    track_id: str,
    instance: str,
) -> Clip:
    base, _, suffixes = _owned_paths(seq_id, track_id, instance)
    if base_clip is not None:
        clip_data = base_clip.model_dump(mode="json")
        picture_data = base_clip.picture.model_dump(mode="json")
    else:
        clip_data = generated.model_dump(mode="json")
        picture_data = generated.picture.model_dump(mode="json")
    for item in restored:
        suffix = _suffix_of(item["path"], instance)
        if suffix not in suffixes:
            continue
        if item["existed"]:
            if suffix.startswith("picture/"):
                picture_data[suffix.split("/", 1)[1]] = item["value"]
            else:
                clip_data[suffix] = item["value"]
    for path, value in final.items():
        suffix = _suffix_of(path, instance)
        if suffix.startswith("picture/"):
            picture_data[suffix.split("/", 1)[1]] = value
        elif suffix in suffixes:
            clip_data[suffix] = value
    clip_data["picture"] = picture_data
    return Clip.model_validate(clip_data)


# ---------------------------------------------------------------------------
# Planning


def _locate_target(project: Project, request: RepairRequest):
    seq = project.sequence(request.sequence)
    track = next((t for t in seq.tracks if t.id == request.track), None)
    if track is None:
        raise ValueError(f"Unknown track: {request.track}")
    if track.kind != "video":
        raise ValueError("Repair requires a video track")
    if track.locked:
        raise ValueError(f"Target track {track.id} is locked")
    clip = next((c for c in track.clips if c.id == request.clip_id), None)
    if clip is None:
        raise ValueError(f"Unknown clip {request.clip_id} on track {request.track}")
    if clip.nested:
        raise ValueError("Repair target cannot be a nested sequence clip")
    asset = project.asset(clip.asset)
    if asset.kind != "media" or "video" not in asset.streams:
        raise ValueError("Repair target requires a media clip with a video stream")
    if not clip.enabled:
        raise ValueError("Repair target clip is disabled")
    return seq, track, clip, asset


def _find_source_clip(project: Project, seq: Sequence, request: RepairRequest, target: Clip):
    if request.source_clip is None or request.source_clip == target.id:
        return target
    for lane in seq.tracks:
        for clip in lane.clips:
            if clip.id == request.source_clip:
                if clip.nested:
                    raise ValueError("Repair source cannot be a nested clip")
                asset = project.asset(clip.asset)
                if asset.kind != "media" or "video" not in asset.streams:
                    raise ValueError("Repair source requires a media video clip")
                return clip
    raise ValueError(f"Unknown source clip: {request.source_clip}")


def _instance_id(request: RepairRequest) -> str:
    if request.instance:
        return request.instance
    x, y, width, height = normalize_region(request.region)
    payload = json.dumps(
        {
            "sequence": request.sequence,
            "track": request.track,
            "clip_id": request.clip_id,
            "region": [round(value, 6) for value in (x, y, width, height)],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf8")).hexdigest()[:8]
    return f"repair-{request.clip_id}-{digest}"


def _resolve_patch_track(
    project: Project,
    seq: Sequence,
    request: RepairRequest,
    target_track_index: int,
    state: dict[str, Any],
    instance: str,
) -> tuple[str, bool]:
    old = state["instances"].get(instance)
    recorded = old.get("metadata", {}).get("patch_track") if old else None
    track_ids = [t.id for t in seq.tracks]
    if recorded:
        return recorded, recorded in track_ids
    if request.patch_track:
        name = request.patch_track
        if name == request.track:
            raise ValueError("patch_track must be a separate track above the target")
        if any(item == name for item in track_ids):
            lane = next(t for t in seq.tracks if t.id == name)
            if lane.kind != "video":
                raise ValueError("patch_track must reference a video track")
            if lane.locked:
                raise ValueError(f"Patch track {name} is locked")
            if track_ids.index(name) <= target_track_index:
                raise ValueError("patch_track must render above the target track")
            return name, True
        return name, False
    base = f"{request.track}-repair"
    candidate = base
    suffix = 2
    while candidate in track_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate, False


def _opacity_keys(
    request: RepairRequest, span: FrameRange
) -> tuple[list[Key], list[dict[str, Any]], list[dict[str, Any]]]:
    if request.opacity:
        for key in request.opacity:
            if not span.start <= key.frame < span.end:
                raise ValueError(
                    f"Opacity key frame {key.frame} outside repair span "
                    f"[{span.start}, {span.end})"
                )
        keys = [
            Key(
                channel="opacity",
                frame=key.frame - span.start,
                value=key.value,
                ease="linear",
            )
            for key in request.opacity
        ]
        timeline = [{"frame": key.frame, "value": key.value} for key in request.opacity]
        return keys, timeline, []
    length = span.length
    if request.fade_in and request.fade_in >= length:
        raise ValueError("fade_in must be shorter than the repair span")
    if request.fade_out > length:
        raise ValueError("fade_out cannot exceed the repair span")
    if request.fade_in + request.fade_out > length:
        raise ValueError("fade_in and fade_out overlap inside the repair span")
    points: dict[int, float] = {}
    if request.fade_in:
        points[0] = 0.0
        points[request.fade_in] = 1.0
    if request.fade_out:
        points[length - request.fade_out] = 1.0
        points[length - 1] = 0.0
    keys = [
        Key(channel="opacity", frame=frame, value=value, ease="linear")
        for frame, value in sorted(points.items())
    ]
    timeline = [
        {"frame": span.start + key.frame, "value": key.value} for key in keys
    ]
    return keys, timeline, []


def _fade_samples(picture: Picture, span: FrameRange, keys: list[dict[str, Any]]):
    frames = {span.start, span.end - 1}
    frames.update(item["frame"] for item in keys if span.start <= item["frame"] < span.end)
    count = min(7, span.length)
    if count > 2:
        for index in range(1, count - 1):
            frames.add(round(span.start + index * (span.length - 1) / (count - 1)))
    return [
        {
            "frame": frame,
            "opacity": round(picture.at("opacity", frame - span.start, 1.0), 4),
        }
        for frame in sorted(frames)
    ]


def _build_repair(
    project: Project,
    root: Path | str,
    request: RepairRequest,
    *,
    reset: str | tuple[str, ...] | list[str] | None = None,
) -> tuple[dict[str, Any], list[Operation], dict[str, Any]]:
    root = Path(root)
    seq, target_track, target_clip, target_asset = _locate_target(project, request)
    target_track_index = list(seq.tracks).index(target_track)
    span = request.span or target_clip.span
    if not (
        target_clip.span.start <= span.start < span.end <= target_clip.span.end
        and isinstance(span.start, int)
    ):
        raise ValueError(
            f"Repair span [{span.start}, {span.end}) must lie inside target clip "
            f"[{target_clip.span.start}, {target_clip.span.end})"
        )
    for key in target_clip.picture.keys:
        if key.channel in ("x", "y", "scale", "rotation"):
            raise ValueError(
                "Target picture animates geometry; flatten the target transform before repair"
            )
    if target_clip.picture.corners is not None and request.corners is None:
        raise ValueError(
            "Target picture uses perspective corners; supply patch corners and source_box"
        )
    if request.corners is not None and any(abs(value) > 1e-9 for value in request.shift):
        raise ValueError("Perspective corners require source_box instead of shift")
    if request.corners is not None and request.source_box is None:
        raise ValueError("Perspective corners require an explicit source_box")
    if (
        abs(float(target_clip.picture.rotation)) > 1e-9
        and request.source_box is None
    ):
        raise ValueError(
            "Target picture is rotated; supply an explicit source_box for the patch mask"
        )
    instance = _instance_id(request)
    state = load_editorial_state(root, "repair.json")
    old = state["instances"].get(instance)
    if old is not None:
        previous_target = old.get("metadata", {}).get("target", {})
        if (
            previous_target.get("clip") not in (None, request.clip_id)
            or previous_target.get("sequence") not in (None, request.sequence)
        ):
            raise ValueError(
                f"Instance {instance} belongs to {previous_target.get('sequence')}/"
                f"{previous_target.get('clip')}, not {request.sequence}/{request.clip_id}"
            )
    source_clip = _find_source_clip(project, seq, request, target_clip)
    if source_clip is not target_clip and not (
        source_clip.span.start <= span.start and span.end <= source_clip.span.end
    ):
        raise ValueError(
            f"Repair span [{span.start}, {span.end}) must lie inside source clip "
            f"{source_clip.id} [{source_clip.span.start}, {source_clip.span.end})"
        )
    source_asset = project.asset(source_clip.asset)

    if (
        abs(request.source_offset) == 0
        and tuple(request.shift) == (0.0, 0.0)
        and request.source_clip in (None, target_clip.id)
        and request.source_box is None
        and request.corners is None
    ):
        raise ValueError(
            "Repair patch samples identical pixels to the target; provide shift, "
            "source_offset, source_clip or source_box"
        )

    geometry = _target_affine(project, seq, target_clip)
    target_picture = target_clip.picture
    warnings: list[str] = []
    if request.source_box is not None:
        source_box = normalize_region(request.source_box, "source_box")
        source_box = _validate_source_box(source_box)
        source_box_origin = "explicit"
    elif source_asset.id == target_asset.id or request.corners is not None:
        source_box = _region_source_box(
            geometry,
            seq,
            normalize_region(request.region),
            request.padding,
            request.shift,
            corners=request.corners,
        )
        source_box = _validate_source_box(source_box)
        source_box_origin = "mapped" if request.corners is None else "perspective"
    else:
        region = normalize_region(request.region)
        x = max(0.0, region[0] - request.padding) - request.shift[0]
        y = max(0.0, region[1] - request.padding) - request.shift[1]
        width = region[2] + 2 * request.padding
        height = region[3] + 2 * request.padding
        source_box = _validate_source_box((x, y, width, height))
        source_box_origin = "region"
        warnings.append(
            "Source clip uses a different asset; the region is treated as a "
            "normalized source box. Supply source_box for exact framing."
        )

    rate = source_clip.velocity(span.start)
    end_rate = (
        source_clip.velocity(span.end) if source_clip.end_rate is not None else None
    )
    source_in = source_clip.map_time(span.start, seq.fps) + request.source_offset
    if source_in < 0:
        raise ValueError(
            f"Repair source offset exceeds asset handles: source_in {source_in} is negative; "
            f"available head handle is {float(source_clip.map_time(span.start, seq.fps)):.3f}s"
        )
    draft = Clip(
        id=instance,
        asset=source_asset.id,
        span=span,
        source_in=source_in,
        rate=rate,
        end_rate=end_rate,
        interpolation=source_clip.interpolation,
    )
    duration = source_asset.duration
    if duration is None:
        raise ValueError("Repair source asset has no recorded duration")
    source_out = draft.map_time(span.end, seq.fps)
    low_source, high_source = min(source_in, source_out), max(source_in, source_out)
    if low_source < 0 or high_source > duration:
        raise ValueError(
            "Repair source offset exceeds asset handles: source window "
            f"[{str(low_source)}, {str(high_source)}] outside [0, {str(duration)}]; "
            f"requested offset {str(request.source_offset)}"
        )
    speed_start = max(abs(rate), Fraction(1, 1000000))
    speed_end = max(abs(end_rate if end_rate is not None else rate), Fraction(1, 1000000))
    before_seconds = low_source
    after_seconds = duration - high_source
    handles = {
        "source_in": str(source_in),
        "source_out": str(source_out),
        "asset_duration": str(duration),
        "requested_offset": str(request.source_offset),
        "before_seconds": str(before_seconds),
        "after_seconds": str(after_seconds),
        "before_frames": int(before_seconds * seq.fps / speed_start),
        "after_frames": int(after_seconds * seq.fps / speed_end),
        "in_bounds": True,
    }

    # Patch layer geometry and mask placement.
    left, top, right, bottom = target_picture.crop
    if request.corners is not None:
        patch_x, patch_y = target_picture.x, target_picture.y
        patch_scale = target_picture.scale
        patch_rotation = target_picture.rotation
    else:
        shift_px = np.array(
            [request.shift[0] * geometry["src_w"], request.shift[1] * geometry["src_h"]]
        )
        canvas_shift = geometry["linear"] @ shift_px
        patch_x = target_picture.x + float(canvas_shift[0]) / seq.width
        patch_y = target_picture.y + float(canvas_shift[1]) / seq.height
        patch_scale = target_picture.scale
        patch_rotation = target_picture.rotation
    mask_cx, mask_cy, mask_w, mask_h = _box_to_mask(source_box, geometry["crop"])
    if not (
        0 <= mask_cx <= 1
        and 0 <= mask_cy <= 1
        and 0 < mask_w <= 1
        and 0 < mask_h <= 1
    ):
        raise ValueError(
            "Repair mask falls outside the cropped source frame; supply source_box"
        )
    mask = Mask(
        shape=request.mask_shape,
        x=mask_cx,
        y=mask_cy,
        width=mask_w,
        height=mask_h,
        feather=request.feather,
        action="clip",
    )

    opacity_keys, opacity_timeline, _ = _opacity_keys(request, span)
    mask_keys: dict[tuple[int, str], Key] = {}
    tracking_report: dict[str, Any]
    hints: list[dict[str, Any]] = []
    default_w, default_h = source_box[2], source_box[3]
    if request.track_target:
        tracked = _track_patch(
            project,
            root,
            seq,
            source_asset,
            draft,
            source_box,
            weighting=request.track_weighting,
            scale=request.track_scale,
            step=request.track_step,
            resume_at=request.resume_at,
        )
        tracking_report = {
            "enabled": True,
            "weighting": tracked["weighting"],
            "scale": tracked["scale"],
            "step": tracked["step"],
            "lost_at": tracked["lost_at"],
            "resumed": tracked["resumed"],
            "segments": tracked["segments"],
            "keys": len(tracked["box_keys"]),
            "initial_box": tracked["initial_box"],
        }
        for frame_number, box in tracked["box_keys"]:
            local = frame_number - span.start
            cx, cy, mw, mh = _clamp_mask_values(
                *_box_to_mask(box, geometry["crop"])
            )
            mask_keys[(local, "mask_x")] = Key(
                channel="mask_x", frame=local, value=cx, ease="linear"
            )
            mask_keys[(local, "mask_y")] = Key(
                channel="mask_y", frame=local, value=cy, ease="linear"
            )
            if request.track_scale:
                mask_keys[(local, "mask_w")] = Key(
                    channel="mask_w", frame=local, value=mw, ease="linear"
                )
                mask_keys[(local, "mask_h")] = Key(
                    channel="mask_h", frame=local, value=mh, ease="linear"
                )
        if tracked["lost_at"] is not None:
            lost_at = tracked["lost_at"]
            last_known = [source_box[0], source_box[1], source_box[2], source_box[3]]
            if tracked["box_keys"]:
                last_known = list(tracked["box_keys"][-1][1])
            alternatives = _alternate_sources(project, seq, target_clip, span)
            hints.append(
                {
                    "action": "tracking_lost",
                    "frame": lost_at,
                    "timecode": seq.timecode(lost_at),
                    "message": (
                        f"Tracking lost the target at frame {lost_at}; manual keys are kept."
                    ),
                    "options": [
                        {
                            "action": "narrow_range",
                            "span": {"start": span.start, "end": lost_at},
                            "reason": "Repair only the confidently tracked interval.",
                        },
                        {
                            "action": "resume_tracking",
                            "resume_at": [
                                {
                                    "frame": lost_at,
                                    "box": [round(value, 6) for value in last_known],
                                }
                            ],
                            "reason": "Restart from the last known box or a corrected anchor.",
                        },
                        {
                            "action": "alternate_source",
                            "options": alternatives,
                            "reason": "Sample a nearby frame from another clip.",
                        },
                    ],
                }
            )
        else:
            alternatives = _alternate_sources(project, seq, target_clip, span)
    else:
        tracking_report = {
            "enabled": False,
            "weighting": request.track_weighting,
            "scale": request.track_scale,
            "step": request.track_step,
            "lost_at": None,
            "resumed": [],
            "segments": [],
            "keys": 0,
            "initial_box": [float(value) for value in source_box],
        }
        alternatives = _alternate_sources(project, seq, target_clip, span)

    correction_frames = []
    for correction in request.corrections:
        if not span.start <= correction.frame < span.end:
            raise ValueError(
                f"Track correction frame {correction.frame} outside repair span "
                f"[{span.start}, {span.end})"
            )
        local = correction.frame - span.start
        correction_frames.append(correction.frame)
        if correction.x is not None or correction.width is not None:
            box_w = correction.width if correction.width is not None else default_w
            if correction.width is not None:
                mw = correction.width / (right - left)
                if not 0 < mw <= 1:
                    raise ValueError("Track correction width falls outside the source frame")
                mask_keys[(local, "mask_w")] = Key(
                    channel="mask_w", frame=local, value=float(mw), ease="linear"
                )
            if correction.x is not None:
                cx = (correction.x + box_w / 2 - left) / (right - left)
                if not 0 <= cx <= 1:
                    raise ValueError("Track correction x falls outside the source frame")
                mask_keys[(local, "mask_x")] = Key(
                    channel="mask_x", frame=local, value=float(cx), ease="linear"
                )
        if correction.y is not None or correction.height is not None:
            box_h = correction.height if correction.height is not None else default_h
            if correction.height is not None:
                mh = correction.height / (bottom - top)
                if not 0 < mh <= 1:
                    raise ValueError(
                        "Track correction height falls outside the source frame"
                    )
                mask_keys[(local, "mask_h")] = Key(
                    channel="mask_h", frame=local, value=float(mh), ease="linear"
                )
            if correction.y is not None:
                cy = (correction.y + box_h / 2 - top) / (bottom - top)
                if not 0 <= cy <= 1:
                    raise ValueError("Track correction y falls outside the source frame")
                mask_keys[(local, "mask_y")] = Key(
                    channel="mask_y", frame=local, value=float(cy), ease="linear"
                )
    mask_key_list = sorted(
        mask_keys.values(), key=lambda key: (key.frame, key.channel)
    )
    picture = Picture(
        fit=target_picture.fit,
        crop=target_picture.crop,
        x=patch_x,
        y=patch_y,
        scale=patch_scale,
        rotation=patch_rotation,
        opacity=1.0,
        grade=target_picture.grade,
        mask=mask,
        keys=(*mask_key_list, *opacity_keys),
        corners=request.corners,
    )
    generated_clip = draft.model_copy(update={"picture": picture})

    patch_track, track_exists = _resolve_patch_track(
        project, seq, request, target_track_index, state, instance
    )
    existing_clip = None
    if track_exists:
        lane = next(t for t in seq.tracks if t.id == patch_track)
        existing_clip = next(
            (clip for clip in lane.clips if clip.id == instance), None
        )
        if existing_clip is not None:
            if old is None:
                raise ValueError(
                    f"Clip ID {instance} already exists; pass a distinct instance or "
                    "remove the existing clip first"
                )
        if lane.locked:
            raise ValueError(f"Patch track {patch_track} is locked")
        if lane.kind != "video":
            raise ValueError("Patch track must be a video track")
        if existing_clip is None and list(seq.tracks).index(lane) <= target_track_index:
            raise ValueError("Patch track must render above the target track")
    if existing_clip is None:
        used = [
            marker.id for marker in seq.markers
        ] + [item.id for item in seq.protected] + [
            transition.id for transition in seq.transitions
        ]
        if instance in used or any(
            clip.id == instance
            for lane in seq.tracks
            for clip in lane.clips
            if not (lane.id == patch_track and track_exists)
        ):
            raise ValueError(
                f"Instance ID {instance} collides with an existing timeline item; "
                "pass a distinct instance"
            )

    base, _, suffixes = _owned_paths(seq.id, patch_track, instance)
    proposed = _clip_leaf_values(generated_clip, seq.id, patch_track, instance)
    current = (
        _clip_leaf_values(existing_clip, seq.id, patch_track, instance)
        if existing_clip is not None
        else {}
    )
    expanded_reset = _expand_reset(reset, base)
    reconciled = reconcile_fields(current, old.get("fields", []) if old else [], proposed, expanded_reset)
    final_clip = _apply_leaf_values(
        existing_clip,
        generated_clip,
        reconciled["final"],
        reconciled["restored"],
        seq.id,
        patch_track,
        instance,
    )
    if existing_clip is not None:
        if final_clip == existing_clip:
            operations: list[Operation] = []
        elif final_clip.model_dump(exclude={"picture"}) == existing_clip.model_dump(
            exclude={"picture"}
        ):
            operations = [
                Visual(
                    sequence=seq.id,
                    track=patch_track,
                    clip_id=instance,
                    settings=final_clip.picture,
                )
            ]
        else:
            operations = [
                Remove(sequence=seq.id, track=patch_track, clip_id=instance),
                Place(sequence=seq.id, track=patch_track, clip=final_clip),
            ]
    else:
        operations = []
        if not track_exists:
            operations.append(AddTrack(sequence=seq.id, track=patch_track, kind="video"))
        operations.append(Place(sequence=seq.id, track=patch_track, clip=final_clip))
    # Validate the whole proposal against the shared engine, including protected
    # ranges and track order, without writing anything.
    merged = apply_edit(project, *operations, root=root) if operations else project

    changes = []
    for path, value in reconciled["final"].items():
        if existing_clip is not None:
            before = current.get(path)
        else:
            before = None
        if before != value:
            changes.append({"path": path, "before": before, "after": value})
    mask_dump = mask.model_dump(mode="json")
    picture_dump = picture.model_dump(mode="json")
    inline_inspection = [
        {
            "action": "inspect",
            "kind": "sheet",
            "window": span.model_dump(),
            "optional": True,
        }
    ]
    hints = [*hints, *inline_inspection]
    if alternatives and not request.track_target:
        hints.append(
            {
                "action": "alternate_source",
                "options": alternatives,
                "optional": True,
            }
        )
    patch_info = {
        "track": patch_track,
        "clip": instance,
        "asset": final_clip.asset,
        "span": span.model_dump(),
        "source_in": str(source_in),
        "source_out": str(source_out),
        "source_offset": str(request.source_offset),
        "source_clip": source_clip.id,
        "source_box": [round(float(value), 6) for value in source_box],
        "source_box_origin": source_box_origin,
        "shift": [float(request.shift[0]), float(request.shift[1])],
        "spatial": {
            "x": final_clip.picture.x,
            "y": final_clip.picture.y,
            "scale": final_clip.picture.scale,
            "rotation": final_clip.picture.rotation,
            "corners": None
            if request.corners is None
            else [[float(x), float(y)] for x, y in request.corners],
        },
        "mask": {
            **mask_dump,
            "source_space": "cropped-normalized",
            "source_box": [round(float(value), 6) for value in source_box],
            "keys": len(mask_key_list),
        },
        "opacity": {
            "keys": opacity_timeline,
            "fade_in": request.fade_in,
            "fade_out": request.fade_out,
            "samples": _fade_samples(picture, span, opacity_timeline),
        },
        "tracking": tracking_report,
        "handles": handles,
        "picture": picture_dump,
        "alternatives": alternatives,
    }
    before_after = {
        "span": span.model_dump(),
        "fade_keys": opacity_timeline,
        "sample_frames": _fade_samples(picture, span, opacity_timeline),
        "full_fade": True,
    }
    report = {
        "kind": "repair",
        "revision": project.revision,
        "instance": instance,
        "label": request.label
        or f"Repair {request.clip_id} region ({request.region[0]:.3f}, "
        f"{request.region[1]:.3f}, {request.region[2]:.3f}, {request.region[3]:.3f})",
        "target": {
            "sequence": seq.id,
            "track": target_track.id,
            "clip": target_clip.id,
            "asset": target_clip.asset,
            "span": target_clip.span.model_dump(),
            "source_in": str(target_clip.map_time(target_clip.span.start, seq.fps)),
            "source_out": str(target_clip.map_time(target_clip.span.end, seq.fps)),
            "region": region_dict(request.region),
            "label": f"{target_clip.id} ({target_clip.asset})",
        },
        "patch": patch_info,
        "operations": [op.model_dump(mode="json") for op in operations],
        "proposed_changes": changes,
        "generated_paths": sorted(reconciled["final"].keys()),
        "manual_overrides": reconciled["overrides"],
        "reset": reconciled["reset"],
        "affected": [{"start": span.start, "end": span.end, "frames": span.length}],
        "warnings": warnings,
        "hints": hints,
        "before_after": before_after,
        "track": {
            "patch_track": patch_track,
            "track_exists": track_exists,
            "clip_exists": existing_clip is not None,
            "patch_track_index": (
                list(merged.sequence(seq.id).tracks).index(
                    next(t for t in merged.sequence(seq.id).tracks if t.id == patch_track)
                )
                if any(t.id == patch_track for t in merged.sequence(seq.id).tracks)
                else None
            ),
        },
        "changed": bool(operations),
        "projected_revision": project.revision + (1 if operations else 0),
        "confidence": 0.9 if not request.track_target else (
            0.75 if tracking_report["lost_at"] is not None else 0.88
        ),
        "corrections": sorted(correction_frames),
        "provenance": {
            "module": "repair",
            "method": "tracked-feathered-patch",
            "base_revision": project.revision,
            "source_mapping": "clip-time-map",
        },
    }
    sidecar = {
        "kind": "repair",
        "component": "editorial.repair",
        "version": "1.0.0",
        "label": report["label"],
        "sequence": seq.id,
        "target": report["target"],
        "patch": patch_info,
        "fields": reconciled["fields"],
        "overrides": reconciled["overrides"],
        "affected": report["affected"],
        "metadata": {
            "patch_track": patch_track,
            "instance": instance,
            "clip": instance,
            "target": {
                "sequence": seq.id,
                "track": target_track.id,
                "clip": target_clip.id,
            },
            "request": request.model_dump(mode="json"),
            "updated_revision": merged.revision,
        },
        "updated_revision": merged.revision,
    }
    return report, operations, {"sidecar": sidecar, "merged": merged}


def plan_repair(
    project: Project, root: Path | str, request: RepairRequest | dict[str, Any]
) -> dict[str, Any]:
    """Return a read-only repair proposal with operations and hints."""
    validated = (
        request
        if isinstance(request, RepairRequest)
        else RepairRequest.model_validate(request)
    )
    report, _, _ = _build_repair(project, root, validated)
    return {**report, "dry_run": True, "applied": False}


def apply_repair(
    store: Store,
    request: RepairRequest | dict[str, Any],
    *,
    expected: int | None = None,
    dry_run: bool = False,
    reset: str | tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Apply a repair in one Store revision, preserving manual overridden fields."""
    validated = (
        request
        if isinstance(request, RepairRequest)
        else RepairRequest.model_validate(request)
    )
    project = store.load()
    if expected is not None and project.revision != expected:
        raise ConflictError(f"Expected revision {expected}, found {project.revision}")
    root = store.path.parent
    report, operations, internal = _build_repair(
        project, root, validated, reset=reset
    )
    if dry_run:
        return {
            **report,
            "dry_run": True,
            "applied": False,
            "revision": project.revision,
            "projected_revision": project.revision + (1 if operations else 0),
            "changed": bool(operations),
        }
    new_project = store.commit(*operations, expected=expected) if operations else project
    # Sidecar records generated ownership after the atomic project commit.
    state = load_editorial_state(root, "repair.json")
    stamp = new_project.revision
    internal["sidecar"]["updated_revision"] = stamp
    internal["sidecar"]["metadata"]["updated_revision"] = stamp
    state["instances"][report["instance"]] = internal["sidecar"]
    save_editorial_state(root, "repair.json", state)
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


def remove_repair(
    store: Store,
    instance: str,
    *,
    expected: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Remove a repair patch after checking it has no manual changes."""
    project = store.load()
    if expected is not None and project.revision != expected:
        raise ConflictError(f"Expected revision {expected}, found {project.revision}")
    root = store.path.parent
    state = load_editorial_state(root, "repair.json")
    record = state["instances"].get(instance)
    if record is None:
        raise ValueError(f"Unknown repair instance: {instance}")
    metadata = record.get("metadata", {})
    sequence_id = record.get("sequence", "main")
    patch_track = metadata.get("patch_track", record.get("patch", {}).get("track"))
    clip_id = metadata.get("clip", instance)
    seq = project.sequence(sequence_id)
    lane = next((t for t in seq.tracks if t.id == patch_track), None)
    clip = (
        next((c for c in lane.clips if c.id == clip_id), None) if lane else None
    )
    if clip is None:
        state["instances"].pop(instance, None)
        save_editorial_state(root, "repair.json", state)
        return {
            "kind": "repair_removal",
            "instance": instance,
            "sequence": sequence_id,
            "changed": False,
            "revision": project.revision,
            "label": record.get("label", instance),
            "message": "The patch clip was already absent; ownership metadata was removed.",
        }
    current = _clip_leaf_values(clip, sequence_id, patch_track, clip_id)
    overrides = []
    for field in record.get("fields", []):
        path = field["path"]
        if path in current and current[path] != field["value"]:
            overrides.append(
                {"path": path, "generated": field["value"], "current": current[path]}
            )
    if overrides and not force:
        paths = ", ".join(item["path"] for item in overrides)
        raise ValueError(
            f"Refusing to remove repair {instance}: manual changes exist at {paths}. "
            "Reset those fields or pass force=True."
        )
    operations = [
        Remove(sequence=sequence_id, track=patch_track, clip_id=clip_id)
    ]
    merged = apply_edit(project, *operations, root=root)
    new_project = store.commit(*operations, expected=expected)
    state["instances"].pop(instance, None)
    save_editorial_state(root, "repair.json", state)
    remaining = any(
        lane.id == patch_track and lane.clips
        for lane in new_project.sequence(sequence_id).tracks
    )
    hints = []
    if not remaining and patch_track:
        hints.append(
            {
                "action": "tidy_track",
                "message": f"Patch track {patch_track} is empty and may be reused.",
                "optional": True,
            }
        )
    return {
        "kind": "repair_removal",
        "instance": instance,
        "sequence": sequence_id,
        "clip": clip_id,
        "track": patch_track,
        "removed_overrides": overrides,
        "changed": merged != project,
        "revision": new_project.revision,
        "previous_revision": project.revision,
        "hints": hints,
        "label": record.get("label", instance),
    }


def inspect_repair(
    project: Project,
    root: Path | str,
    *,
    instance: str | None = None,
    search: str = "",
) -> dict[str, Any]:
    """Report repair ownership, existence and manual overrides."""
    state = load_editorial_state(root, "repair.json")
    rows = []
    needle = search.casefold()
    for key, record in sorted(state["instances"].items()):
        if record.get("kind") != "repair":
            continue
        if instance is not None and key != instance:
            continue
        if needle and needle not in key.casefold() and needle not in record.get(
            "label", ""
        ).casefold():
            continue
        metadata = record.get("metadata", {})
        sequence_id = record.get("sequence", "main")
        patch_track = metadata.get("patch_track", record.get("patch", {}).get("track"))
        clip_id = metadata.get("clip", key)
        seq = next((s for s in project.sequences if s.id == sequence_id), None)
        lane = next((t for t in seq.tracks if t.id == patch_track), None) if seq else None
        clip = next((c for c in lane.clips if c.id == clip_id), None) if lane else None
        overrides = []
        if clip is not None:
            current = _clip_leaf_values(clip, sequence_id, patch_track, clip_id)
            for field in record.get("fields", []):
                path = field["path"]
                if path in current and current[path] != field["value"]:
                    overrides.append(
                        {
                            "path": path,
                            "generated": field["value"],
                            "current": current[path],
                        }
                    )
        rows.append(
            {
                "id": key,
                "component": "editorial.repair",
                "label": record.get("label", key),
                "sequence": sequence_id,
                "exists": clip is not None,
                "patch": {
                    "track": patch_track,
                    "clip": clip_id,
                    "span": None if clip is None else clip.span.model_dump(),
                    "source_in": None
                    if clip is None
                    else str(clip.source_in),
                },
                "target": record.get("target", {}),
                "manual_overrides": overrides,
                "updated_revision": record.get("updated_revision", 0),
                "request": metadata.get("request", {}),
                "fields": len(record.get("fields", [])),
            }
        )
    return {
        "kind": "repair_instances",
        "revision": project.revision,
        "instances": rows,
        "count": len(rows),
    }


# ---------------------------------------------------------------------------
# Before/after loop rendering


def _diff_stats(before: np.ndarray, after: np.ndarray) -> dict[str, Any]:
    difference = np.abs(before.astype(np.int16) - after.astype(np.int16))
    mean_abs = float(difference.mean())
    changed = float((difference.max(axis=2) > 8).mean())
    return {
        "mean_abs_diff": round(mean_abs, 4),
        "changed_pixel_fraction": round(changed, 6),
        "identical": mean_abs < 1e-6,
    }


def _resolve_project(
    value: Project | Store, root: Path | str | None
) -> tuple[Project, Path | None]:
    if isinstance(value, Store):
        return value.load(), value.path.parent
    if isinstance(value, Project):
        return value, Path(root) if root is not None else None
    raise ValueError("Expected a Project or Store")


def before_after_loop(
    before: Project | Store,
    after: Project | Store,
    root: Path | str | None = None,
    output: Path | str | None = None,
    *,
    sequence: str = "main",
    span: FrameRange | dict[str, int] | None = None,
    instance: str | None = None,
    max_frames: int = 12,
    tile_width: int = 320,
    animation: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Render a side-by-side before/after sheet and loop across the full fade."""
    before_project, before_root = _resolve_project(before, root)
    after_project, after_root = _resolve_project(after, root)
    media_root = after_root or before_root
    if media_root is None:
        raise ValueError("Provide the project root or use Store arguments")
    before_seq = before_project.sequence(sequence)
    after_seq = after_project.sequence(sequence)
    changed_clips = []
    before_clips = {c.id: c for t in before_seq.tracks for c in t.clips}
    for track in after_seq.tracks:
        for clip in track.clips:
            previous = before_clips.get(clip.id)
            if previous is None or previous.model_dump() != clip.model_dump():
                changed_clips.append((track, clip))
    if span is None:
        if instance is not None:
            match = next((c for _, c in changed_clips if c.id == instance), None)
            if match is None:
                match = next(
                    (
                        c
                        for t in after_seq.tracks
                        for c in t.clips
                        if c.id == instance
                    ),
                    None,
                )
            if match is None:
                raise ValueError(f"Unknown instance clip for before/after loop: {instance}")
            resolved_span = match.span
        else:
            if not changed_clips:
                raise ValueError("No clip differences between before and after projects")
            resolved_span = FrameRange(
                start=min(clip.span.start for _, clip in changed_clips),
                end=max(clip.span.end for _, clip in changed_clips),
            )
    elif isinstance(span, dict):
        resolved_span = FrameRange.model_validate(span)
    elif isinstance(span, FrameRange):
        resolved_span = span
    else:
        raise ValueError("span must be a FrameRange or {'start','end'}")
    duration = after_seq.duration_frames
    if resolved_span.end > duration or resolved_span.end > before_seq.duration_frames:
        raise ValueError("Before/after span exceeds sequence duration")
    if output is None:
        raise ValueError("Provide an output PNG path")
    output = Path(output)
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    if not isinstance(tile_width, int) or isinstance(tile_width, bool) or tile_width < 16:
        raise ValueError("tile_width must be at least 16 pixels")
    if not isinstance(max_frames, int) or isinstance(max_frames, bool) or max_frames < 2:
        raise ValueError("max_frames must be at least 2")

    target_clips = [
        clip
        for _, clip in changed_clips
        if instance is None or clip.id == instance
    ]
    fade_frames = set()
    for clip in target_clips:
        for key in clip.picture.keys:
            if key.channel == "opacity":
                frame = clip.span.start + key.frame
                if resolved_span.start <= frame < resolved_span.end:
                    fade_frames.add(frame)
    frames = {resolved_span.start, resolved_span.end - 1, *fade_frames}
    count = min(max_frames, resolved_span.length)
    if count > 2:
        for index in range(1, count - 1):
            frames.add(
                round(
                    resolved_span.start
                    + index * (resolved_span.length - 1) / (count - 1)
                )
            )
    chosen = sorted(frames)
    before_pixels = render_frames(before_project, media_root, sequence, chosen)
    after_pixels = render_frames(after_project, media_root, sequence, chosen)
    tile_height = max(1, round(tile_width * after_seq.height / after_seq.width))
    bar = _label_bar_height() - 12
    gap = 10
    row_width = 2 * tile_width + 3 * gap
    sheet_height = len(chosen) * (tile_height + bar) + (len(chosen) + 1) * gap
    sheet = Image.new("RGB", (row_width, sheet_height), (16, 21, 28))
    draw = ImageDraw.Draw(sheet)
    font = _default_font(13)
    small = _default_font(11)
    rows = []
    loop_tiles = []
    for index, frame in enumerate(chosen):
        y = gap + index * (tile_height + bar + gap)
        before_tile = Image.fromarray(before_pixels[frame]).resize(
            (tile_width, tile_height), Image.Resampling.LANCZOS
        )
        after_tile = Image.fromarray(after_pixels[frame]).resize(
            (tile_width, tile_height), Image.Resampling.LANCZOS
        )
        sheet.paste(before_tile, (gap, y))
        sheet.paste(after_tile, (gap * 2 + tile_width, y))
        opacity = None
        for _, clip in changed_clips:
            if clip.span.start <= frame < clip.span.end and (
                instance is None or clip.id == instance
            ):
                value = clip.picture.at("opacity", frame - clip.span.start, clip.picture.opacity)
                opacity = round(float(value), 4)
                break
        timecode = after_seq.timecode(frame)
        left_text = f"BEFORE  {timecode}  f{frame}"
        right_text = f"AFTER  {timecode}  f{frame}"
        if opacity is not None:
            right_text += f"  opacity={opacity:.2f}"
        for x, text in (
            (gap, left_text),
            (gap * 2 + tile_width, right_text),
        ):
            draw.rectangle(
                (x, y + tile_height, x + tile_width, y + tile_height + bar),
                fill=(24, 31, 41),
            )
            draw.text((x + 7, y + tile_height + 3), text, fill=(232, 240, 248), font=font)
        stats = _diff_stats(before_pixels[frame], after_pixels[frame])
        rows.append(
            {
                "frame": frame,
                "timecode": timecode,
                "opacity": opacity,
                "before": {"x": gap, "y": y, "width": tile_width, "height": tile_height},
                "after": {
                    "x": gap * 2 + tile_width,
                    "y": y,
                    "width": tile_width,
                    "height": tile_height,
                },
                **stats,
            }
        )
        pair = Image.new("RGB", (2 * tile_width + gap, tile_height + bar), (16, 21, 28))
        pair.paste(before_tile, (0, 0))
        pair.paste(after_tile, (tile_width + gap, 0))
        pair_draw = ImageDraw.Draw(pair)
        pair_draw.rectangle((0, tile_height, pair.width, tile_height + bar), fill=(24, 31, 41))
        pair_draw.text((7, tile_height + 3), left_text, fill=(232, 240, 248), font=small)
        pair_draw.text(
            (tile_width + gap + 7, tile_height + 3),
            right_text,
            fill=(232, 240, 248),
            font=small,
        )
        loop_tiles.append(pair)
    buffer = io.BytesIO()
    sheet.save(buffer, format="PNG")
    atomic_write_bytes(output, buffer.getvalue())
    animation_path = None
    if animation:
        animation_path = output.with_suffix(".gif")
        if animation_path.exists() and not overwrite:
            raise FileExistsError(animation_path)
        gif_buffer = io.BytesIO()
        loop_tiles[0].save(
            gif_buffer,
            format="GIF",
            save_all=True,
            append_images=loop_tiles[1:],
            duration=250,
            loop=0,
        )
        atomic_write_bytes(animation_path, gif_buffer.getvalue())
    fade_keys = []
    for clip in target_clips:
        for key in clip.picture.keys:
            if key.channel == "opacity":
                fade_keys.append(
                    {
                        "clip": clip.id,
                        "frame": clip.span.start + key.frame,
                        "value": key.value,
                    }
                )
    fade_keys.sort(key=lambda item: (item["frame"], item["clip"]))
    return {
        "kind": "before_after_loop",
        "sequence": sequence,
        "output": str(output),
        "animation": None if animation_path is None else str(animation_path),
        "width": row_width,
        "height": sheet_height,
        "tile_width": tile_width,
        "tile_height": tile_height,
        "span": resolved_span.model_dump(),
        "frames": rows,
        "fade_keys": fade_keys,
        "loop": {
            "frames": [row["frame"] for row in rows],
            "duration_ms": 250,
            "loop": 0,
        },
        "identical_frames": [row["frame"] for row in rows if row["identical"]],
        "changed_frames": [row["frame"] for row in rows if not row["identical"]],
        "revision": {
            "before": before_project.revision,
            "after": after_project.revision,
        },
        "provenance": {"renderer": "software-frame-sampler"},
    }
