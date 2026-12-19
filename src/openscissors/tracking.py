"""Track a source region using sparse optical flow and forward/backward rejection."""

from contextlib import ExitStack
from pathlib import Path

import cv2
import numpy as np

from .edit import Visual, _change
from .effects import Key, Mask
from .model import Project
from .video import Reader, source_frame


def _normalize_box(box, label="box") -> tuple[float, float, float, float]:
    if isinstance(box, dict):
        box = (
            box.get("x"),
            box.get("y"),
            box.get("width", box.get("w")),
            box.get("height", box.get("h")),
        )
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError(f"Invalid {label}: expected normalized x,y,width,height")
    try:
        x, y, w, h = (float(value) for value in box)
    except (TypeError, ValueError):
        raise ValueError(
            f"Invalid {label}: expected normalized x,y,width,height"
        ) from None
    if not all(np.isfinite(value) for value in (x, y, w, h)):
        raise ValueError(f"Invalid {label}: values must be finite")
    if not (0 <= x < x + w <= 1 and 0 <= y < y + h <= 1):
        raise ValueError(f"Invalid {label}: expected normalized x,y,width,height")
    return x, y, w, h


def _parse_frame(value) -> int:
    if isinstance(value, bool):
        raise ValueError("Resume frame must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            raise ValueError("Resume frame must be an integer") from None
    raise ValueError("Resume frame must be an integer")


def _resume_tokens(tokens) -> tuple[int, tuple[float, float, float, float] | None]:
    if not isinstance(tokens, (list, tuple)) or len(tokens) not in (1, 5):
        raise ValueError("Resume anchor expects FRAME [X Y W H]")
    frame = _parse_frame(tokens[0])
    box = _normalize_box(tokens[1:], "resume box") if len(tokens) == 5 else None
    return frame, box


def _parse_resume_entry(entry):
    if isinstance(entry, dict):
        key = "frame" if "frame" in entry else "at" if "at" in entry else None
        if key is None:
            raise ValueError("Resume anchor needs a frame or at field")
        frame = _parse_frame(entry[key])
        box = entry.get("box")
        if box is None:
            return frame, None
        return frame, _normalize_box(box, "resume box")
    if isinstance(entry, str):
        tokens = entry.replace(",", " ").split()
        if len(tokens) == 1:
            return _resume_tokens(tokens)
        if len(tokens) == 5:
            return _resume_tokens(tokens)
        raise ValueError("Resume anchor expects FRAME [X Y W H]")
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return _parse_frame(entry), None
    if isinstance(entry, (list, tuple)):
        if len(entry) == 1:
            return _resume_tokens(list(entry))
        if len(entry) == 5 and not any(
            isinstance(value, (list, tuple, dict)) for value in entry[1:]
        ):
            return _resume_tokens(list(entry))
        if len(entry) == 2:
            frame = _parse_frame(entry[0])
            box = entry[1]
            if box is None:
                return frame, None
            if isinstance(box, (list, tuple)):
                return frame, _normalize_box(box, "resume box")
            if isinstance(box, dict):
                return frame, _normalize_box(box, "resume box")
            raise ValueError("Resume anchor expects FRAME [X Y W H]")
    raise ValueError("Resume anchor expects FRAME [X Y W H]")


def _parse_resumes(resume_at, start: int, end: int):
    if resume_at is None:
        return []
    raw = []
    if isinstance(resume_at, (dict, str)):
        raw = [resume_at]
    elif isinstance(resume_at, tuple) and len(resume_at) == 2:
        first, second = resume_at
        if not isinstance(first, str) or len(first.replace(",", " ").split()) == 1:
            raw = [resume_at]
        else:
            raw = list(resume_at)
    else:
        try:
            raw = list(resume_at)
        except TypeError:
            raise ValueError("Resume anchor expects FRAME [X Y W H]") from None
    anchors = []
    seen = set()
    for entry in raw:
        frame, box = _parse_resume_entry(entry)
        if not start <= frame < end:
            raise ValueError(f"Resume frame {frame} outside tracking range")
        if frame in seen:
            raise ValueError(f"Duplicate resume frame: {frame}")
        seen.add(frame)
        anchors.append((frame, box))
    anchors.sort(key=lambda item: item[0])
    return anchors


def _feature_mask(shape, center, size):
    mask = np.zeros(shape, np.uint8)
    a, b = center.astype(int)
    dx, dy = round(size[0] / 2), round(size[1] / 2)
    cv2.rectangle(mask, (a - dx, b - dy), (a + dx, b + dy), 255, -1)
    return mask


def _weighted_median(values, weights):
    values = np.asarray(values, dtype=np.float64)
    weights = np.asarray(weights, dtype=np.float64)
    total = weights.sum()
    if total <= 1e-12:
        return float(np.median(values))
    order = np.argsort(values)
    ordered_values = values[order]
    ordered_weights = weights[order]
    cumulative = np.cumsum(ordered_weights)
    cutoff = 0.5 * cumulative[-1]
    index = int(np.searchsorted(cumulative, cutoff, side="left"))
    return float(ordered_values[min(index, len(ordered_values) - 1)])


def _weights(weighting, pts, prev, hsv, center, size):
    if weighting == "center":
        half_x, half_y = max(1.0, size[0] / 2), max(1.0, size[1] / 2)
        dx = (pts[:, 0, 0] - center[0]) / half_x
        dy = (pts[:, 0, 1] - center[1]) / half_y
        return np.exp(-3.0 * (dx * dx + dy * dy))
    if weighting == "histogram":
        if hsv is None:
            return np.ones(len(pts), np.float64)
        model = np.zeros(prev.shape, np.uint8)
        a, b = center.astype(int)
        dx, dy = round(size[0] * 0.15), round(size[1] * 0.15)
        cv2.rectangle(model, (a - dx, b - dy), (a + dx, b + dy), 255, -1)
        if not model.any():
            return np.ones(len(pts), np.float64)
        hist = cv2.calcHist([hsv], [0, 1], model, [16, 16], [0, 180, 0, 256])
        if float(hist.sum()) <= 0:
            return np.ones(len(pts), np.float64)
        norm = cv2.normalize(hist, None, 0, 255, cv2.NORM_MINMAX)
        back = cv2.calcBackProject([hsv], [0, 1], norm, [0, 180, 0, 256], 1)
        height, width = prev.shape[:2]
        xs = np.clip(np.round(pts[:, 0, 0]).astype(int), 0, width - 1)
        ys = np.clip(np.round(pts[:, 0, 1]).astype(int), 0, height - 1)
        values = back[ys, xs].astype(np.float64)
        peak = float(values.max()) if len(values) else 0.0
        if peak <= 0:
            return np.ones(len(pts), np.float64)
        return values + peak * 0.02
    return np.ones(len(pts), np.float64)


def track_region(
    project: Project,
    root: Path,
    sequence: str,
    track: str,
    clip_id: str,
    box: tuple[float, float, float, float],
    start: int | None = None,
    end: int | None = None,
    step: int = 3,
    weighting: str = "uniform",
    scale: bool = False,
    resume_at=None,
):
    if weighting not in ("uniform", "center", "histogram"):
        raise ValueError("weighting must be uniform, center or histogram")
    if not isinstance(scale, bool):
        raise ValueError("scale must be a boolean")
    seq = project.sequence(sequence)
    clip = next(
        (
            c
            for t in seq.tracks
            if t.id == track and t.kind == "video"
            for c in t.clips
            if c.id == clip_id
        ),
        None,
    )
    if clip is None:
        raise ValueError("Expected a video clip")
    try:
        x, y, w, h = _normalize_box(box)
    except ValueError:
        raise ValueError(
            "Invalid tracking range or normalized x,y,width,height"
        ) from None
    start = clip.span.start if start is None else start
    end = clip.span.end if end is None else end
    if not (
        clip.span.start <= start < end <= clip.span.end and isinstance(step, int) and step > 0
    ):
        raise ValueError("Invalid tracking range or normalized x,y,width,height")
    anchors = _parse_resumes(resume_at, start, end)
    asset = project.asset(clip.asset)
    if asset.kind != "media":
        raise ValueError("Tracking requires a recorded media clip")
    need_color = weighting == "histogram"
    keys = []
    segments = []
    final_lost = None
    with ExitStack() as stack:
        reader = Reader(stack, root / asset.path)

        def load(n, color=False):
            image = source_frame(reader, clip, seq, n)
            rgb = np.rot90(image, asset.info.rotation // 90)
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            if color:
                return gray, cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
            return gray, None

        def center_size(box_values, width, height):
            bx, by, bw, bh = box_values
            center = np.array([(bx + bw / 2) * width, (by + bh / 2) * height], np.float64)
            size = np.array([bw * width, bh * height], np.float64)
            return center, size

        prev0, _ = load(start, False)
        height, width = prev0.shape
        center, size = center_size((x, y, w, h), width, height)
        pending = list(anchors)
        current = start
        first_segment = True

        def run_segment(seg_start, seg_end, center, size, resumed):
            nonlocal reader
            prev, prev_hsv = load(seg_start, need_color)
            segment_keys = []
            lost = None
            tracked_end = seg_start
            for n in range(seg_start, seg_end):
                if n > seg_start:
                    current_frame, current_hsv = load(n, need_color)
                    mask = _feature_mask(prev.shape, center, size)
                    pts = cv2.goodFeaturesToTrack(prev, 100, 0.01, 3, mask=mask)
                    if pts is None or len(pts) < 3:
                        lost = n
                        break
                    dest, ok, _ = cv2.calcOpticalFlowPyrLK(
                        prev, current_frame, pts, None, winSize=(15, 15)
                    )
                    if dest is None:
                        lost = n
                        break
                    back, ok2, _ = cv2.calcOpticalFlowPyrLK(
                        current_frame, prev, dest, None, winSize=(15, 15)
                    )
                    if back is None:
                        lost = n
                        break
                    good = (ok & ok2).ravel().astype(bool) & (
                        np.linalg.norm(back - pts, axis=2).ravel() < 1.5
                    )
                    if good.sum() < max(3, len(pts) * 0.35):
                        lost = n
                        break
                    if scale:
                        source_points = pts[good, 0].astype(np.float32)
                        target_points = dest[good, 0].astype(np.float32)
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
                        factor = float(
                            np.sqrt(linear[0, 0] ** 2 + linear[1, 0] ** 2)
                        )
                        if not 0.25 <= factor <= 4.0:
                            lost = n
                            break
                        center = linear @ center + translation
                        size = size * factor
                        size = np.array(
                            [
                                np.clip(size[0], 2.0, width),
                                np.clip(size[1], 2.0, height),
                            ]
                        )
                    else:
                        displacements = (dest - pts)[good, 0]
                        if weighting == "uniform":
                            delta = np.median(displacements, axis=0)
                        else:
                            weights = _weights(
                                weighting,
                                pts,
                                prev,
                                prev_hsv,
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
                    prev, prev_hsv = current_frame, current_hsv
                tracked_end = n + 1
                if (n - start) % step == 0 or n == end - 1 or (resumed and n == seg_start):
                    values = [
                        ("mask_x", center[0] / width),
                        ("mask_y", center[1] / height),
                    ]
                    if scale:
                        values.extend(
                            [
                                ("mask_w", size[0] / width),
                                ("mask_h", size[1] / height),
                            ]
                        )
                    for channel, raw in values:
                        if channel in ("mask_w", "mask_h"):
                            value = float(np.clip(raw, 1e-4, 1.0))
                        else:
                            value = float(np.clip(raw, 0.0, 1.0))
                        segment_keys.append(
                            Key(
                                channel=channel,
                                frame=n - clip.span.start,
                                value=value,
                            )
                        )
            return segment_keys, lost, tracked_end, center, size

        while True:
            while pending and pending[0][0] == current:
                _, anchor_box = pending.pop(0)
                if anchor_box is not None:
                    center, size = center_size(anchor_box, width, height)
            segment_end = pending[0][0] if pending else end
            resumed = not first_segment
            anchor = [
                (center[0] - size[0] / 2) / width,
                (center[1] - size[1] / 2) / height,
                size[0] / width,
                size[1] / height,
            ]
            segment_keys, lost, tracked_end, center, size = run_segment(
                current, segment_end, center, size, resumed
            )
            keys.extend(segment_keys)
            segments.append(
                {
                    "start": current,
                    "end": tracked_end,
                    "requested_end": segment_end,
                    "lost_at": lost,
                    "resumed": resumed,
                    "anchor_box": [float(np.clip(value, 0, 1)) for value in anchor],
                    "keys": len(segment_keys),
                }
            )
            first_segment = False
            final_lost = lost
            if not pending:
                break
            current = pending[0][0]

    m = clip.picture.mask or Mask(action="blur")
    keep = [
        k
        for k in clip.picture.keys
        if not (
            k.channel.startswith("mask_")
            and start <= k.frame + clip.span.start < end
        )
    ]
    picture = _change(clip.picture, mask=_change(m, width=w, height=h), keys=(*keep, *keys))
    op = Visual(sequence=sequence, track=track, clip_id=clip_id, settings=picture)
    return {
        "lost_at": final_lost,
        "segments": segments,
        "resumed": [segment["start"] for segment in segments if segment["resumed"]],
        "weighting": weighting,
        "scale": scale,
        "operations": [op.model_dump(mode="json", exclude_unset=False)],
    }
