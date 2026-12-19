"""Build sample-accurate editable gain keys that level dialogue clips."""

import math
from fractions import Fraction

from openscissors.component_support import (
    clip_audio_segment,
    decode_asset_audio,
    resolve_clips_for_ref,
    rms_db,
)
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Mixdown
from openscissors.sound import GainKey, Mix, merge_gain_envelopes
from openscissors.timing import FrameRange

_DECODE_RATE = 16000


def _parse_point(raw, label):
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object with frame and rms_db")
    unknown = sorted(set(raw) - {"frame", "rms_db"})
    if unknown:
        raise ValueError(f"Unknown field in {label}: {unknown[0]}")
    if "frame" not in raw or "rms_db" not in raw:
        raise ValueError(f"{label} requires frame and rms_db")
    frame = raw["frame"]
    if isinstance(frame, bool) or not isinstance(frame, int):
        raise ValueError(f"{label}.frame must be an integer timeline frame")
    if frame < 0:
        raise ValueError(f"{label}.frame must not be negative")
    value = raw["rms_db"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label}.rms_db must be a number")
    measured = float(value)
    if not math.isfinite(measured):
        raise ValueError(f"{label}.rms_db must be finite")
    if not -240.0 <= measured <= 0.0:
        raise ValueError(f"{label}.rms_db must lie between -240 and 0 dBFS")
    return frame, measured


def _parse_levels(ctx, raw):
    if isinstance(raw, dict):
        if "points" in raw:
            clip_ref = raw.get("clip")
            if not isinstance(clip_ref, str) or not clip_ref:
                raise ValueError("inputs.levels with points requires a clip ID")
            unknown = sorted(set(raw) - {"clip", "points"})
            if unknown:
                raise ValueError(f"Unknown field in inputs.levels: {unknown[0]}")
            entries = [(clip_ref, raw["points"])]
        else:
            if not raw:
                raise ValueError("inputs.levels must not be empty")
            entries = []
            for key, value in raw.items():
                if not isinstance(key, str) or not key:
                    raise ValueError("inputs.levels keys must be clip IDs")
                if isinstance(value, dict):
                    unknown = sorted(set(value) - {"points"})
                    if unknown or "points" not in value:
                        raise ValueError(
                            f"inputs.levels[{key}] must be a list of points or {{points}}"
                        )
                    entries.append((key, value["points"]))
                else:
                    entries.append((key, value))
    elif isinstance(raw, list):
        if not raw:
            raise ValueError("inputs.levels must not be empty")
        if all(
            isinstance(item, dict) and "clip" in item and "points" not in item for item in raw
        ):
            grouped = {}
            for index, item in enumerate(raw):
                clip_ref = item.get("clip")
                if not isinstance(clip_ref, str) or not clip_ref:
                    raise ValueError(f"inputs.levels[{index}].clip must be a clip ID")
                grouped.setdefault(clip_ref, []).append(
                    {key: value for key, value in item.items() if key != "clip"}
                )
            entries = list(grouped.items())
        else:
            entries = []
            for index, item in enumerate(raw):
                if not isinstance(item, dict) or "clip" not in item or "points" not in item:
                    raise ValueError(
                        f"inputs.levels[{index}] must be a point with clip or a {{clip, points}} group"
                    )
                unknown = sorted(set(item) - {"clip", "points"})
                if unknown:
                    raise ValueError(f"Unknown field in inputs.levels[{index}]: {unknown[0]}")
                clip_ref = item["clip"]
                if not isinstance(clip_ref, str) or not clip_ref:
                    raise ValueError(f"inputs.levels[{index}].clip must be a clip ID")
                entries.append((clip_ref, item["points"]))
    else:
        raise ValueError(
            "inputs.levels must map clip IDs to points or be a list of clip/point objects"
        )
    normalized = {}
    for ref, points_raw in entries:
        if not isinstance(points_raw, list) or not points_raw:
            raise ValueError(f"inputs.levels for {ref} must be a non-empty list of points")
        pairs = resolve_clips_for_ref(ctx, ref, f"inputs.levels entry {ref}", kind="audio")
        if len(pairs) != 1:
            raise ValueError(
                f"inputs.levels entry {ref} must resolve to exactly one audio clip; found {len(pairs)}"
            )
        clip_id = pairs[0][1].id
        if clip_id in normalized:
            raise ValueError(f"Duplicate inputs.levels entry for clip {clip_id}")
        seen = set()
        points = []
        for index, item in enumerate(points_raw):
            frame, measured = _parse_point(item, f"inputs.levels[{clip_id}][{index}]")
            if frame in seen:
                raise ValueError(f"Duplicate inputs.levels frame {frame} for clip {clip_id}")
            seen.add(frame)
            points.append({"frame": frame, "rms_db": round(measured, 6)})
        points.sort(key=lambda item: item["frame"])
        normalized[clip_id] = points
    return normalized


