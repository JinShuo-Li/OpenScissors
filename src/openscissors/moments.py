"""Find a moment: contact sheets, audio excerpts, cut neighborhoods and selection.

All coordinates returned by this module are explicit:

* timeline coordinates are half-open integer frame spans ``[start, end)``;
* source coordinates are exact rational seconds rendered as strings;
* regions are normalized canvas rectangles ``{x, y, width, height}`` in ``[0, 1]``;
* source boxes use full-frame normalized coordinates before any crop transform.

Every result carries a stable ID, a human-readable label, provenance and an
optional list of inspection hints.  Nothing here writes to the project
document; contact sheets and audio excerpts are review artifacts.
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import math
import os
import tempfile
import wave
from collections.abc import Sequence as SequenceType
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .components import handle_availability
from .inspection import inspect
from .layers import rasterize
from .model import Clip, Project, Sequence
from .observations import is_stale
from .timing import FrameRange
from .video import Reader, compose, region_spec, source_frame

# ---------------------------------------------------------------------------
# Shared deterministic helpers (used by repair and typography as well)


def atomic_write_bytes(path: Path | str, data: bytes) -> Path:
    """Write bytes through a sibling temporary file and atomic rename."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
    )
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return target


def editorial_state_path(root: Path | str, name: str) -> Path:
    return Path(root) / ".osc" / "editorial" / name


