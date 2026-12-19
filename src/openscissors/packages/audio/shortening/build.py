"""Shorten a music clip on phrase boundaries with editable retime segments."""

from openscissors.component_support import single_clip
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Mixdown, RetimeSegment, RetimeSegments
from openscissors.model import Clip
from openscissors.sound import Mix
from openscissors.timing import FrameRange


def _parse_beat_list(raw, label):
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of timeline frames or {{at}} objects")
    frames = []
    for index, item in enumerate(raw):
        if isinstance(item, dict):
            allowed = {"at", "frame"}
            unknown = sorted(set(item) - allowed)
            if unknown:
                raise ValueError(f"Unknown {label}[{index}] field: {unknown[0]}")
            if "at" in item and "frame" in item:
                raise ValueError(f"{label}[{index}] cannot set both at and frame")
            value = item.get("at", item.get("frame"))
        else:
            value = item
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label}[{index}] must be an integer timeline frame")
        if value < 0:
            raise ValueError(f"{label}[{index}] must not be negative")
        frames.append(value)
    return sorted(set(frames))


def _resolve_target(ctx):
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    seq = ctx.sequence
    if (
        ctx.existing is not None
        and isinstance(existing_meta.get("clip_id"), str)
        and isinstance(existing_meta.get("track"), str)
    ):
        clip_id = existing_meta["clip_id"]
        track_id = existing_meta["track"]
        track = next((item for item in seq.tracks if item.id == track_id), None)
        if track is None:
            raise ValueError(
                f"Shortened clip track {track_id} no longer exists; detach the instance and apply again"
            )
        if track.kind != "audio":
            raise ValueError(f"Track {track_id} is not an audio track")
        clip = next((item for item in track.clips if item.id == clip_id), None)
        if clip is None:
            raise ValueError(
                f"Shortened clip {clip_id} no longer exists on {track_id}; detach the instance and apply again"
            )
        return track, clip
    return single_clip(
        ctx,
        roles=("music", "shorten", "target", "clip"),
        input_key="clip",
        label="audio clip",
        kind="audio",
    )


def _boundaries(start, end, beats, beats_per_phrase):
    interior = sorted({frame for frame in beats if start < frame < end})
    if not interior:
        return [start, end]
    boundaries = [start]
    boundaries.extend(
        interior[index]
        for index in range(beats_per_phrase - 1, len(interior), beats_per_phrase)
    )
    boundaries.append(end)
    ordered = []
    for frame in boundaries:
        if not ordered or frame > ordered[-1]:
            ordered.append(frame)
    return ordered


def _select_block(phrases, excess, end):
    best = None
    count = len(phrases)
    for first in range(1, count - 1):
        total = 0
        for last in range(first, count - 1):
            total += phrases[last][1] - phrases[last][0]
            if total > excess:
                break
            drop_end = phrases[last][1]
            residual = excess - total
            if residual > end - drop_end:
                continue
            key = (total, -phrases[first][0])
            if best is None or key > best["key"]:
                best = {
                    "key": key,
                    "first": first,
                    "last": last,
                    "total": total,
                    "drop_start": phrases[first][0],
                    "drop_end": drop_end,
                    "residual": residual,
                }
    return best


def _beat_source(ctx, baseline, existing_meta):
    """Return (explicit_input_beats, beats, source, missing_new_beats)."""
    if "beats" in ctx.inputs or "beat_frames" in ctx.inputs or "beat_grid" in ctx.inputs:
        key = (
            "beats"
            if "beats" in ctx.inputs
            else ("beat_frames" if "beat_frames" in ctx.inputs else "beat_grid")
        )
        raw = _parse_beat_list(ctx.inputs[key], f"inputs.{key}")
        if not raw:
            raise ValueError(f"inputs.{key} must not be empty")
        return raw, raw, "inputs"
    if ctx.existing is not None and not ctx.inputs:
        stored_input = existing_meta.get("input_beats")
        if isinstance(stored_input, list):
            raw = _parse_beat_list(stored_input, "instance metadata input_beats")
            return raw, raw, "inputs"
        if existing_meta.get("beat_source") == "observations" and isinstance(
            existing_meta.get("beats"), list
        ):
            raw = _parse_beat_list(existing_meta["beats"], "instance metadata beats")
            return None, raw, "observations"
    report = ctx.observations(("beat",), assets=[baseline.asset])
    beats = []
    for row in report["occurrences"]:
        if row.get("kind") != "beat" or row.get("end") is not None:
            continue
        value = row.get("start")
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value >= 0:
            beats.append(value)
    return None, sorted(set(beats)), "observations"