def _gain_for_level(measured_db, params):
    if measured_db <= params.gate_db:
        return 0.0, True
    raw = params.target_db - measured_db
    gain = max(params.min_gain_db, min(params.max_gain_db, raw))
    return round(gain, 3) + 0.0, False


def _make_key(seq, sample, gain_db):
    return GainKey(at=Fraction(sample, seq.sample_rate), gain_db=gain_db)


def _explicit_points(ctx, clip, params, points):
    seq = ctx.sequence
    keys = []
    gated = 0
    gains = []
    previous_sample = None
    for point in points:
        frame = point["frame"]
        if not clip.span.start <= frame < clip.span.end:
            raise ValueError(
                f"inputs.levels frame {frame} lies outside clip {clip.id} span "
                f"{clip.span.start}..{clip.span.end}"
            )
        if ctx.window is not None and not (ctx.window.start <= frame < ctx.window.end):
            continue
        sample = seq.sample_at(frame)
        if previous_sample is not None and sample <= previous_sample:
            raise ValueError(
                f"inputs.levels frames for clip {clip.id} collide on the sample clock"
            )
        previous_sample = sample
        gain, was_gated = _gain_for_level(float(point["rms_db"]), params)
        keys.append(_make_key(seq, sample, gain))
        gains.append(gain)
        gated += int(was_gated)
    return keys, gated, gains


def _decoded_points(ctx, clip, params, lo, hi):
    seq = ctx.sequence
    asset = ctx.project.asset(clip.asset)
    samples = decode_asset_audio(ctx, asset, rate=_DECODE_RATE)
    segment = clip_audio_segment(
        ctx, clip, samples, _DECODE_RATE, window=FrameRange(start=lo, end=hi)
    )
    if not len(segment):
        raise ValueError(f"Decoded audio for clip {clip.id} is empty")
    win = max(1, round(params.window_ms * _DECODE_RATE / 1000))
    hop = max(1, round(params.hop_ms * _DECODE_RATE / 1000))
    total = len(segment)
    if total <= win:
        starts = [0]
    else:
        starts = list(range(0, total - win + 1, hop))
        if starts[-1] + win < total:
            starts.append(total - win)
        starts = sorted(set(starts))
    keys = []
    gated = 0
    gains = []
    previous_sample = None
    for start in starts:
        measured = rms_db(segment[start : start + win])
        gain, was_gated = _gain_for_level(measured, params)
        timeline_seconds = Fraction(lo, 1) / seq.fps + Fraction(start, _DECODE_RATE)
        sample = round(timeline_seconds * seq.sample_rate)
        if previous_sample is not None and sample <= previous_sample:
            raise ValueError(
                f"Decoded analysis windows for clip {clip.id} collide on the sample clock"
            )
        previous_sample = sample
        keys.append(_make_key(seq, sample, gain))
        gains.append(gain)
        gated += int(was_gated)
    return keys, gated, gains


