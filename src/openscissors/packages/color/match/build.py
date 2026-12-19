"""Measure reference and target patches and emit editable grade stages."""

import math
from contextlib import ExitStack

import numpy as np

from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual, _change
from openscissors.layers import rasterize
from openscissors.timing import FrameRange
from openscissors.video import Reader, source_frame

_LUMA = np.array([0.299, 0.587, 0.114], dtype=np.float64)
_MAX_SAMPLES = 250_000


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round(value: float) -> float:
    return round(float(value), 6)


def _parse_region(value, label: str) -> list[float]:
    if value is None:
        return [0.0, 0.0, 1.0, 1.0]
    if isinstance(value, dict):
        raw = [
            value.get("x"),
            value.get("y"),
            value.get("w", value.get("width")),
            value.get("h", value.get("height")),
        ]
    elif isinstance(value, (list, tuple)) and len(value) == 4:
        raw = list(value)
    else:
        raise ValueError(
            f"{label} must be a normalized [x, y, width, height] region"
        )
    try:
        x, y, w, h = (float(item) for item in raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must contain numeric coordinates") from None
    if not all(math.isfinite(item) for item in (x, y, w, h)):
        raise ValueError(f"{label} coordinates must be finite")
    if not (
        0.0 <= x < 1.0
        and 0.0 <= y < 1.0
        and 0.0 < w <= 1.0
        and 0.0 < h <= 1.0
    ):
        raise ValueError(f"{label} coordinates must lie inside normalized bounds")
    if x + w > 1.0 + 1e-9 or y + h > 1.0 + 1e-9:
        raise ValueError(f"{label} must stay within the frame")
    return [round(x, 6), round(y, 6), round(w, 6), round(h, 6)]


def _parse_range(value, label: str) -> FrameRange:
    if isinstance(value, FrameRange):
        return value
    if isinstance(value, dict):
        try:
            return FrameRange.model_validate(value)
        except Exception as exc:
            raise ValueError(f"Invalid {label}: {exc}") from None
    raise ValueError(f"{label} must be a frame range object with start and end")


def _overlap(clip, window: FrameRange | None, label: str) -> FrameRange:
    if window is None:
        return clip.span
    start = max(clip.span.start, window.start)
    end = min(clip.span.end, window.end)
    if start >= end:
        raise ValueError(
            f"{label} clip {clip.id} does not overlap the selected temporal range"
        )
    return FrameRange(start=start, end=end)


def _sample_frames(window: FrameRange, count: int) -> list[int]:
    length = window.length
    if length <= count:
        return list(range(window.start, window.end))
    if count == 1:
        return [window.start + (length - 1) // 2]
    picks = [
        window.start + round(index * (length - 1) / (count - 1))
        for index in range(count)
    ]
    return sorted(set(picks))


def _crop(image, region, label):
    x, y, w, h = region
    height, width = image.shape[:2]
    left = min(width - 1, max(0, int(math.floor(x * width))))
    top = min(height - 1, max(0, int(math.floor(y * height))))
    right = min(width, max(left + 1, int(math.ceil((x + w) * width))))
    bottom = min(height, max(top + 1, int(math.ceil((y + h) * height))))
    if right <= left or bottom <= top:
        raise ValueError(f"{label} region selects no pixels")
    return image[top:bottom, left:right, :3]


def _saturation_stat(values):
    gray = values @ _LUMA
    diff = values - gray[:, None]
    return float(np.linalg.norm(diff, axis=1).mean())


def _statistics(pixels, region, params, label):
    stacked = np.concatenate(
        [_crop(frame, region, label).reshape(-1, 3) for frame in pixels]
    )
    if len(stacked) > _MAX_SAMPLES:
        stride = max(1, len(stacked) // _MAX_SAMPLES)
        stacked = stacked[::stride]
    values = stacked.astype(np.float64) / 255.0
    luma = values @ _LUMA
    dark = luma <= params.exclude_shadows
    bright = luma >= params.exclude_highlights
    clipped = (
        (values <= 0.0).any(axis=1) | (values >= 1.0).any(axis=1)
        if params.exclude_clipped
        else np.zeros(len(values), dtype=bool)
    )
    valid = ~(dark | bright | clipped)
    total = int(len(values))
    kept = int(valid.sum())
    if kept == 0:
        raise ValueError(
            f"Color match exclusions removed every pixel in the {label} region; "
            "relax exclude_shadows, exclude_highlights or exclude_clipped"
        )
    chosen = values[valid]
    means = chosen.mean(axis=0)
    luma_mean = float(means @ _LUMA)
    return {
        "mean": [_round(value) for value in means],
        "luma": _round(luma_mean),
        "chroma": _round(_saturation_stat(chosen)),
        "pixels": kept,
        "samples": len(pixels),
        "exclusions": {
            "total": total,
            "kept": kept,
            "dark": int(dark.sum()),
            "bright": int(bright.sum()),
            "clipped": int(clipped.sum()),
        },
        "_values": chosen,
    }


def _load_clips(ctx, selected):
    seq = ctx.sequence
    all_clips = {
        clip.id: (track, clip)
        for track in seq.tracks
        if track.kind == "video"
        for clip in track.clips
    }
    tracks = {track.id: track for track in seq.tracks if track.kind == "video"}

    def role_clips(value, role):
        if value in all_clips:
            return [all_clips[value]]
        if value in tracks:
            track = tracks[value]
            clips = [
                (track, clip)
                for clip in track.clips
                if ctx.window is None
                or (clip.span.start < ctx.window.end and clip.span.end > ctx.window.start)
            ]
            if not clips and ctx.window is not None:
                clips = [(track, clip) for clip in track.clips]
            return clips
        asset_matches = [pair for pair in all_clips.values() if pair[1].asset == value]
        if asset_matches:
            return asset_matches
        raise ValueError(f"Unknown {role} clip, track or asset: {value}")

    roles = ctx.selection.roles
    inputs = ctx.inputs
    reference = None
    if "reference" in roles:
        choices = role_clips(roles["reference"], "reference")
        if len(choices) != 1:
            raise ValueError(
                "Reference selection must resolve to exactly one video clip; "
                "narrow selection.range, clips or the role target"
            )
        reference = choices[0]
    elif "reference" in inputs:
        raw = inputs["reference"]
        if not isinstance(raw, str):
            raise ValueError("inputs.reference must be a clip, track or asset ID string")
        choices = role_clips(raw, "reference")
        if len(choices) != 1:
            raise ValueError("inputs.reference must resolve to exactly one video clip")
        reference = choices[0]
    else:
        if len(selected) < 2:
            raise ValueError("color.match requires a reference and at least one target clip")
        reference = selected[0]

    seen = {reference[1].id}
    targets = []
    if "target" in roles:
        for pair in role_clips(roles["target"], "target"):
            if pair[1].id not in seen:
                seen.add(pair[1].id)
                targets.append(pair)
    elif "targets" in inputs:
        raw = inputs["targets"]
        if not isinstance(raw, list) or not raw:
            raise ValueError(
                "inputs.targets must be a non-empty list of clip/track/asset IDs"
            )
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("Each inputs.targets entry must be a string ID")
            for pair in role_clips(item, "target"):
                if pair[1].id not in seen:
                    seen.add(pair[1].id)
                    targets.append(pair)
    else:
        for pair in selected:
            if pair[1].id not in seen:
                seen.add(pair[1].id)
                targets.append(pair)
    if not targets:
        raise ValueError(
            "color.match requires at least one target clip distinct from the reference"
        )
    targets.sort(key=lambda pair: (pair[1].span.start, pair[0].id, pair[1].id))
    return reference, targets


def _decode(stack, project, seq, root, clip, track, frames, region, label, params):
    asset = project.asset(clip.asset)
    if clip.nested:
        raise ValueError(
            "color.match samples media or native image layers, not nested sequences"
        )
    transform = {
        "asset": asset.id,
        "space": "sRGB display-encoded 8-bit full range",
        "transfer": "sRGB",
        "processing": "raw clip decode before picture grade",
    }
    if asset.kind == "media":
        path = root / asset.path
        reader = Reader(stack, path)
        images = []
        for n in frames:
            image = source_frame(reader, clip, seq, n)
            rotation = asset.info.rotation
            if rotation:
                image = np.rot90(image, rotation // 90).copy()
            images.append(np.asarray(image[:, :, :3]))
        height, width = images[0].shape[:2]
        transform.update(
            {
                "kind": "media",
                "path": asset.path,
                "width": int(width),
                "height": int(height),
                "rotation": int(asset.info.rotation),
            }
        )
    else:
        image = rasterize(asset, seq.width, seq.height, root)[:, :, :3]
        height, width = image.shape[:2]
        images = [np.asarray(image)] * len(frames)
        transform.update(
            {
                "kind": asset.kind,
                "width": int(width),
                "height": int(height),
                "rotation": 0,
            }
        )
    stats = _statistics(images, region, params, label)
    return stats, transform


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    project = ctx.project
    selected = ctx.clips(kind="video")
    reference, targets = _load_clips(ctx, selected)
    ref_track, ref_clip = reference
    inputs = ctx.inputs
    default_window = ctx.window
    ref_window = (
        _parse_range(inputs["reference_range"], "reference_range")
        if "reference_range" in inputs
        else default_window
    )
    target_window = (
        _parse_range(inputs["target_range"], "target_range")
        if "target_range" in inputs
        else default_window
    )
    default_region = _parse_region(inputs.get("region"), "region")
    ref_region = (
        _parse_region(inputs["reference_region"], "reference_region")
        if "reference_region" in inputs
        else default_region
    )
    target_region = (
        _parse_region(inputs["target_region"], "target_region")
        if "target_region" in inputs
        else default_region
    )
    ref_temporal = _overlap(ref_clip, ref_window, "Reference")
    ref_frames = _sample_frames(ref_temporal, params.sample_frames)
    with ExitStack() as stack:
        ref_stats, ref_transform = _decode(
            stack,
            project,
            seq,
            ctx.root,
            ref_clip,
            ref_track,
            ref_frames,
            ref_region,
            "reference",
            params,
        )
        target_payloads = []
        for track, clip in targets:
            temporal = _overlap(clip, target_window, f"Target {clip.id}")
            frames = _sample_frames(temporal, params.sample_frames)
            stats, transform = _decode(
                stack,
                project,
                seq,
                ctx.root,
                clip,
                track,
                frames,
                target_region,
                f"target {clip.id}",
                params,
            )
            target_payloads.append((track, clip, temporal, stats, transform))

    operations = []
    generated = []
    affected = []
    corrections = []
    target_metadata = []
    clamped = []
    heavy_exclusions = []
    for track, clip, temporal, stats, transform in target_payloads:
        base_grade = clip.picture.grade
        exposure_stops = base_grade.exposure
        gain = tuple(base_grade.gain)
        saturation = base_grade.saturation
        raw_exposure = 0.0
        raw_gain = [1.0, 1.0, 1.0]
        raw_saturation = 1.0
        if params.match_exposure:
            ratio = ref_stats["luma"] / max(stats["luma"], 1e-6)
            raw_exposure = math.log2(ratio) if ratio > 0 else 0.0
            limited = _clamp(
                raw_exposure,
                -params.max_exposure_stops,
                params.max_exposure_stops,
            )
            if limited != raw_exposure:
                clamped.append(
                    {
                        "clip": clip.id,
                        "stage": "exposure",
                        "value": _round(raw_exposure),
                    }
                )
            raw_exposure = limited
            exposure_stops = _clamp(
                raw_exposure * params.exposure_strength,
                -params.max_exposure_stops,
                params.max_exposure_stops,
            )
            exposure_stops = _clamp(exposure_stops, -16.0, 16.0)
        if params.match_balance:
            gain_values = []
            for index in range(3):
                ref_chroma = ref_stats["mean"][index] / max(ref_stats["luma"], 1e-6)
                target_chroma = stats["mean"][index] / max(stats["luma"], 1e-6)
                ratio = ref_chroma / max(target_chroma, 1e-6)
                if not math.isfinite(ratio) or ratio <= 0:
                    ratio = 1.0
                ratio = _clamp(ratio, params.min_gain, params.max_gain)
                raw_gain[index] = ratio
                blended = _clamp(
                    1.0 + (ratio - 1.0) * params.balance_strength,
                    params.min_gain,
                    params.max_gain,
                )
                gain_values.append(_round(blended))
            gain = (gain_values[0], gain_values[1], gain_values[2])
        if params.match_saturation:
            factor_rgb = np.array(
                [
                    2.0 ** exposure_stops * gain[0],
                    2.0 ** exposure_stops * gain[1],
                    2.0 ** exposure_stops * gain[2],
                ],
                dtype=np.float64,
            )
            effective = np.clip(stats["_values"] * factor_rgb, 0.0, 1.0)
            effective_chroma = _saturation_stat(effective)
            if effective_chroma <= 1e-6:
                factor = 1.0 if ref_stats["chroma"] <= 1e-6 else params.max_saturation
            else:
                factor = ref_stats["chroma"] / effective_chroma
            if not math.isfinite(factor):
                factor = 1.0
            clamped_factor = _clamp(factor, 0.0, params.max_saturation)
            if clamped_factor != factor:
                clamped.append(
                    {
                        "clip": clip.id,
                        "stage": "saturation",
                        "value": _round(factor),
                    }
                )
            raw_saturation = clamped_factor
            blended = 1.0 + (clamped_factor - 1.0) * params.saturation_strength
            saturation = _clamp(blended, 0.0, min(8.0, params.max_saturation))
        updates = {}
        if params.match_exposure:
            updates["exposure"] = _round(exposure_stops)
        if params.match_balance:
            updates["gain"] = tuple(_round(value) for value in gain)
        if params.match_saturation:
            updates["saturation"] = _round(saturation)
        new_grade = _change(base_grade, **updates)
        picture = _change(clip.picture, grade=new_grade)
        operations.append(
            Visual(sequence=seq.id, track=track.id, clip_id=clip.id, settings=picture)
        )
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture/grade"
        if params.match_exposure:
            generated.append(ctx.own(prefix + "/exposure", new_grade.exposure))
        if params.match_balance:
            generated.append(ctx.own(prefix + "/gain", list(new_grade.gain)))
        if params.match_saturation:
            generated.append(ctx.own(prefix + "/saturation", new_grade.saturation))
        affected.append(temporal)
        correction = {
            "clip": clip.id,
            "track": track.id,
            "asset": clip.asset,
            "exposure_stops": new_grade.exposure,
            "gain": list(new_grade.gain),
            "saturation": new_grade.saturation,
            "raw": {
                "exposure_stops": _round(raw_exposure),
                "gain": [_round(value) for value in raw_gain],
                "saturation": _round(raw_saturation),
            },
        }
        corrections.append(correction)
        excluded = stats["exclusions"]
        if excluded["total"] and excluded["kept"] / excluded["total"] < 0.35:
            heavy_exclusions.append(
                {
                    "clip": clip.id,
                    "kept": excluded["kept"],
                    "total": excluded["total"],
                }
            )
        target_metadata.append(
            {
                "clip": clip.id,
                "track": track.id,
                "asset": clip.asset,
                "temporal_range": temporal.model_dump(mode="json"),
                "region": target_region,
                "frames": list(
                    _sample_frames(temporal, params.sample_frames)
                ),
                "stats": {
                    key: value for key, value in stats.items() if key != "_values"
                },
                "input_transform": transform,
                "correction": correction,
            }
        )
    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Compare reference and matched patches, waveform/parade and vectorscope; tune "
                "exposure, neutral balance and saturation stages independently or reset one field."
            ),
            commands=("inspect compare", "inspect scopes", "inspect sheet"),
            range=FrameRange(
                start=min(item.start for item in affected),
                end=max(item.end for item in affected),
            ),
            details={
                "reference": ref_clip.id,
                "targets": [clip.id for _, clip in targets],
                "stages": {
                    "exposure": params.match_exposure,
                    "balance": params.match_balance,
                    "saturation": params.match_saturation,
                },
            },
        )
    ]
    if clamped or heavy_exclusions:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "One or more corrections hit a clamp or heavy pixel exclusion; verify the "
                    "selected region is representative or adjust strength/limits."
                ),
                commands=("query instances --component color.match",),
                fallback=True,
                details={"clamped": clamped, "heavy_exclusions": heavy_exclusions},
            )
        )
    metadata = {
        "reference": {
            "clip": ref_clip.id,
            "track": ref_track.id,
            "asset": ref_clip.asset,
            "temporal_range": ref_temporal.model_dump(mode="json"),
            "region": ref_region,
            "frames": ref_frames,
            "stats": {key: value for key, value in ref_stats.items() if key != "_values"},
            "input_transform": ref_transform,
        },
        "targets": target_metadata,
        "target_count": len(target_metadata),
        "reference_clip": ref_clip.id,
        "corrections": corrections,
        "clamped": clamped,
        "input_transform_space": "sRGB display-encoded 8-bit full range",
        "stages": {
            "exposure": {
                "enabled": params.match_exposure,
                "strength": params.exposure_strength,
            },
            "balance": {
                "enabled": params.match_balance,
                "strength": params.balance_strength,
            },
            "saturation": {
                "enabled": params.match_saturation,
                "strength": params.saturation_strength,
            },
        },
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