def _restore_operations(ctx, track, clip, baseline, old_extra_present, params):
    """Restore the baseline clip and remove previous generated segments."""
    seq = ctx.sequence
    segments = (
        RetimeSegment(
            id=clip.id,
            span=baseline.span,
            source_in=baseline.source_in,
            rate=baseline.rate,
            end_rate=baseline.end_rate,
            picture=baseline.picture,
        ),
    )
    operations = [
        RetimeSegments(
            sequence=seq.id,
            track=track.id,
            clip_id=clip.id,
            segments=segments,
            replace=tuple(old_extra_present),
            ripple=params.ripple,
        ),
        Mixdown(
            sequence=seq.id,
            track=track.id,
            clip_id=clip.id,
            settings=baseline.mix,
        ),
    ]
    generated = []
    base = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}"
    generated.extend(ctx.own(f"{base}/{key}", None) for key in Clip.model_fields)
    return tuple(operations), tuple(generated)


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    track, clip = _resolve_target(ctx)
    if track.locked:
        raise ValueError(f"Track {track.id} is locked")
    baseline = (
        Clip.model_validate(existing_meta["baseline_clip"])
        if ctx.existing is not None and isinstance(existing_meta.get("baseline_clip"), dict)
        else clip
    )
    clip_id = clip.id
    old_extra_ids = []
    if ctx.existing is not None and isinstance(existing_meta.get("extra_clip_ids"), list):
        current_ids = {item.id for item in track.clips}
        old_extra_ids = [
            str(item)
            for item in existing_meta["extra_clip_ids"]
            if isinstance(item, str) and item != clip_id and item in current_ids
        ]
    old_extra_present = sorted(set(old_extra_ids))
    if baseline.end_rate is not None and baseline.end_rate != baseline.rate:
        raise ValueError(
            "audio.shortening supports only constant-speed clips; split or flatten the speed ramp first"
        )
    if baseline.rate <= 0:
        raise ValueError("audio.shortening requires a forward-playing clip with positive rate")
    if (params.target_end_frame is None) == (params.target_duration_frames is None):
        raise ValueError(
            "audio.shortening requires exactly one of target_end_frame or target_duration_frames"
        )
    if params.target_end_frame is not None:
        target_end_abs = params.target_end_frame
        if not baseline.span.start < target_end_abs < baseline.span.end:
            raise ValueError(
                f"target_end_frame {target_end_abs} must fall strictly inside clip {clip.id} "
                f"span {baseline.span.start}..{baseline.span.end}"
            )
        target_length = target_end_abs - baseline.span.start
    else:
        target_length = int(params.target_duration_frames)
        if not 0 < target_length < baseline.span.length:
            raise ValueError(
                f"target_duration_frames {target_length} must be shorter than clip {clip.id} "
                f"length {baseline.span.length}"
            )
        target_end_abs = baseline.span.start + target_length
    original_length = baseline.span.length
    excess = original_length - target_length
    fps = seq.fps
    explicit_input, raw_beats, beat_source = _beat_source(ctx, baseline, existing_meta)
    input_beats_meta = (
        explicit_input
        if explicit_input is not None
        else existing_meta.get("input_beats")
        if isinstance(existing_meta.get("input_beats"), list)
        else None
    )
    beats_in = sorted(
        {frame for frame in raw_beats if baseline.span.start <= frame <= baseline.span.end}
    )
    grid_used = False
    missing_beats = not beats_in
    if not beats_in and params.fallback_beat_frames > 0:
        step = params.fallback_beat_frames
        beats_in = list(range(baseline.span.start, baseline.span.end, step))
        if not beats_in or beats_in[-1] != baseline.span.end:
            beats_in.append(baseline.span.end)
        beat_source = "grid"
        grid_used = True
        missing_beats = True
    if not beats_in:
        tasks = ()
        if ctx.project.asset(clip.asset).kind == "media":
            tasks = (
                TaskRequest(
                    kind="analysis",
                    asset=baseline.asset,
                    stream="audio",
                    provider="beat-grid",
                    description="Detect musical beats for phrase-aware shortening.",
                ),
            )
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    f"No beats or beat observations were available for clip {clip.id} and "
                    "fallback_beat_frames is 0; no shortening was applied. Supply inputs.beats, "
                    "run beat analysis, or enable fallback_beat_frames."
                ),
                commands=(
                    "analyze " + baseline.asset + " --kind beats",
                    "observe query --timeline --kind beat",
                    "inspect plan",
                ),
                fallback=True,
                details={
                    "track": track.id,
                    "clip": clip.id,
                    "fallback_beat_frames": params.fallback_beat_frames,
                },
            ),
        )
        operations = ()
        generated = ()
        if old_extra_present:
            operations, generated = _restore_operations(
                ctx, track, clip, baseline, old_extra_present, params
            )
        metadata = {
            "track": track.id,
            "clip": clip.id,
            "asset": baseline.asset,
            "clip_id": clip.id,
            "target_end_frame": target_end_abs,
            "original_length_frames": original_length,
            "target_length_frames": target_length,
            "excess_frames": excess,
            "output_length_frames": 0,
            "removed_frames": 0,
            "tail_trim_frames": 0,
            "tail_only": False,
            "beats": [],
            "beat_count": 0,
            "beat_source": None,
            "grid_used": False,
            "missing_beats": True,
            "input_beats": input_beats_meta,
            "phrase_boundaries": [],
            "phrases": [],
            "phrase_count": 0,
            "removed_phrases": [],
            "removed_phrase_count": 0,
            "segments": [],
            "segment_ids": [],
            "extra_clip_ids": [],
            "join_fade_frames": params.join_fade_frames,
            "ripple": params.ripple,
            "fallback": True,
            "fallback_beat_frames": params.fallback_beat_frames,
            "baseline_clip": baseline.model_dump(mode="json"),
        }
        return Proposal(
            operations=operations,
            generated=generated,
            tasks=tasks,
            affected=(),
            hints=hints,
            metadata=metadata,
        )
    boundaries = _boundaries(
        baseline.span.start, baseline.span.end, beats_in, params.beats_per_phrase
    )
    phrases = [
        (boundaries[index], boundaries[index + 1]) for index in range(len(boundaries) - 1)
    ]
    best = _select_block(phrases, excess, baseline.span.end)
    fallback_reasons = []
    if best is None:
        tail_only = True
        removed_phrases = []
        drop_start = None
        drop_end = None
        removed_frames = 0
        tail_trim = excess
        tail_end = baseline.span.end - excess
        intervals = [(baseline.span.start, baseline.span.start + target_length)]
        if grid_used:
            fallback_reasons.append("grid")
        fallback_reasons.append("tail")
    else:
        tail_only = False
        removed_phrases = [
            {"start": a, "end": b} for a, b in phrases[best["first"] : best["last"] + 1]
        ]
        drop_start = best["drop_start"]
        drop_end = best["drop_end"]
        removed_frames = best["total"]
        tail_trim = best["residual"]
        tail_end = baseline.span.end - tail_trim
        intervals = []
        if drop_start > baseline.span.start:
            intervals.append((baseline.span.start, drop_start))
        if tail_end > drop_end:
            intervals.append((drop_end, tail_end))
        if grid_used:
            fallback_reasons.append("grid")
    segments = []
    cursor = baseline.span.start
    for index, (source_a, source_b) in enumerate(intervals):
        length = source_b - source_a
        if length <= 0:
            raise ValueError(f"Phrase selection produced an empty segment for clip {clip.id}")
        segment_id = clip_id if index == 0 else f"{clip_id}.cut{index}"
        span = FrameRange(start=cursor, end=cursor + length)
        source_in = baseline.map_time(source_a, fps)
        segments.append(
            RetimeSegment(
                id=segment_id,
                span=span,
                source_in=source_in,
                rate=baseline.rate,
                end_rate=baseline.end_rate,
                picture=baseline.picture,
            )
        )
        cursor += length
    output_length = cursor - baseline.span.start
    if output_length != target_length:
        raise ValueError(
            f"Shortening plan for clip {clip.id} produced {output_length} frames instead of "
            f"target {target_length}"
        )
    desired_extra_ids = [segment.id for segment in segments[1:]]
    all_clip_ids = {item.id for lane in seq.tracks for item in lane.clips}
    allowed_existing = set(old_extra_present) | {clip_id}
    for segment_id in desired_extra_ids:
        if segment_id in all_clip_ids and segment_id not in allowed_existing:
            raise ValueError(
                f"Generated segment ID {segment_id} collides with an existing clip in the sequence"
            )
    operations = [
        RetimeSegments(
            sequence=seq.id,
            track=track.id,
            clip_id=clip_id,
            segments=tuple(segments),
            replace=tuple(old_extra_present),
            ripple=params.ripple,
        )
    ]
    base_mix_fields = baseline.mix.model_dump(mode="json")
    for index, segment in enumerate(segments):
        fields = dict(base_mix_fields)
        if len(segments) > 1:
            join = params.join_fade_frames
            if index == 0:
                fields["fade_in"] = baseline.mix.fade_in
                fields["fade_out"] = join
            elif index == len(segments) - 1:
                fields["fade_in"] = join
                fields["fade_out"] = baseline.mix.fade_out
            else:
                fields["fade_in"] = join
                fields["fade_out"] = join
        operations.append(
            Mixdown(
                sequence=seq.id,
                track=track.id,
                clip_id=segment.id,
                settings=Mix.model_validate(fields),
            )
        )
    generated = []
    for segment in segments:
        base = f"sequences/{seq.id}/tracks/{track.id}/clips/{segment.id}"
        generated.extend(ctx.own(f"{base}/{key}", None) for key in Clip.model_fields)
    affected = (
        FrameRange(
            start=baseline.span.start,
            end=baseline.span.start + target_length,
        ),
    )
    hints = []
    if grid_used:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    f"No beats or beat observations were available for clip {clip.id}; used "
                    f"a {params.fallback_beat_frames}-frame fallback beat grid for phrase "
                    "shortening. Run beat analysis for musically aligned cuts."
                ),
                commands=(
                    "analyze " + baseline.asset + " --kind beats",
                    "observe query --timeline --kind beat",
                    "inspect plan",
                ),
                fallback=True,
                details={
                    "clip": clip.id,
                    "fallback_beat_frames": params.fallback_beat_frames,
                },
            )
        )
    if tail_only:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "No removable interior phrase block fit the requested shortening; the "
                    f"tail was trimmed by {tail_trim} frames instead."
                ),
                commands=("observe query --timeline --kind beat", "inspect plan"),
                fallback=True,
                details={
                    "clip": clip.id,
                    "excess_frames": excess,
                    "tail_trim_frames": tail_trim,
                    "phrase_count": len(phrases),
                },
            )
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Listen across each new music join for a smooth phrase transition; every "
                "kept segment is an editable clip with its own source offset and join fade."
            ),
            commands=(
                "inspect listen --solo " + track.id,
                "inspect plan",
                "observe query --timeline --kind beat",
            ),
            range=affected[0],
        )
    )
    tasks = []
    if grid_used:
        tasks.append(
            TaskRequest(
                kind="analysis",
                asset=baseline.asset,
                stream="audio",
                provider="beat-grid",
                description="Detect musical beats to replace the fallback grid with phrase-aligned shortening.",
            )
        )
    fallback = bool(grid_used or tail_only)
    metadata = {
        "track": track.id,
        "clip": clip_id,
        "asset": baseline.asset,
        "clip_id": clip_id,
        "target_end_frame": target_end_abs,
        "original_length_frames": original_length,
        "target_length_frames": target_length,
        "excess_frames": excess,
        "output_length_frames": output_length,
        "removed_frames": removed_frames,
        "tail_trim_frames": tail_trim,
        "tail_only": tail_only,
        "drop_span": (
            {"start": drop_start, "end": drop_end}
            if drop_start is not None and drop_end is not None
            else None
        ),
        "tail_trim_span": (
            {"start": tail_end, "end": baseline.span.end} if tail_trim > 0 else None
        ),
        "beats": beats_in,
        "beat_count": len(beats_in),
        "beat_source": beat_source,
        "grid_used": grid_used,
        "missing_beats": missing_beats,
        "input_beats": input_beats_meta,
        "phrase_boundaries": boundaries,
        "phrases": [{"start": a, "end": b} for a, b in phrases],
        "phrase_count": len(phrases),
        "removed_phrases": removed_phrases,
        "removed_phrase_count": len(removed_phrases),
        "segments": [
            {
                "id": segment.id,
                "span": segment.span.model_dump(mode="json"),
                "source_in": str(segment.source_in),
                "rate": str(segment.rate),
                "end_rate": (None if segment.end_rate is None else str(segment.end_rate)),
            }
            for segment in segments
        ],
        "segment_ids": [segment.id for segment in segments],
        "extra_clip_ids": desired_extra_ids,
        "join_fade_frames": params.join_fade_frames,
        "ripple": params.ripple,
        "beats_per_phrase": params.beats_per_phrase,
        "fallback_beat_frames": params.fallback_beat_frames,
        "fallback": fallback,
        "fallback_reasons": sorted(set(fallback_reasons)),
        "baseline_clip": baseline.model_dump(mode="json"),
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=tuple(tasks),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