def _fallback(ctx, *, track, clip, reason, task_assets, hints, failures, code, task=True):
    failures.append(
        {
            "track": track.id,
            "clip": clip.id,
            "asset": clip.asset,
            "reason": code,
            "detail": reason,
        }
    )
    hints.append(
        InspectionHint(
            kind="fallback",
            reason=reason,
            commands=(
                "query timeline",
                "observe query --timeline --kind speech",
                "inspect plan",
            ),
            fallback=True,
            details={"track": track.id, "clip": clip.id, "asset": clip.asset},
        )
    )
    if task:
        task_assets.setdefault(clip.asset, reason)


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    voice = ctx.track_for_role(
        "voice", "dialogue", "mic", "speech", kind="audio", required=False
    )
    tracks = [voice] if voice is not None else ctx.tracks(kind="audio")
    if not tracks:
        raise ValueError("audio.leveling requires at least one selected audio track")
    pairs = ctx.clips(kind="audio", tracks=tracks)
    if not pairs:
        raise ValueError("audio.leveling requires at least one selected audio clip")
    pairs = sorted(pairs, key=lambda pair: (pair[0].id, pair[1].span.start, pair[1].id))
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    explicit_mode = False
    provided_levels = None
    if "levels" in ctx.inputs:
        provided_levels = _parse_levels(ctx, ctx.inputs["levels"])
        explicit_mode = True
    elif (
        ctx.existing is not None
        and not ctx.inputs
        and isinstance(existing_meta.get("levels_input"), dict)
        and existing_meta.get("level_source_mode") == "inputs"
    ):
        provided_levels = _parse_levels(ctx, existing_meta["levels_input"])
        explicit_mode = True
    operations = []
    generated = []
    applied = []
    failures = []
    hints = []
    task_assets = {}
    affected = []
    all_boundaries = []
    for track, clip in pairs:
        if track.locked:
            _fallback(
                ctx,
                track=track,
                clip=clip,
                reason=(
                    f"Skipped clip {clip.id} on locked audio track {track.id}; unlock the "
                    "track to level it."
                ),
                task_assets=task_assets,
                hints=hints,
                failures=failures,
                code="locked",
                task=False,
            )
            continue
        if not clip.enabled:
            _fallback(
                ctx,
                track=track,
                clip=clip,
                reason=f"Skipped disabled clip {clip.id}; enable it to level it.",
                task_assets=task_assets,
                hints=hints,
                failures=failures,
                code="disabled",
                task=False,
            )
            continue
        lo, hi = clip.span.start, clip.span.end
        if ctx.window is not None:
            overlap = clip.span.intersect(ctx.window)
            if overlap is None:
                continue
            lo, hi = overlap.start, overlap.end
        added_keys = []
        gated = 0
        gains = []
        source = "inputs" if explicit_mode else "decoded"
        if explicit_mode:
            points = provided_levels.get(clip.id)
            if not points:
                _fallback(
                    ctx,
                    track=track,
                    clip=clip,
                    reason=(
                        f"No precomputed level points were supplied for clip {clip.id}; "
                        "add its window points to inputs.levels or omit inputs.levels to "
                        "measure the media directly."
                    ),
                    task_assets=task_assets,
                    hints=hints,
                    failures=failures,
                    code="missing_levels",
                )
                continue
            added_keys, gated, gains = _explicit_points(ctx, clip, params, points)
            if not added_keys:
                _fallback(
                    ctx,
                    track=track,
                    clip=clip,
                    reason=(
                        f"No supplied level points for clip {clip.id} lie inside the "
                        "selected timeline range."
                    ),
                    task_assets=task_assets,
                    hints=hints,
                    failures=failures,
                    code="no_levels_in_range",
                )
                continue
        else:
            try:
                added_keys, gated, gains = _decoded_points(ctx, clip, params, lo, hi)
            except (ValueError, OSError) as exc:
                _fallback(
                    ctx,
                    track=track,
                    clip=clip,
                    reason=(
                        f"Audio decode was unavailable for clip {clip.id} ({clip.asset}): "
                        f"{exc}. Supply precomputed inputs.levels windows or restore the "
                        "media source, then apply again."
                    ),
                    task_assets=task_assets,
                    hints=hints,
                    failures=failures,
                    code="decode_unavailable",
                )
                continue
        path = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/mix/gain_keys"
        raw_base = ctx.original(path, []) or []
        base_keys = [GainKey.model_validate(item) for item in raw_base]
        combined = merge_gain_envelopes(base_keys, added_keys, seq.sample_rate)
        new_mix = Mix.model_validate(
            {
                **clip.mix.model_dump(mode="json"),
                "gain_keys": [key.model_dump(mode="json") for key in combined],
            }
        )
        if new_mix != clip.mix:
            operations.append(
                Mixdown(
                    sequence=seq.id,
                    track=track.id,
                    clip_id=clip.id,
                    settings=new_mix,
                )
            )
        generated.append(
            ctx.own(
                path,
                [key.model_dump(mode="json") for key in combined],
            )
        )
        boundaries = [round(key.at * seq.sample_rate) for key in added_keys]
        combined_boundaries = [round(key.at * seq.sample_rate) for key in combined]
        all_boundaries.extend(boundaries)
        affected.append(FrameRange(start=lo, end=hi))
        target = {
            "track": track.id,
            "clip": clip.id,
            "asset": clip.asset,
            "source": source,
            "span": {"start": lo, "end": hi},
            "window_count": len(added_keys),
            "gated_windows": gated,
            "added_keys": len(added_keys),
            "base_keys": len(base_keys),
            "gain_key_count": len(combined),
            "min_added_gain_db": min(gains),
            "max_added_gain_db": max(gains),
            "sample_boundaries": boundaries,
            "combined_boundaries": combined_boundaries,
            "target_db": params.target_db,
        }
        applied.append(target)
        _ = clip
    tasks = tuple(
        TaskRequest(
            kind="measure",
            asset=asset,
            stream="audio",
            provider="audio-levels",
            description=(
                "Measure windowed RMS levels for dialogue leveling; include precomputed "
                "levels if local decoding is unavailable."
            ),
        )
        for asset in sorted(task_assets)
    )
    if applied:
        bounds = FrameRange(
            start=min(span.start for span in affected),
            end=max(span.end for span in affected),
        )
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Listen across quiet and loud passages for pumping or boosted room "
                    "noise; gain keys are editable sample-timed points on each clip."
                ),
                commands=(
                    "inspect listen --solo " + applied[0]["track"],
                    "inspect measure",
                    "inspect plan",
                ),
                range=bounds,
            )
        )
    sources = {item["source"] for item in applied}
    level_source = (
        None if not sources else (next(iter(sources)) if len(sources) == 1 else "mixed")
    )
    base_total = sum(item["base_keys"] for item in applied)
    metadata = {
        "target_count": len(pairs),
        "applied_count": len(applied),
        "fallback_count": len(failures),
        "fallback": bool(failures),
        "skipped_locked": sum(1 for item in failures if item["reason"] == "locked"),
        "tracks": sorted({item["track"] for item in applied}),
        "clips": [item["clip"] for item in applied],
        "target_db": params.target_db,
        "window_ms": params.window_ms,
        "hop_ms": params.hop_ms,
        "min_gain_db": params.min_gain_db,
        "max_gain_db": params.max_gain_db,
        "gate_db": params.gate_db,
        "base_keys": base_total,
        "added_key_count": sum(item["added_keys"] for item in applied),
        "gain_key_count": sum(item["gain_key_count"] for item in applied),
        "gated_windows": sum(item["gated_windows"] for item in applied),
        "window_count": sum(item["window_count"] for item in applied),
        "sample_boundaries": sorted(set(all_boundaries)),
        "level_source": level_source,
        "level_source_mode": "inputs" if explicit_mode else "decode",
        "levels_input": provided_levels
        if explicit_mode and isinstance(provided_levels, dict)
        else None,
        "results": applied,
        "failures": failures,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=tasks,
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