def load_editorial_state(root: Path | str, name: str) -> dict[str, Any]:
    """Read project-local editorial ownership metadata; absent means empty."""
    path = editorial_state_path(root, name)
    if not path.is_file():
        return {"schema_version": 1, "instances": {}}
    try:
        state = json.loads(path.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid editorial state file {path}: {exc}") from exc
    if not isinstance(state, dict) or not isinstance(state.get("instances", {}), dict):
        raise ValueError(f"Invalid editorial state file {path}")
    state.setdefault("schema_version", 1)
    state.setdefault("instances", {})
    return state


def save_editorial_state(root: Path | str, name: str, state: dict[str, Any]) -> Path:
    payload = json.dumps(state, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    return atomic_write_bytes(editorial_state_path(root, name), payload.encode("utf8"))


def parse_reset(reset: str | SequenceType[str] | None) -> tuple[str, ...]:
    if reset is None:
        return ()
    if isinstance(reset, str):
        return (reset,) if reset else ()
    return tuple(item for item in reset if isinstance(item, str) and item)


def reset_matches(path: str, patterns: SequenceType[str]) -> bool:
    for pattern in patterns:
        if pattern == "*" or pattern == path:
            return True
        if path.startswith(pattern.rstrip("/") + "/"):
            return True
        if fnmatch.fnmatch(path, pattern):
            return True
    return False


def _descendant_reset_match(prefix: str, value: Any, reset: SequenceType[str]) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{prefix}/{key}"
            if reset_matches(child_path, reset) or _descendant_reset_match(
                child_path, child, reset
            ):
                return True
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_path = f"{prefix}/{index}"
            if reset_matches(child_path, reset) or _descendant_reset_match(
                child_path, child, reset
            ):
                return True
    return False


def reconcile_fields(
    current: dict[str, Any],
    old_fields: SequenceType[dict[str, Any]],
    proposed: dict[str, Any],
    reset: SequenceType[str] = (),
) -> dict[str, Any]:
    """Merge proposed generated values over previous ownership records.

    A field whose current value differs from the previously generated value is a
    manual user change and is preserved unless a reset pattern matches its path.
    ``current`` contains only paths that currently exist in the document.
    """
    old_by_path = {field["path"]: field for field in old_fields}
    final: dict[str, Any] = {}
    fields: list[dict[str, Any]] = []
    overrides: list[dict[str, Any]] = []
    restored: list[dict[str, Any]] = []
    reset_paths: list[str] = []
    for path, value in proposed.items():
        old = old_by_path.get(path)
        exists = path in current
        cur = current.get(path)
        forced = reset_matches(path, reset) or (
            old is not None
            and exists
            and isinstance(cur, (dict, list))
            and _descendant_reset_match(path, cur, reset)
        )
        if forced:
            reset_paths.append(path)
        manual = old is not None and exists and cur != old["value"]
        if manual and not forced:
            final[path] = cur
            overrides.append({"path": path, "generated": old["value"], "current": cur})
            fields.append(dict(old))
        else:
            final[path] = value
            original = old["original"] if old is not None else (cur if exists else None)
            existed = old["existed"] if old is not None else exists
            fields.append(
                {"path": path, "value": value, "original": original, "existed": existed}
            )
    for path, old in old_by_path.items():
        if path in proposed:
            continue
        exists = path in current
        cur = current.get(path)
        forced = reset_matches(path, reset) or (
            exists
            and isinstance(cur, (dict, list))
            and _descendant_reset_match(path, cur, reset)
        )
        if exists and cur != old["value"] and not forced:
            overrides.append({"path": path, "generated": old["value"], "current": cur})
            continue
        if exists and cur == old["value"] and not forced:
            restored.append(
                {"path": path, "value": old["original"], "existed": old["existed"]}
            )
            fields.append({**old, "value": old["original"], "existed": old["existed"]})
    return {
        "final": final,
        "fields": fields,
        "overrides": overrides,
        "restored": restored,
        "reset": reset_paths,
    }


# ---------------------------------------------------------------------------
# Coordinate and formatting helpers


def _finite(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def normalize_region(
    region: Any, label: str = "region"
) -> tuple[float, float, float, float]:
    """Validate a normalized canvas rectangle as (x, y, width, height)."""
    if isinstance(region, dict):
        try:
            values = (
                region["x"],
                region["y"],
                region.get("width", region.get("w")),
                region.get("height", region.get("h")),
            )
        except KeyError as exc:
            raise ValueError(f"{label} requires x, y, width and height") from exc
    elif isinstance(region, (list, tuple)) and len(region) == 4:
        values = tuple(region)
    else:
        raise ValueError(f"{label} must be x, y, width, height")
    x, y, width, height = (_finite(v, label) for v in values)
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise ValueError(f"{label} must lie inside the normalized canvas")
    if x + width > 1 + 1e-6 or y + height > 1 + 1e-6:
        raise ValueError(f"{label} must lie inside the normalized canvas")
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    width = min(width, 1.0 - x)
    height = min(height, 1.0 - y)
    return x, y, width, height


def region_dict(region: Any, label: str = "region") -> dict[str, float]:
    x, y, width, height = normalize_region(region, label)
    return {"x": x, "y": y, "width": width, "height": height}


def as_rational(value: Any, label: str = "time") -> Fraction:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an exact rational or seconds")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} must be finite")
        return Fraction(str(value))
    try:
        return Fraction(value)
    except (TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"{label} must be an exact rational or seconds") from exc


def region_overlap(
    region: tuple[float, float, float, float], bbox: SequenceType[float]
) -> float:
    rx, ry, rw, rh = region
    bx0, by0, bx1, by1 = bbox
    ix0, iy0 = max(rx, bx0), max(ry, by0)
    ix1, iy1 = min(rx + rw, bx1), min(ry + rh, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return ((ix1 - ix0) * (iy1 - iy0)) / (rw * rh)


def _default_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size)
    except OSError:
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()


def _label_bar_height() -> int:
    return 42


# ---------------------------------------------------------------------------
# Frame sampling


def render_frames(
    project: Project,
    root: Path | str,
    sequence: str,
    frames: SequenceType[int],
) -> dict[int, np.ndarray]:
    """Composite requested timeline frames through the shared video pipeline."""
    root = Path(root)
    seq = project.sequence(sequence)
    duration = seq.duration_frames
    if not duration:
        raise ValueError("Sequence has no clips")
    ordered = sorted(dict.fromkeys(frames))
    for frame in ordered:
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise ValueError(f"Frame must be an integer: {frame!r}")
        if not 0 <= frame < duration:
            raise ValueError(f"Frame {frame} outside sequence duration [0, {duration})")
    result: dict[int, np.ndarray] = {}
    with ExitStack() as stack:
        readers: dict[str, Reader] = {}
        for frame in ordered:
            window = FrameRange(start=frame, end=frame + 1)
            layers, paths, _ = region_spec(project, seq, window, root)

            def read(clip: Clip, n: int, paths=paths) -> np.ndarray:
                asset = project.asset(clip.asset)
                if asset.kind != "media":
                    return rasterize(asset, seq.width, seq.height, root)
                if clip.id not in readers:
                    readers[clip.id] = Reader(stack, paths[clip.id])
                image = source_frame(readers[clip.id], clip, seq, n)
                info = asset.info
                if info.rotation and paths[clip.id] == root / asset.path:
                    return np.rot90(image, info.rotation // 90).copy()
                return image

            result[frame] = compose(seq, frame, layers, read, root)
    return result


def _active_clips(
    seq: Sequence, frame: int, *, kinds: tuple[str, ...] = ("video", "audio")
) -> list[tuple[int, Any, Clip]]:
    rows = []
    for index, track in enumerate(seq.tracks):
        if track.kind not in kinds or track.muted:
            continue
        for clip in track.clips:
            if clip.enabled and clip.span.start <= frame < clip.span.end:
                rows.append((index, track, clip))
    return rows


def _clip_source_at(clip: Clip, frame: int, fps: Fraction) -> dict[str, Any]:
    left = clip.map_time(frame, fps)
    right = clip.map_time(frame + 1, fps)
    return {
        "time": str(left),
        "frame": {"start": str(min(left, right)), "end": str(max(left, right))},
        "reversed": right < left,
    }


def _asset_kind(project: Project, clip: Clip) -> str:
    if clip.nested:
        return "nested"
    try:
        return project.asset(clip.asset).kind
    except ValueError:
        return "missing"


def _typography_masters(root: Path | str) -> dict[str, dict[str, Any]]:
    path = editorial_state_path(root, "typography.json")
    if not path.is_file():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError):
        return {}
    masters: dict[str, dict[str, Any]] = {}
    for asset_id, entry in state.get("assets", {}).items():
        if isinstance(entry, dict):
            masters[asset_id] = entry
    return masters


# ---------------------------------------------------------------------------
# Geometry of a picture layer on the canvas


def _layer_source_box(project: Project, seq: Sequence, clip: Clip, asset: Any):
    if not clip.nested and asset.kind == "card":
        x, y, width, height = asset.card.box
        return (float(x), float(y), float(x + width), float(y + height))
    return (0.0, 0.0, 1.0, 1.0)


def map_layer_box(
    project: Project,
    seq: Sequence,
    clip: Clip,
    frame: int,
    source_box: tuple[float, float, float, float] | None = None,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Map a normalized source rectangle through a clip's picture transform."""
    picture = clip.picture
    n = frame - clip.span.start
    asset = project.asset(clip.asset) if not clip.nested else None
    if asset is not None and asset.kind == "image" and root is not None:
        try:
            with Image.open(Path(root) / asset.path) as image:
                src_w, src_h = float(image.width), float(image.height)
        except Exception:  # noqa: BLE001
            src_w, src_h = float(seq.width), float(seq.height)
    elif clip.nested:
        child = project.sequence(clip.asset)
        src_w, src_h = float(child.width), float(child.height)
    elif asset is not None and asset.kind == "media":
        src_w = float(asset.info.width or seq.width)
        src_h = float(asset.info.height or seq.height)
        if asset.info.rotation % 180 == 90:
            src_w, src_h = src_h, src_w
    else:
        src_w, src_h = float(seq.width), float(seq.height)
    box = source_box or _layer_source_box(project, seq, clip, asset)
    u0, v0, u1, v1 = box
    left, top, right, bottom = picture.crop
    cw, ch = max(1e-9, (right - left) * src_w), max(1e-9, (bottom - top) * src_h)

    def value(name: str) -> float:
        return picture.at(name, n, float(getattr(picture, name)))

    corners_norm = [
        ((u0 - left) / (right - left), (v0 - top) / (bottom - top)),
        ((u1 - left) / (right - left), (v0 - top) / (bottom - top)),
        ((u1 - left) / (right - left), (v1 - top) / (bottom - top)),
        ((u0 - left) / (right - left), (v1 - top) / (bottom - top)),
    ]
    width, height = float(seq.width), float(seq.height)
    if picture.corners:
        c = np.asarray(picture.corners, np.float64) * np.array([width, height])
        tl, tr, br, bl = c
        points = [
            (1 - cx) * (1 - cy) * tl
            + cx * (1 - cy) * tr
            + cx * cy * br
            + (1 - cx) * cy * bl
            for cx, cy in corners_norm
        ]
    else:
        sx, sy = width / cw, height / ch
        if picture.fit != "stretch":
            sx = sy = (min if picture.fit == "contain" else max)(sx, sy)
        matrix = _rotation_matrix(value, sx, sy)
        matrix[:, 2] = (
            np.array([width * value("x"), height * value("y")]) - matrix[:, :2] @ (np.array([cw, ch]) / 2)
        )
        points = [matrix[:, :2] @ (np.array(pt) * np.array([cw, ch])) + matrix[:, 2] for pt in corners_norm]
    pts = [(float(p[0] / width), float(p[1] / height)) for p in points]
    xs = [min(max(p[0], 0.0), 1.0) for p in pts]
    ys = [min(max(p[1], 0.0), 1.0) for p in pts]
    bbox = [min(xs), min(ys), max(xs), max(ys)]
    return {
        "bbox": bbox,
        "corners": [[round(x, 6), round(y, 6)] for x, y in pts],
        "source_box": [float(v) for v in box],
        "source_size": [src_w, src_h],
    }


def _rotation_matrix(value, sx: float, sy: float) -> np.ndarray:
    import cv2

    matrix = cv2.getRotationMatrix2D(
        (0, 0), float(value("rotation")), float(value("scale"))
    )
    matrix[:, :2] *= [sx, sy]
    return matrix.astype(np.float64)


# ---------------------------------------------------------------------------
# Contact sheets


def _frame_overview(
    project: Project, seq: Sequence, frame: int
) -> tuple[list[dict[str, Any]], list[str]]:
    rows = []
    labels = []
    for _, track, clip in reversed(_active_clips(seq, frame, kinds=("video",))):
        kind = _asset_kind(project, clip)
        label = clip.id if kind != "missing" else f"{clip.id} (missing)"
        labels.append(f"{track.id}/{clip.id}")
        rows.append(
            {
                "track": track.id,
                "clip": clip.id,
                "asset": clip.asset,
                "asset_kind": kind,
                "label": label,
                "source": _clip_source_at(clip, frame, seq.fps),
                "span": {"start": clip.span.start, "end": clip.span.end},
            }
        )
    return rows, labels


def contact_sheet(
    project: Project,
    root: Path | str,
    output: Path | str,
    *,
    sequence: str = "main",
    window: FrameRange | dict[str, int] | None = None,
    frames: SequenceType[int] | None = None,
    columns: int = 4,
    tile_width: int = 320,
    labels: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Render timestamped video frames into one deterministic PNG grid."""
    seq = project.sequence(sequence)
    duration = seq.duration_frames
    if not duration:
        raise ValueError("Sequence has no clips")
    if window is None:
        resolved = FrameRange(start=0, end=duration)
    elif isinstance(window, dict):
        resolved = FrameRange.model_validate(window)
    elif isinstance(window, FrameRange):
        resolved = window
    else:
        raise ValueError("window must be a FrameRange or {'start','end'}")
    if resolved.end > duration:
        raise ValueError(
            f"Window [{resolved.start}, {resolved.end}) exceeds sequence duration {duration}"
        )
    if not isinstance(columns, int) or isinstance(columns, bool) or columns < 1:
        raise ValueError("columns must be a positive integer")
    if not isinstance(tile_width, int) or isinstance(tile_width, bool) or tile_width < 16:
        raise ValueError("tile_width must be at least 16 pixels")
    output = Path(output)
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    if frames is None:
        count = min(12, resolved.length)
        chosen = (
            [resolved.start]
            if count == 1
            else [
                round(resolved.start + i * (resolved.length - 1) / (count - 1))
                for i in range(count)
            ]
        )
    else:
        chosen = sorted(dict.fromkeys(frames))
        if not chosen:
            raise ValueError("frames cannot be empty")
        for frame in chosen:
            if not isinstance(frame, int) or isinstance(frame, bool):
                raise ValueError(f"Frame must be an integer: {frame!r}")
            if not resolved.start <= frame < resolved.end:
                raise ValueError(
                    f"Frame {frame} outside contact sheet window "
                    f"[{resolved.start}, {resolved.end})"
                )
    pixels = render_frames(project, root, sequence, chosen)
    tile_height = max(1, round(tile_width * seq.height / seq.width))
    bar = _label_bar_height() if labels else 0
    gap = 10
    rows_count = math.ceil(len(chosen) / columns)
    sheet_width = columns * tile_width + (columns + 1) * gap
    sheet_height = rows_count * (tile_height + bar) + (rows_count + 1) * gap
    sheet = Image.new("RGB", (sheet_width, sheet_height), (16, 21, 28))
    draw = ImageDraw.Draw(sheet)
    font = _default_font(13)
    small = _default_font(11)
    entries = []
    for index, frame in enumerate(chosen):
        row, column = divmod(index, columns)
        x = gap + column * (tile_width + gap)
        y = gap + row * (tile_height + bar + gap)
        tile = Image.fromarray(pixels[frame]).resize(
            (tile_width, tile_height), Image.Resampling.LANCZOS
        )
        sheet.paste(tile, (x, y))
        clips, clip_labels = _frame_overview(project, seq, frame)
        timecode = seq.timecode(frame)
        entry = {
            "frame": frame,
            "seconds": str(Fraction(frame, 1) / seq.fps),
            "timecode": timecode,
            "x": x,
            "y": y,
            "width": tile_width,
            "height": tile_height,
            "clips": clips,
            "label": f"{timecode}  frame {frame}",
        }
        entries.append(entry)
        if labels:
            draw.rectangle(
                (x, y + tile_height, x + tile_width, y + tile_height + bar),
                fill=(24, 31, 41),
            )
            first = f"{timecode}  f{frame}  {frame / float(seq.fps):.2f}s"
            second = " | ".join(clip_labels) if clip_labels else "(empty)"
            if len(second) > 54:
                second = second[:51] + "..."
            draw.text((x + 7, y + tile_height + 4), first, fill=(232, 240, 248), font=font)
            draw.text((x + 7, y + tile_height + 22), second, fill=(150, 168, 188), font=small)
    buffer = io.BytesIO()
    sheet.save(buffer, format="PNG", optimize=False)
    atomic_write_bytes(output, buffer.getvalue())
    digest = hashlib.sha256(buffer.getvalue()).hexdigest()
    return {
        "kind": "contact_sheet",
        "revision": project.revision,
        "sequence": seq.id,
        "window": resolved.model_dump(),
        "output": str(output),
        "width": sheet_width,
        "height": sheet_height,
        "columns": columns,
        "rows": rows_count,
        "tile_width": tile_width,
        "tile_height": tile_height,
        "frames": entries,
        "sha256": digest,
        "hints": [
            {
                "action": "inspect",
                "kind": "sheet",
                "window": resolved.model_dump(),
                "optional": True,
            }
        ],
        "provenance": {
            "renderer": "software-frame-sampler",
            "project_revision": project.revision,
        },
    }


# ---------------------------------------------------------------------------
# Audio excerpts


def audio_excerpt(
    project: Project,
    root: Path | str,
    output: Path | str,
    *,
    sequence: str = "main",
    window: FrameRange | dict[str, int] | None = None,
    solo: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Export a short 24-bit WAV excerpt from the continuous audio mix."""
    seq = project.sequence(sequence)
    duration = seq.duration_frames
    if not duration:
        raise ValueError("Sequence has no clips")
    if window is None:
        resolved = FrameRange(start=0, end=duration)
    elif isinstance(window, dict):
        resolved = FrameRange.model_validate(window)
    elif isinstance(window, FrameRange):
        resolved = window
    else:
        raise ValueError("window must be a FrameRange or {'start','end'}")
    if resolved.end > duration:
        raise ValueError(
            f"Window [{resolved.start}, {resolved.end}) exceeds sequence duration {duration}"
        )
    audio_tracks = [t.id for t in seq.tracks if t.kind == "audio"]
    if solo is not None and solo not in audio_tracks:
        raise ValueError(f"Unknown audio track: {solo}")
    output = Path(output)
    report = inspect(
        project,
        Path(root),
        "listen",
        output,
        sequence=seq.id,
        window=resolved,
        solo=solo,
        overwrite=overwrite,
    )
    with wave.open(str(output), "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        count = wav.getnframes()
        raw = wav.readframes(count)
    if width == 3:
        parts = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        values = (
            parts[:, 0].astype(np.int32)
            | (parts[:, 1].astype(np.int32) << 8)
            | (parts[:, 2].astype(np.int32) << 16)
        )
        values = np.where(values & 0x800000, values - 0x1000000, values).astype(np.float32)
        values /= 8388608.0
    elif width == 2:
        values = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        values = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        values = np.zeros(0, dtype=np.float32)
    peak = float(np.max(np.abs(values))) if values.size else 0.0
    rms = float(np.sqrt(np.mean(values.astype(np.float64) ** 2))) if values.size else 0.0

    def db(value: float):
        return round(20 * math.log10(value), 3) if value > 0 else None

    clips = []
    for track in seq.tracks:
        if track.kind != "audio" or (solo is not None and track.id != solo):
            continue
        for clip in track.clips:
            if not clip.enabled:
                continue
            overlap = clip.span.intersect(resolved)
            if overlap is None:
                continue
            clips.append(
                {
                    "track": track.id,
                    "clip": clip.id,
                    "asset": clip.asset,
                    "span": clip.span.model_dump(),
                    "source": {
                        "start": str(clip.map_time(overlap.start, seq.fps)),
                        "end": str(clip.map_time(overlap.end, seq.fps)),
                    },
                }
            )
    return {
        **report,
        "kind": "audio_excerpt",
        "sequence": seq.id,
        "output": str(output),
        "timecode": {
            "start": seq.timecode(resolved.start),
            "end": seq.timecode(resolved.end - 1),
        },
        "samples": {
            "start": seq.sample_at(resolved.start),
            "end": seq.sample_at(resolved.end),
            "count": count,
        },
        "audio": {
            "channels": channels,
            "sample_rate": rate,
            "sample_width_bytes": width,
            "frames": count,
            "duration": str(Fraction(count, rate)),
            "peak": round(peak, 6),
            "peak_dbfs": db(peak),
            "rms": round(rms, 6),
            "rms_dbfs": db(rms),
            "silent": peak < 1e-5,
        },
        "clips": clips,
        "label": f"Audio {resolved.start}-{resolved.end}",
        "hints": [
            {
                "action": "inspect",
                "kind": "listen",
                "window": resolved.model_dump(),
                "optional": True,
            }
        ],
        "provenance": {"mix": "continuous-graph", "tool": "ffmpeg-pcm_s24le"},
    }


# ---------------------------------------------------------------------------
# Source to occurrence maps


def _first_true(lo: int, hi: int, predicate) -> int | None:
    answer = None
    while lo < hi:
        mid = (lo + hi) // 2
        if predicate(mid):
            answer = mid
            hi = mid
        else:
            lo = mid + 1
    return answer


def _overlap_frames(
    clip: Clip, fps: Fraction, source_start: Fraction, source_end: Fraction
) -> tuple[int, int, Fraction, Fraction] | None:
    start, end = clip.span.start, clip.span.end

    def at(frame: int) -> Fraction:
        return clip.map_time(frame, fps)

    first, last = at(start), at(end)
    if first == last:
        if source_start <= first < source_end:
            return start, end, first, first
        return None
    if first < last:
        a = _first_true(start, end, lambda n: at(n + 1) > source_start)
        if a is None:
            return None
        b = _first_true(start, end, lambda n: at(n) >= source_end)
        if b is None:
            b = end
        if b <= a:
            return None
        low = max(source_start, at(a))
        high = min(source_end, at(b))
        if high <= low:
            return None
        return a, b, low, high
    a = _first_true(start, end, lambda n: at(n + 1) < source_end)
    if a is None:
        return None
    b = _first_true(start, end, lambda n: at(n) <= source_start)
    if b is None:
        b = end
    if b <= a:
        return None
    low = max(source_start, at(b))
    high = min(source_end, at(a))
    if high <= low:
        return None
    return a, b, low, high


def _clip_occurrences(
    project: Project, seq: Sequence
) -> dict[tuple[str, str], int]:
    """Occurrence index of every clip grouped per asset in timeline order."""
    groups: dict[str, list[tuple[int, int, str, str]]] = {}
    for track_index, track in enumerate(seq.tracks):
        for clip in track.clips:
            groups.setdefault(clip.asset, []).append(
                (clip.span.start, track_index, track.id, clip.id)
            )
    result: dict[tuple[str, str], int] = {}
    for rows in groups.values():
        for occurrence, (_, _, track_id, clip_id) in enumerate(sorted(rows)):
            result[(track_id, clip_id)] = occurrence
    return result


def map_source_range(
    project: Project,
    sequence: str = "main",
    *,
    start: Any,
    end: Any,
    asset: str | None = None,
    clip_id: str | None = None,
    track: str | None = None,
    include_disabled: bool = False,
) -> dict[str, Any]:
    """Map a source interval to every timeline occurrence through clip time maps."""
    seq = project.sequence(sequence)
    source_start = as_rational(start, "source start")
    source_end = as_rational(end, "source end")
    if source_start < 0 or source_end <= source_start:
        raise ValueError("Source range requires 0 <= start < end")
    if track is not None and all(t.id != track for t in seq.tracks):
        raise ValueError(f"Unknown track: {track}")
    occurrences = _clip_occurrences(project, seq)
    rows: list[dict[str, Any]] = []
    for track_index, lane in enumerate(seq.tracks):
        if track is not None and lane.id != track:
            continue
        for clip in lane.clips:
            if not include_disabled and not clip.enabled:
                continue
            if clip_id is not None and clip.id != clip_id:
                continue
            if asset is not None and clip.asset != asset:
                continue
            mapped = _overlap_frames(clip, seq.fps, source_start, source_end)
            if mapped is None:
                continue
            first, last, low, high = mapped
            first_source = clip.map_time(clip.span.start, seq.fps)
            last_source = clip.map_time(clip.span.end, seq.fps)
            reversed_clip = last_source < first_source
            hold = first_source == last_source
            occurrence = occurrences.get((lane.id, clip.id), 0)
            rows.append(
                {
                    "id": f"occurrence:{seq.id}:{lane.id}:{clip.id}:{first}",
                    "label": f"{clip.id} @ {first}-{last} ({lane.id})",
                    "kind": "occurrence",
                    "sequence": seq.id,
                    "track": lane.id,
                    "track_index": track_index,
                    "track_kind": lane.kind,
                    "clip": clip.id,
                    "asset": clip.asset,
                    "asset_kind": _asset_kind(project, clip),
                    "occurrence": occurrence,
                    "enabled": clip.enabled,
                    "source": {
                        "start": str(low),
                        "end": str(high),
                        "requested": {"start": str(source_start), "end": str(source_end)},
                        "clip_start": str(min(first_source, last_source)),
                        "clip_end": str(max(first_source, last_source)),
                    },
                    "timeline": {"start": first, "end": last},
                    "span": clip.span.model_dump(),
                    "reversed": reversed_clip,
                    "hold": hold,
                    "rate": str(clip.rate),
                    "end_rate": None if clip.end_rate is None else str(clip.end_rate),
                    "confidence": 1.0,
                    "affected": [{"start": first, "end": last}],
                    "provenance": {
                        "method": "clip-time-map",
                        "clip": clip.id,
                        "sequence_fps": str(seq.fps),
                    },
                }
            )
    rows.sort(
        key=lambda row: (
            row["timeline"]["start"],
            row["track_index"],
            row["clip"],
        )
    )
    for index, row in enumerate(rows):
        row["match_index"] = index
    return {
        "kind": "source_occurrences",
        "revision": project.revision,
        "sequence": seq.id,
        "source": {
            "asset": asset,
            "start": str(source_start),
            "end": str(source_end),
        },
        "occurrences": rows,
        "count": len(rows),
        "ambiguous": len(rows) > 1,
        "hints": [
            {
                "action": "select",
                "by": "clip_id",
                "options": sorted({row["clip"] for row in rows}),
            }
        ]
        if len(rows) > 1
        else [],
        "provenance": {"method": "clip-time-map"},
    }


def timeline_to_source(
    project: Project,
    sequence: str = "main",
    frame: int = 0,
    *,
    track: str | None = None,
) -> dict[str, Any]:
    """Report active clips and their exact source times at one timeline frame."""
    seq = project.sequence(sequence)
    duration = seq.duration_frames
    if not duration:
        raise ValueError("Sequence has no clips")
    if isinstance(frame, bool) or not isinstance(frame, int):
        raise ValueError("frame must be an integer")
    if not 0 <= frame < duration:
        raise ValueError(f"Frame {frame} outside sequence duration [0, {duration})")
    if track is not None and all(t.id != track for t in seq.tracks):
        raise ValueError(f"Unknown track: {track}")
    occurrences = _clip_occurrences(project, seq)
    rows = []
    for index, lane in enumerate(seq.tracks):
        if track is not None and lane.id != track:
            continue
        for clip in lane.clips:
            if not clip.enabled or not clip.span.start <= frame < clip.span.end:
                continue
            rows.append(
                {
                    "id": f"clip:{seq.id}:{lane.id}:{clip.id}",
                    "label": f"{clip.id} ({lane.id})",
                    "kind": "clip",
                    "track": lane.id,
                    "track_index": index,
                    "track_kind": lane.kind,
                    "clip": clip.id,
                    "asset": clip.asset,
                    "asset_kind": _asset_kind(project, clip),
                    "occurrence": occurrences.get((lane.id, clip.id), 0),
                    "timeline": {
                        "frame": frame,
                        "span": clip.span.model_dump(),
                        "timecode": seq.timecode(frame),
                    },
                    "source": _clip_source_at(clip, frame, seq.fps),
                    "affected": [clip.span.model_dump()],
                    "confidence": 0.99,
                    "provenance": {"method": "clip-time-map"},
                }
            )
    return {
        "kind": "timeline_to_source",
        "revision": project.revision,
        "sequence": seq.id,
        "frame": frame,
        "timecode": seq.timecode(frame),
        "rows": rows,
        "clips": rows,
        "count": len(rows),
    }


def cut_neighborhood(
    project: Project,
    sequence: str = "main",
    *,
    frame: int | None = None,
    clip_id: str | None = None,
    before: int = 1,
    after: int = 1,
) -> dict[str, Any]:
    """Inspect cuts, handles, transitions and gaps around a frame or clip."""
    seq = project.sequence(sequence)
    if not isinstance(before, int) or isinstance(before, bool) or before < 0:
        raise ValueError("before must be a non-negative integer")
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        raise ValueError("after must be a non-negative integer")
    center_clip = None
    center_track = None
    if clip_id is not None:
        for lane in seq.tracks:
            for clip in lane.clips:
                if clip.id == clip_id:
                    center_clip, center_track = clip, lane
                    break
            if center_clip is not None:
                break
        if center_clip is None:
            raise ValueError(f"Unknown clip: {clip_id}")
        center_frame = center_clip.span.start
    elif frame is not None:
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise ValueError("frame must be an integer")
        duration = seq.duration_frames
        if not 0 <= frame < max(1, duration):
            raise ValueError(f"Frame {frame} outside sequence duration")
        center_frame = frame
        for lane in seq.tracks:
            for clip in lane.clips:
                if clip.enabled and clip.span.start <= frame < clip.span.end:
                    center_clip, center_track = clip, lane
                    break
            if center_clip is not None:
                break
    else:
        raise ValueError("Provide frame or clip_id")

    tracks_report = []
    boundaries = []
    gaps = []
    for lane in seq.tracks:
        clips = list(lane.clips)
        anchor_index = None
        if center_track is not None and lane.id == center_track.id:
            anchor_index = next(
                (i for i, clip in enumerate(clips) if clip.id == center_clip.id), None
            )
        elif center_frame is not None:
            anchor_index = next(
                (
                    i
                    for i, clip in enumerate(clips)
                    if clip.span.start <= center_frame < clip.span.end
                ),
                None,
            )
        if anchor_index is not None:
            low = max(0, anchor_index - before)
            high = min(len(clips), anchor_index + after + 1)
            selected = list(range(low, high))
        else:
            selected = [
                i
                for i, clip in enumerate(clips)
                if clip.span.start <= center_frame < clip.span.end
                or abs(clip.span.start - center_frame) <= after + 1
            ]
        rows = []
        for i in selected:
            clip = clips[i]
            source_start = clip.map_time(clip.span.start, seq.fps)
            source_end = clip.map_time(clip.span.end, seq.fps)
            try:
                handles = handle_availability(project, seq, clip)
            except ValueError:
                handles = {"before": 0, "after": 0, "unbounded": False}
            rows.append(
                {
                    "id": f"clip:{seq.id}:{lane.id}:{clip.id}",
                    "label": f"{clip.id} ({lane.id})",
                    "kind": "clip",
                    "offset": i - (anchor_index if anchor_index is not None else selected[0])
                    if selected
                    else 0,
                    "order": i,
                    "clip": clip.id,
                    "asset": clip.asset,
                    "asset_kind": _asset_kind(project, clip),
                    "enabled": clip.enabled,
                    "span": clip.span.model_dump(),
                    "source": {
                        "start": str(min(source_start, source_end)),
                        "end": str(max(source_start, source_end)),
                        "reversed": source_end < source_start,
                        "hold": source_start == source_end,
                    },
                    "handles": handles,
                    "transition": None
                    if clip.transition is None
                    else clip.transition.model_dump(mode="json"),
                    "affected": [clip.span.model_dump()],
                }
            )
        # Consecutive pairs among the gathered rows describe local boundaries.
        for left_index, right_index in zip(selected, selected[1:], strict=False):
            left, right = clips[left_index], clips[right_index]
            if right_index != left_index + 1:
                continue
            at = right.span.start
            position = {clip_index: pos for pos, clip_index in enumerate(selected)}
            outgoing_handles = rows[position[left_index]]["handles"]
            incoming_handles = rows[position[right_index]]["handles"]
            boundary = {
                "id": f"cut:{seq.id}:{lane.id}:{at}",
                "label": f"{left.id} -> {right.id} @ {at}",
                "kind": "cut",
                "track": lane.id,
                "at": at,
                "timecode": seq.timecode(at) if at >= 0 else None,
                "outgoing": {
                    "clip": left.id,
                    "label": left.id,
                    "span": left.span.model_dump(),
                    "source_out": str(left.map_time(left.span.end, seq.fps)),
                    "handle_after": outgoing_handles.get("after", 0),
                },
                "incoming": {
                    "clip": right.id,
                    "label": right.id,
                    "span": right.span.model_dump(),
                    "source_in": str(right.map_time(right.span.start, seq.fps)),
                    "handle_before": incoming_handles.get("before", 0),
                },
                "transition": None
                if right.transition is None
                else right.transition.model_dump(mode="json"),
                "gap": left.span.end != right.span.start,
                "affected": [
                    {
                        "start": min(left.span.end, right.span.start),
                        "end": max(left.span.end, right.span.start),
                    }
                ]
                if left.span.end != right.span.start
                else [{"start": at, "end": at + 1}]
                if at < seq.duration_frames
                else [],
            }
            if left.span.end == right.span.start:
                boundaries.append(boundary)
            else:
                gap_row = dict(boundary)
                gap_row["kind"] = "gap"
                gap_row["gap_frames"] = right.span.start - left.span.end
                gaps.append(gap_row)
        tracks_report.append(
            {
                "track": lane.id,
                "kind": lane.kind,
                "locked": lane.locked,
                "muted": lane.muted,
                "center_clip": center_clip.id
                if center_clip is not None
                and lane.id == center_track.id
                and anchor_index is not None
                else None,
                "clips": rows,
            }
        )

    window_start = min(
        [row["span"]["start"] for lane in tracks_report for row in lane["clips"]]
        or [center_frame]
    )
    window_end = max(
        [row["span"]["end"] for lane in tracks_report for row in lane["clips"]]
        or [center_frame + 1]
    )
    markers = [
        marker.model_dump(mode="json")
        for marker in seq.markers
        if window_start <= marker.at <= window_end
    ]
    protected = [
        item.model_dump(mode="json")
        for item in seq.protected
        if item.span.intersect(FrameRange(start=window_start, end=window_end + 1))
    ]
    return {
        "kind": "cut_neighborhood",
        "revision": project.revision,
        "sequence": seq.id,
        "frame": center_frame,
        "timecode": seq.timecode(center_frame) if center_frame < seq.duration_frames else None,
        "center_clip": center_clip.id if center_clip is not None else None,
        "tracks": tracks_report,
        "boundaries": boundaries,
        "cuts": boundaries,
        "gaps": gaps,
        "markers": markers,
        "protected": protected,
        "window": {"start": window_start, "end": window_end},
        "count": len(boundaries),
        "hints": [
            {"action": "inspect", "kind": "sheet", "window": {"start": window_start, "end": window_end}, "optional": True}
        ],
        "provenance": {"method": "timeline-neighborhood"},
    }


# ---------------------------------------------------------------------------
# Layer classification and selection


def _cue_object(seq: Sequence, cue: Any, index: int, frame: int) -> dict[str, Any]:
    style = next((s for s in seq.styles if s.name == cue.style), None)
    position = cue.position
    # ASS numpad alignment: 1-3 bottom, 4-6 middle, 7-9 top; columns left/center/right.
    alignment = style.alignment if style is not None else 2
    column = (alignment - 1) % 3
    row = (alignment - 1) // 3
    anchor = "left" if column == 0 else ("center" if column == 1 else "right")
    vertical = "bottom" if row == 0 else ("middle" if row == 1 else "top")
    margin = (style.margin if style is not None else 28) / max(1, min(seq.width, seq.height))
    if position is None:
        x = margin if column == 0 else (0.5 if column == 1 else 1 - margin)
        y = 1 - margin if vertical == "bottom" else (0.5 if vertical == "middle" else margin)
    else:
        x = position[0] / seq.width
        y = position[1] / seq.height
    font_px = style.size if style is not None else 48
    width = min(0.94, max(0.08, len(cue.text) * font_px * 0.55 / seq.width))
    height = min(0.5, max(0.06, font_px * 1.6 / seq.height))
    left = x if anchor == "left" else (x - width / 2 if anchor == "center" else x - width)
    left = min(max(left, 0.0), 1 - width)
    if vertical == "top":
        top = y
    elif vertical == "middle":
        top = y - height / 2
    else:
        top = y - height
    top = min(max(top, 0.0), 1 - height)
    return {
        "id": f"caption:{seq.id}:{cue.id or index}",
        "label": cue.text,
        "kind": "caption",
        "classification": "editable_caption",
        "editable": True,
        "baked": False,
        "clip": None,
        "track": "captions",
        "asset": None,
        "asset_kind": "caption",
        "text": cue.text,
        "style": cue.style,
        "speaker": cue.speaker,
        "region": {"x": left, "y": top, "width": width, "height": height},
        "bbox": [left, top, left + width, top + height],
        "timeline": {"span": cue.span.model_dump(), "frame": frame},
        "source": None,
        "affected": [cue.span.model_dump()],
        "confidence": 0.95,
        "provenance": {"method": "timeline-caption"},
    }


def classify_region(
    project: Project,
    root: Path | str,
    frame: int,
    region: Any,
    *,
    sequence: str = "main",
) -> dict[str, Any]:
    """Classify what a canvas region shows: editable text, art or baked picture."""
    seq = project.sequence(sequence)
    duration = seq.duration_frames
    if isinstance(frame, bool) or not isinstance(frame, int):
        raise ValueError("frame must be an integer")
    if duration and not 0 <= frame < duration:
        raise ValueError(f"Frame {frame} outside sequence duration [0, {duration})")
    box = normalize_region(region)
    objects: list[dict[str, Any]] = []

    # Captions are burned above picture and are always editable in the project.
    for index, cue in enumerate(seq.cues):
        if cue.span.start <= frame < cue.span.end:
            obj = _cue_object(seq, cue, index, frame)
            fraction = region_overlap(box, obj["bbox"])
            if fraction > 0.01:
                obj["overlap"] = round(fraction, 4)
                objects.append(obj)

    masters = _typography_masters(root)
    for _, track, clip in reversed(_active_clips(seq, frame, kinds=("video",))):
        kind = _asset_kind(project, clip)
        asset = None if clip.nested else project.asset(clip.asset)
        try:
            geometry = map_layer_box(project, seq, clip, frame, root=root)
        except Exception:  # noqa: BLE001 - missing asset cannot contribute geometry
            geometry = {"bbox": [0.0, 0.0, 1.0, 1.0]}
        fraction = region_overlap(box, geometry["bbox"])
        if fraction <= 0.01:
            continue
        text = ""
        editable = False
        baked = False
        classification = "graphic_layer"
        replaceable = False
        confidence = 0.8
        if kind == "card" and asset is not None:
            text = "\n".join(line.text for line in asset.card.lines)
            editable = True
            classification = "editable_title"
            confidence = 0.95
        elif kind == "image" and asset is not None:
            classification = "vector_typography" if asset.id in masters else "graphic_overlay"
            replaceable = True
            confidence = 0.85 if asset.id in masters else 0.8
        elif kind == "media":
            baked = True
            classification = "baked_picture"
            confidence = 0.9
        objects.append(
            {
                "id": f"layer:{seq.id}:{track.id}:{clip.id}",
                "label": f"{clip.id} ({asset.id if asset else clip.asset})",
                "kind": kind,
                "classification": classification,
                "editable": editable,
                "baked": baked,
                "replaceable": replaceable,
                "clip": clip.id,
                "track": track.id,
                "asset": clip.asset,
                "asset_kind": kind,
                "text": text,
                "bbox": [round(v, 6) for v in geometry["bbox"]],
                "corners": geometry.get("corners"),
                "overlap": round(fraction, 4),
                "timeline": {"span": clip.span.model_dump(), "frame": frame},
                "source": _clip_source_at(clip, frame, seq.fps),
                "affected": [clip.span.model_dump()],
                "confidence": confidence,
                "provenance": {"method": "layer-geometry-classification"},
            }
        )
    if not objects:
        verdict = "empty"
        confidence = 0.0
    else:
        top = objects[0]
        verdict = top["classification"]
        confidence = top["confidence"]
    editable_text = any(obj["editable"] for obj in objects)
    baked_text = any(obj["baked"] for obj in objects)
    return {
        "kind": "region_classification",
        "revision": project.revision,
        "sequence": seq.id,
        "frame": frame,
        "timecode": seq.timecode(frame) if seq.duration_frames else None,
        "region": region_dict(box),
        "objects": objects,
        "topmost": objects[0] if objects else None,
        "verdict": verdict,
        "editable_text": editable_text,
        "baked_text": baked_text,
        "confidence": round(confidence, 3),
        "hints": [
            {
                "action": "restyle_typography" if editable_text else "repair_region",
                "target": objects[0]["id"] if objects else None,
                "optional": True,
            }
        ]
        if objects
        else [],
        "provenance": {"method": "layer-geometry-classification"},
    }


def _clip_object(
    project: Project,
    seq: Sequence,
    track: Any,
    clip: Clip,
    frame: int | None,
    region: tuple[float, float, float, float] | None,
    root: Path | str,
) -> dict[str, Any]:
    kind = _asset_kind(project, clip)
    asset = None if clip.nested else project.asset(clip.asset)
    masters = _typography_masters(root)
    classification = "baked_picture" if kind == "media" else "graphic_layer"
    editable = False
    baked = kind == "media"
    text = ""
    replaceable = False
    if kind == "card" and asset is not None:
        classification = "editable_title"
        editable = True
        text = "\n".join(line.text for line in asset.card.lines)
    elif kind == "image" and asset is not None:
        classification = "vector_typography" if asset.id in masters else "graphic_overlay"
        replaceable = True
    row: dict[str, Any] = {
        "id": f"clip:{seq.id}:{track.id}:{clip.id}",
        "label": f"{clip.id} ({clip.asset})",
        "kind": classification,
        "classification": classification,
        "editable": editable,
        "baked": baked,
        "replaceable": replaceable,
        "clip": clip.id,
        "track": track.id,
        "asset": clip.asset,
        "asset_kind": kind,
        "text": text,
        "timeline": {
            "span": clip.span.model_dump(),
            **({"frame": frame} if frame is not None else {}),
        },
        "source": _clip_source_at(clip, frame, seq.fps) if frame is not None else None,
        "affected": [clip.span.model_dump()],
        "confidence": 0.95 if editable else (0.9 if baked else 0.85),
        "provenance": {"method": "timeline-clip"},
    }
    if region is not None and not clip.nested:
        try:
            geometry = map_layer_box(project, seq, clip, frame, root=root)
            row["bbox"] = [round(v, 6) for v in geometry["bbox"]]
            row["overlap"] = round(region_overlap(region, geometry["bbox"]), 4)
        except Exception:  # noqa: BLE001
            row["overlap"] = 0.0
    return row


def select(
    project: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    frame: int | None = None,
    region: Any = None,
    source: Any = None,
    transcript: str | None = None,
    asset: str | None = None,
    clip_id: str | None = None,
    kind: str | None = None,
    require_unique: bool = False,
) -> dict[str, Any]:
    """Select timeline objects by frame, region, source range or transcript."""
    seq = project.sequence(sequence)
    root = Path(root)
    duration = seq.duration_frames
    if frame is None and region is None and source is None and transcript is None:
        raise ValueError("Provide frame, region, source or transcript to select objects")
    if region is not None and frame is None:
        raise ValueError("Region selection requires a frame")
    if frame is not None:
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise ValueError("frame must be an integer")
        if duration and not 0 <= frame < duration:
            raise ValueError(f"Frame {frame} outside sequence duration [0, {duration})")
    matches: list[dict[str, Any]] = []
    warnings: list[str] = []
    selected_region = normalize_region(region) if region is not None else None

    if frame is not None:
        for lane in seq.tracks:
            for clip in lane.clips:
                if not clip.enabled or not clip.span.start <= frame < clip.span.end:
                    continue
                if clip_id is not None and clip.id != clip_id:
                    continue
                if asset is not None and clip.asset != asset:
                    continue
                obj = _clip_object(project, seq, lane, clip, frame, selected_region, root)
                if selected_region is not None and obj.get("overlap", 0.0) <= 0.01:
                    continue
                matches.append(obj)
        for cue_index, cue in enumerate(seq.cues):
            if cue.span.start <= frame < cue.span.end:
                if clip_id is not None or asset is not None:
                    continue
                obj = _cue_object(seq, cue, cue_index, frame)
                if selected_region is not None:
                    fraction = region_overlap(selected_region, obj["bbox"])
                    if fraction <= 0.01:
                        continue
                    obj["overlap"] = round(fraction, 4)
                matches.append(obj)
        for marker in seq.markers:
            if marker.at == frame and clip_id is None and asset is None:
                matches.append(
                    {
                        "id": f"marker:{seq.id}:{marker.id}",
                        "label": marker.text or marker.id,
                        "kind": "marker",
                        "classification": "marker",
                        "marker_kind": marker.kind,
                        "timeline": {"frame": marker.at, "timecode": seq.timecode(marker.at)},
                        "source": None,
                        "affected": [{"start": marker.at, "end": marker.at + 1}],
                        "editable": False,
                        "baked": False,
                        "confidence": 0.99,
                        "provenance": {"method": "timeline-marker"},
                    }
                )
    if source is not None:
        if isinstance(source, dict):
            start_value = source.get("start")
            end_value = source.get("end")
            source_asset = source.get("asset", asset)
            if start_value is None or end_value is None:
                raise ValueError("source selection requires start and end")
        elif isinstance(source, (list, tuple)) and len(source) == 2:
            start_value, end_value = source
            source_asset = asset
        else:
            raise ValueError("source must be {'start','end'[, 'asset']} or [start, end]")
        mapped = map_source_range(
            project,
            sequence=seq.id,
            start=start_value,
            end=end_value,
            asset=source_asset,
            clip_id=clip_id,
        )
        for row in mapped["occurrences"]:
            matches.append(
                {
                    "id": row["id"],
                    "label": row["label"],
                    "kind": "occurrence",
                    "classification": "occurrence",
                    "editable": False,
                    "baked": row["asset_kind"] == "media",
                    "clip": row["clip"],
                    "track": row["track"],
                    "asset": row["asset"],
                    "asset_kind": row["asset_kind"],
                    "occurrence": row["occurrence"],
                    "source": {
                        "start": row["source"]["start"],
                        "end": row["source"]["end"],
                        "reversed": row["reversed"],
                        "hold": row["hold"],
                    },
                    "timeline": row["timeline"],
                    "affected": row["affected"],
                    "confidence": 1.0,
                    "provenance": row["provenance"],
                }
            )
    if transcript is not None:
        if not isinstance(transcript, str) or not transcript.strip():
            raise ValueError("transcript must be a non-empty string")
        needle = transcript.casefold()
        if clip_id is None and asset is None:
            for index, cue in enumerate(seq.cues):
                if needle in cue.text.casefold():
                    obj = _cue_object(seq, cue, index, cue.span.start)
                    obj["matched_text"] = cue.text
                    obj["kind"] = "caption"
                    matches.append(obj)
        for obs in project.observations:
            if asset is not None and obs.asset != asset:
                continue
            if needle not in (obs.text or "").casefold():
                continue
            stale = is_stale(project, obs)
            if stale:
                warnings.append(f"Observation {obs.id} is stale; its source fingerprint changed")
            if obs.end is None:
                ranges = [(obs.start, obs.start + Fraction(1, 1000))]
            else:
                ranges = [(obs.start, obs.end)]
            for start_value, end_value in ranges:
                mapped = map_source_range(
                    project,
                    sequence=seq.id,
                    start=start_value,
                    end=end_value,
                    asset=obs.asset,
                    clip_id=clip_id,
                )
                if not mapped["occurrences"]:
                    matches.append(
                        {
                            "id": f"observation:{seq.id}:{obs.id}",
                            "label": obs.text or obs.id,
                            "kind": "transcript",
                            "classification": "source_only",
                            "text": obs.text,
                            "matched_text": obs.text,
                            "observation": obs.id,
                            "asset": obs.asset,
                            "editable": False,
                            "baked": False,
                            "source": {
                                "start": str(obs.start),
                                "end": None if obs.end is None else str(obs.end),
                                "valid": not stale,
                            },
                            "timeline": None,
                            "affected": [],
                            "confidence": obs.confidence if obs.confidence is not None else 0.8,
                            "provenance": {"method": "observation-search"},
                        }
                    )
                    continue
                for occurrence_index, row in enumerate(mapped["occurrences"]):
                    matches.append(
                        {
                            "id": f"observation:{seq.id}:{obs.id}:{occurrence_index}",
                            "label": obs.text or obs.id,
                            "kind": "transcript",
                            "classification": "observation_occurrence",
                            "text": obs.text,
                            "matched_text": obs.text,
                            "observation": obs.id,
                            "asset": obs.asset,
                            "occurrence": row["occurrence"],
                            "clip": row["clip"],
                            "track": row["track"],
                            "editable": False,
                            "baked": False,
                            "source": {
                                "start": row["source"]["start"],
                                "end": row["source"]["end"],
                                "valid": not stale,
                            },
                            "timeline": row["timeline"],
                            "affected": row["affected"],
                            "confidence": obs.confidence if obs.confidence is not None else 0.8,
                            "provenance": {
                                "method": "observation-search",
                                "clip_time_map": True,
                            },
                        }
                    )
        for lane in seq.tracks:
            for clip in lane.clips:
                if asset is not None and clip.asset != asset:
                    continue
                if clip_id is not None and clip.id != clip_id:
                    continue
                if clip.nested:
                    continue
                item = project.asset(clip.asset)
                if item.kind != "card":
                    continue
                matching = [
                    (line_index, line)
                    for line_index, line in enumerate(item.card.lines)
                    if needle in line.text.casefold()
                ]
                if not matching:
                    continue
                obj = _clip_object(
                    project, seq, lane, clip, clip.span.start, None, root
                )
                obj["kind"] = "title"
                obj["classification"] = "editable_title"
                obj["line_indexes"] = [i for i, _ in matching]
                obj["matched_text"] = "\n".join(line.text for _, line in matching)
                matches.append(obj)

    if kind is not None:
        matches = [
            item
            for item in matches
            if item.get("kind") == kind or item.get("classification") == kind
        ]
    for index, item in enumerate(matches):
        item["selected_index"] = index
    result = {
        "kind": "selection",
        "revision": project.revision,
        "sequence": seq.id,
        "selector": {
            "sequence": seq.id,
            "frame": frame,
            "region": region_dict(selected_region) if selected_region else None,
            "source": source,
            "transcript": transcript,
            "asset": asset,
            "clip_id": clip_id,
            "kind": kind,
        },
        "matches": matches,
        "count": len(matches),
        "ambiguous": len(matches) > 1,
        "warnings": warnings,
        "confidence": round(min((m.get("confidence", 0.0) for m in matches), default=0.0), 3),
        "provenance": {"method": "project-selection"},
    }
    if require_unique and len(matches) != 1:
        options = ", ".join(item["id"] for item in matches) or "none"
        raise ValueError(
            f"Selection expected exactly one object, found {len(matches)} ({options})"
        )
    return result
