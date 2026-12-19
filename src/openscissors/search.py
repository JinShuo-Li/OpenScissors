"""Local visual and transcript search with content-addressed frame indexes."""

import hashlib
import json
import math
import os
import tempfile
from contextlib import nullcontext
from fractions import Fraction
from pathlib import Path

import av
import cv2
import numpy as np

from .cache import active_job
from .observations import is_stale

INDEX_VERSION = "1"


def _fraction(value, name: str, *, low: Fraction | None = None) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Fraction)):
        raise ValueError(f"{name} must be seconds as a number or rational string")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        result = Fraction(str(value))
    elif isinstance(value, Fraction):
        result = value
    else:
        result = Fraction(value)
    if low is not None and result < low:
        raise ValueError(f"{name} must be at least {low}")
    return result


def _number(value, name: str, *, low=None, high=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    result = float(value)
    if low is not None and result < low:
        raise ValueError(f"{name} must be at least {low}")
    if high is not None and result > high:
        raise ValueError(f"{name} must be at most {high}")
    return result


def _descriptor(rgb: np.ndarray) -> dict:
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        raise ValueError("Expected an RGB image")
    bgr = cv2.cvtColor(rgb[:, :, :3], cv2.COLOR_RGB2BGR)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1, 2], None, [8, 4, 4], [0, 180, 0, 256, 0, 256])
    hist = hist.astype(np.float64).ravel()
    total = float(hist.sum())
    hist = hist / total if total > 0 else hist
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    dct = cv2.dct(small)[:8, :8].ravel()
    coefficients = dct[1:]
    median = float(np.median(coefficients))
    bits = 0
    for value in coefficients:
        bits = (bits << 1) | (1 if value > median else 0)
    return {
        "hist": [round(float(value), 5) for value in hist],
        "hash": f"{bits:016x}",
    }


def _descriptor_similarity(left: dict, right: dict) -> float:
    a = np.asarray(left["hist"], dtype=np.float64)
    b = np.asarray(right["hist"], dtype=np.float64)
    color = float(np.minimum(a, b).sum())
    hamming = (int(left["hash"], 16) ^ int(right["hash"], 16)).bit_count()
    structure = 1.0 - hamming / 64.0
    return max(0.0, min(1.0, 0.75 * color + 0.25 * structure))


def _file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _resolve_asset_path(project, root: Path, asset_id: str) -> tuple[object, Path, str]:
    asset = project.asset(asset_id)
    if asset.kind != "media" or not asset.path:
        raise ValueError("Visual search requires a recorded media asset with a video stream")
    if "video" not in asset.streams:
        raise ValueError(f"Asset {asset_id} has no video stream")
    path = Path(asset.path)
    if not path.is_absolute():
        path = root / path
    resolved = path.resolve(strict=True)
    fingerprint = asset.info.fingerprint
    if not fingerprint:
        fingerprint = _file_digest(resolved)
    return asset, resolved, fingerprint


def _index_cache_path(root: Path, fingerprint: str, interval: Fraction, start: Fraction, end: Fraction | None) -> Path:
    key = hashlib.sha256(
        json.dumps(
            {
                "version": INDEX_VERSION,
                "fingerprint": fingerprint,
                "interval": str(interval),
                "start": str(start),
                "end": None if end is None else str(end),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return root / ".osc" / "search" / f"{key}.json"


def _decode_descriptors(path: Path, interval: Fraction, start: Fraction, end: Fraction | None):
    target_step = float(interval)
    frames = []
    seen_buckets = set()
    reformatter = av.video.reformatter.VideoReformatter()
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        time_base = stream.time_base
        origin = stream.start_time or 0
        for index, frame in enumerate(container.decode(stream)):
            if frame.pts is not None:
                stamp = Fraction(
                    int(frame.pts - origin) * int(time_base.numerator),
                    int(time_base.denominator),
                )
            else:
                rate = stream.average_rate or stream.base_rate or Fraction(25)
                stamp = Fraction(index) / rate
            if stamp < start:
                continue
            if end is not None and stamp >= end:
                break
            offset = float(stamp - start)
            bucket = int(math.floor(offset / target_step + 1e-9))
            if bucket in seen_buckets:
                continue
            seen_buckets.add(bucket)
            rgb = reformatter.reformat(frame, format="rgb24").to_ndarray()
            descriptor = _descriptor(rgb)
            frames.append(
                {
                    "at": str(stamp),
                    "hist": descriptor["hist"],
                    "hash": descriptor["hash"],
                    "width": int(rgb.shape[1]),
                    "height": int(rgb.shape[0]),
                }
            )
    if not frames:
        raise ValueError("No video frames were decoded in the requested index range")
    return frames


def build_index(
    project,
    root: Path | str,
    asset_id: str,
    *,
    interval=Fraction(1, 2),
    start=Fraction(0),
    end=None,
    cache: bool = True,
    refresh: bool = False,
) -> dict:
    """Build or reuse a local frame descriptor index for one media asset."""
    root = Path(root).resolve()
    asset, path, fingerprint = _resolve_asset_path(project, root, asset_id)
    step = _fraction(interval, "interval", low=Fraction(1, 1000))
    if step > 60:
        raise ValueError("interval must not exceed 60 seconds")
    start_value = _fraction(start, "start", low=Fraction(0))
    end_value = None if end is None else _fraction(end, "end", low=Fraction(0))
    duration = asset.duration if asset.duration is not None else None
    if end_value is not None:
        if end_value <= start_value:
            raise ValueError("end must be after start")
        if duration is not None and end_value > duration:
            raise ValueError("end exceeds asset duration")
    elif duration is not None:
        end_value = duration
    if end_value is not None and start_value >= end_value:
        raise ValueError("start must lie before the asset duration")
    cache_path = _index_cache_path(root, fingerprint, step, start_value, end_value)
    payload = None
    cached = False
    context = active_job(root, "search") if cache else nullcontext()
    with context:
        if cache and not refresh and cache_path.is_file():
            try:
                stored = json.loads(cache_path.read_text(encoding="utf8"))
                if (
                    stored.get("version") == INDEX_VERSION
                    and stored.get("fingerprint") == fingerprint
                    and stored.get("interval") == str(step)
                    and stored.get("start") == str(start_value)
                    and stored.get("end") == (None if end_value is None else str(end_value))
                    and stored.get("asset") == asset_id
                ):
                    payload = stored
                    cached = True
            except (OSError, ValueError, TypeError, KeyError):
                payload = None
        if payload is None:
            frames = _decode_descriptors(path, step, start_value, end_value)
            payload = {
                "version": INDEX_VERSION,
                "asset": asset_id,
                "fingerprint": fingerprint,
                "interval": str(step),
                "start": str(start_value),
                "end": None if end_value is None else str(end_value),
                "frames": frames,
            }
            if cache:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=cache_path.parent, delete=False, suffix=".json"
                ) as temp:
                    temp.write(json.dumps(payload, sort_keys=True).encode())
                    temp.flush()
                    os.fsync(temp.fileno())
                    temp_path = temp.name
                try:
                    os.replace(temp_path, cache_path)
                finally:
                    Path(temp_path).unlink(missing_ok=True)
    return {
        "asset": asset_id,
        "fingerprint": fingerprint,
        "interval": str(step),
        "start": str(start_value),
        "end": None if end_value is None else str(end_value),
        "frames": len(payload["frames"]),
        "cached": cached,
    }


def _load_index(project, root: Path, asset_id: str, *, interval, cache: bool):
    report = build_index(
        project, root, asset_id, interval=interval, cache=cache
    )
    cache_path = _index_cache_path(
        root,
        report["fingerprint"],
        Fraction(report["interval"]),
        Fraction(report["start"]),
        None if report["end"] is None else Fraction(report["end"]),
    )
    payload = json.loads(cache_path.read_text(encoding="utf8"))
    return report, payload


def _read_image_descriptor(path: Path) -> dict:
    if not path.is_file():
        raise ValueError(f"Query image does not exist: {path}")
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as image:
            rgb = np.asarray(
                ImageOps.exif_transpose(image).convert("RGB"), dtype=np.uint8
            )
    except OSError as exc:
        raise ValueError(f"Query image could not be decoded: {path}") from exc
    if rgb.ndim != 3 or rgb.shape[0] < 2 or rgb.shape[1] < 2:
        raise ValueError("Query image is too small for visual search")
    return _descriptor(rgb)


def _clip_span_for(clip, a: Fraction, b: Fraction, fps: Fraction) -> tuple[int, int]:
    frames = sorted((clip.timeline_frame(a, fps), clip.timeline_frame(b, fps)))
    start_frame = max(clip.span.start, min(clip.span.end, frames[0]))
    end_frame = max(clip.span.start, min(clip.span.end, frames[1]))
    if end_frame <= start_frame:
        end_frame = min(clip.span.end, start_frame + 1)
    return start_frame, end_frame


def _source_to_timeline(
    project,
    root: Path,
    sequence: str,
    asset_id: str,
    source_start: Fraction,
    source_end: Fraction,
    context: Fraction,
) -> list[dict]:
    seq = project.sequence(sequence)
    fps = seq.fps
    asset = project.asset(asset_id)
    duration = asset.duration
    low = Fraction(0)
    context_start = max(low, source_start - context)
    context_end = (
        min(duration, source_end + context)
        if duration is not None
        else source_end + context
    )
    rows = []
    for track in seq.tracks:
        if track.kind != "video":
            continue
        for clip in track.clips:
            if not clip.enabled or clip.asset != asset_id:
                continue
            first_source = clip.map_time(clip.span.start, fps)
            last_source = clip.map_time(clip.span.end, fps)
            clip_low, clip_high = sorted((first_source, last_source))
            if clip_low >= clip_high:
                continue
            overlap_start = max(source_start, clip_low)
            overlap_end = min(source_end, clip_high)
            if overlap_start >= overlap_end:
                continue
            start_frame, end_frame = _clip_span_for(clip, overlap_start, overlap_end, fps)
            ctx_source_a = max(context_start, clip_low)
            ctx_source_b = min(context_end, clip_high)
            if ctx_source_a < ctx_source_b:
                ctx_start, ctx_end = _clip_span_for(clip, ctx_source_a, ctx_source_b, fps)
            else:
                ctx_start, ctx_end = start_frame, end_frame
            rows.append(
                {
                    "sequence": seq.id,
                    "track": track.id,
                    "clip": clip.id,
                    "source_start": str(overlap_start),
                    "source_end": str(overlap_end),
                    "timeline": {"start": start_frame, "end": end_frame},
                    "context": {"start": ctx_start, "end": ctx_end},
                    "handles": {
                        "before": start_frame - clip.span.start,
                        "after": clip.span.end - end_frame,
                    },
                }
            )
    return rows


def _normalize_query(text: str) -> list[str]:
    return [token for token in text.lower().split() if token]


def _text_matches(
    project,
    root: Path,
    sequence: str,
    text: str,
    *,
    asset_id: str | None,
    context: Fraction,
    threshold: float,
    limit: int,
) -> list[dict]:
    tokens = _normalize_query(text)
    if not tokens:
        raise ValueError("Text search requires at least one non-whitespace token")
    phrase = " ".join(tokens)
    rows = []
    for observation in project.observations:
        if observation.kind not in ("word", "speech") or not observation.text.strip():
            continue
        if asset_id is not None and observation.asset != asset_id:
            continue
        if is_stale(project, observation):
            continue
        haystack = " ".join(observation.text.lower().split())
        if phrase in haystack:
            score = 1.0
        else:
            hits = sum(1 for token in tokens if token in haystack)
            score = hits / len(tokens)
        if score < threshold or score <= 0:
            continue
        end = observation.end if observation.end is not None else observation.start
        if end <= observation.start:
            end = observation.start + Fraction(1, 100)
        asset = project.asset(observation.asset)
        duration = asset.duration
        context_start = max(Fraction(0), observation.start - context)
        context_end = (
            min(duration, end + context) if duration is not None else end + context
        )
        rows.append(
            {
                "asset": observation.asset,
                "observation": observation.id,
                "text": observation.text,
                "speaker": observation.speaker,
                "source": observation.reference(),
                "source_start": str(observation.start),
                "source_end": str(end),
                "context": {"start": str(context_start), "end": str(context_end)},
                "confidence": round(score, 4),
                "handles": {
                    "source_before": str(observation.start - context_start),
                    "source_after": str(context_end - end),
                },
                "occurrences": _source_to_timeline(
                    project,
                    root,
                    sequence,
                    observation.asset,
                    observation.start,
                    end,
                    context,
                ),
            }
        )
    rows.sort(key=lambda row: (-row["confidence"], -len(row["text"]), row["asset"], row["observation"]))
    return rows[:limit]


def _visual_matches(
    project,
    root: Path,
    sequence: str,
    descriptor: dict,
    *,
    asset_id: str | None,
    interval: Fraction,
    threshold: float,
    context: Fraction,
    limit: int,
    cache: bool,
) -> tuple[list[dict], list[dict]]:
    assets = [
        asset
        for asset in project.assets
        if asset.kind == "media" and "video" in asset.streams and asset.path
    ]
    if asset_id is not None:
        assets = [asset for asset in assets if asset.id == asset_id]
        if not assets:
            raise ValueError(f"No media video asset found: {asset_id}")
    if not assets:
        raise ValueError("No media video assets are available to index")
    matches = []
    indexed = []
    for asset in assets:
        report, payload = _load_index(project, root, asset.id, interval=interval, cache=cache)
        indexed.append(report)
        step = Fraction(payload["interval"])
        current = None
        for frame in payload["frames"]:
            stamp = Fraction(frame["at"])
            score = _descriptor_similarity(descriptor, frame)
            if score >= threshold:
                if (
                    current is not None
                    and stamp - current["end"] <= step * Fraction(3, 2)
                ):
                    current["end"] = stamp + step
                    current["scores"].append(score)
                    current["frames"] += 1
                else:
                    if current is not None:
                        matches.append(current)
                    current = {
                        "asset": asset.id,
                        "start": stamp,
                        "end": stamp + step,
                        "scores": [score],
                        "frames": 1,
                    }
            elif current is not None:
                matches.append(current)
                current = None
        if current is not None:
            matches.append(current)
    results = []
    for item in matches:
        asset = project.asset(item["asset"])
        duration = asset.duration
        start = max(Fraction(0), item["start"])
        end = item["end"]
        if duration is not None:
            end = min(duration, end)
        if end <= start:
            end = start + Fraction(1, 100)
        context_start = max(Fraction(0), start - context)
        context_end = (
            min(duration, end + context) if duration is not None else end + context
        )
        confidence = sum(item["scores"]) / len(item["scores"])
        results.append(
            {
                "asset": item["asset"],
                "source_start": str(start),
                "source_end": str(end),
                "context": {"start": str(context_start), "end": str(context_end)},
                "confidence": round(float(confidence), 4),
                "frames": item["frames"],
                "handles": {
                    "source_before": str(start - context_start),
                    "source_after": str(context_end - end),
                },
                "occurrences": _source_to_timeline(
                    project,
                    root,
                    sequence,
                    item["asset"],
                    start,
                    end,
                    context,
                ),
            }
        )
    results.sort(
        key=lambda row: (
            -row["confidence"],
            row["asset"],
            Fraction(row["source_start"]),
        )
    )
    return results[:limit], indexed


def query_search(
    project,
    root: Path | str,
    sequence: str = "main",
    *,
    image: str | None = None,
    text: str | None = None,
    asset_id: str | None = None,
    interval=Fraction(1, 2),
    threshold: float = 0.6,
    limit: int = 10,
    context=Fraction(1),
    cache: bool = True,
) -> dict:
    """Find matching source spans by local image similarity or transcript text."""
    root = Path(root).resolve()
    if (image is None) == (text is None):
        raise ValueError("Provide exactly one of image or text for search")
    step = _fraction(interval, "interval", low=Fraction(1, 1000))
    if step > 60:
        raise ValueError("interval must not exceed 60 seconds")
    threshold_value = _number(threshold, "threshold", low=0.0, high=1.0)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError("limit must be an integer between 1 and 500")
    context_value = _fraction(context, "context", low=Fraction(0))
    if context_value > 600:
        raise ValueError("context must not exceed 600 seconds")
    project.sequence(sequence)
    if text is not None:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text search requires a non-empty string")
        matches = _text_matches(
            project,
            root,
            sequence,
            text,
            asset_id=asset_id,
            context=context_value,
            threshold=threshold_value,
            limit=limit,
        )
        return {
            "revision": project.revision,
            "mode": "text",
            "query": text,
            "threshold": threshold_value,
            "limit": limit,
            "matches": matches,
        }
    if not isinstance(image, str) or not image.strip():
        raise ValueError("image must be a path inside the project directory")
    image_path = Path(image)
    if not image_path.is_absolute():
        image_path = root / image_path
    resolved = image_path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("Search query images must live inside the project directory")
    descriptor = _read_image_descriptor(resolved)
    matches, indexed = _visual_matches(
        project,
        root,
        sequence,
        descriptor,
        asset_id=asset_id,
        interval=step,
        threshold=threshold_value,
        context=context_value,
        limit=limit,
        cache=cache,
    )
    return {
        "revision": project.revision,
        "mode": "image",
        "query": str(resolved.relative_to(root)),
        "threshold": threshold_value,
        "limit": limit,
        "indexed": indexed,
        "matches": matches,
    }
