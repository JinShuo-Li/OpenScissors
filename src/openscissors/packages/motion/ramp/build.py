"""Fit beat-knot speed curves and emit ordinary editable retime segments."""

from fractions import Fraction

from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import RetimeSegment, RetimeSegments
from openscissors.model import Clip
from openscissors.observations import is_stale
from openscissors.timing import FrameRange


def _round_fraction(value: Fraction) -> int:
    if value >= 0:
        return (value.numerator * 2 + value.denominator) // (2 * value.denominator)
    return -((-value).numerator * 2 + value.denominator) // (2 * value.denominator)


def _fraction_from_number(value: float) -> Fraction:
    return Fraction(str(value))


def _duration(project, clip):
    if clip.nested:
        child = project.sequence(clip.asset)
        return Fraction(child.duration_frames) / child.fps
    asset = project.asset(clip.asset)
    if asset.kind != "media" or asset.duration is None:
        return None
    return asset.duration


def _rate_at(knots, u: Fraction) -> Fraction:
    if u <= knots[0][0]:
        return knots[0][1]
    for (u0, r0), (u1, r1) in zip(knots, knots[1:], strict=False):
        if u <= u1:
            if u1 == u0:
                return r1
            t = (u - u0) / (u1 - u0)
            return r0 + (r1 - r0) * t
    return knots[-1][1]


def _average_rate(knots) -> Fraction:
    total = Fraction(0)
    for (u0, r0), (u1, r1) in zip(knots, knots[1:], strict=False):
        total += (u1 - u0) * (r0 + r1) / 2
    return total


def _beat_frames(ctx, clip):
    project = ctx.project
    fps = ctx.sequence.fps
    first = clip.map_time(clip.span.start, fps)
    last = clip.map_time(clip.span.end, fps)
    low, high = sorted((first, last))
    frames = set()
    sources = []
    for observation in project.observations:
        if observation.kind != "beat" or observation.asset != clip.asset:
            continue
        if is_stale(project, observation):
            continue
        moment = observation.start
        if not low <= moment < high:
            continue
        frame = clip.timeline_frame(moment, fps)
        frame = max(clip.span.start, min(clip.span.end - 1, frame))
        if clip.span.start < frame < clip.span.end:
            frames.add(frame)
            sources.append(observation.id)
    return sorted(frames), sources


def _choose_rates_and_beats(ctx, clip):
    params = ctx.params
    if ctx.edit.speech_seconds:
        raise ValueError("motion.ramp accepts beat observations, not speech_seconds")
    beats, sources = _beat_frames(ctx, clip)
    explicit = [_fraction_from_number(value) for value in params.rates]
    missing = False
    selected_frames = []
    selected_rates = []
    if params.beat_indices:
        for index in params.beat_indices:
            if not 0 <= index < len(beats):
                raise ValueError(
                    f"Beat index {index} out of range for {len(beats)} beat anchors"
                )
            selected_frames.append(beats[index])
        if explicit:
            if len(explicit) != len(selected_frames):
                raise ValueError("rates must match beat_indices length")
            selected_rates = explicit
        else:
            selected_rates = [_fraction_from_number(params.slow_rate)] * len(selected_frames)
    elif beats:
        count = len(explicit) if explicit else min(len(beats), params.max_knots)
        if explicit and count > len(beats):
            raise ValueError(
                f"Found {len(beats)} beat anchors but {count} rates were requested"
            )
        if count == 1:
            indices = [len(beats) // 2]
        else:
            indices = [
                round(position * (len(beats) - 1) / (count - 1))
                for position in range(count)
            ]
        unique_indices = []
        for index in indices:
            if index not in unique_indices:
                unique_indices.append(index)
        selected_frames = [beats[index] for index in unique_indices]
        if explicit:
            selected_rates = [
                explicit[min(index, len(explicit) - 1)]
                for index in range(len(selected_frames))
            ]
        else:
            selected_rates = [_fraction_from_number(params.slow_rate)] * len(selected_frames)
    else:
        missing = True
        count = len(explicit) if explicit else 1
        fractions = [
            Fraction(index + 1, count + 1) for index in range(count)
        ]
        selected_rates = explicit or [_fraction_from_number(params.slow_rate)] * count
        selected_frames = [
            clip.span.start + _round_fraction(value * clip.span.length)
            for value in fractions
        ]
    return selected_frames, selected_rates, missing, {"occurrences": []}, sources, beats

def _curve_layout(length, knots):
    u_frames = {0, length}
    for u, _ in knots:
        frame = min(length, max(0, _round_fraction(u * length)))
        u_frames.add(frame)
    frames = sorted(u_frames)
    merged_frames = [frames[0]]
    for frame in frames[1:]:
        if frame > merged_frames[-1]:
            merged_frames.append(frame)
    layout = []
    for left, right in zip(merged_frames, merged_frames[1:], strict=False):
        r0 = _rate_at(knots, Fraction(left, length))
        r1 = _rate_at(knots, Fraction(right, length))
        layout.append((left, right, r0, r1))
    return layout


def _discrete_average(layout, length):
    total = sum(
        Fraction(right - left) * (r0 + r1) / 2
        for left, right, r0, r1 in layout
    )
    return total / Fraction(length)


def _segments_for_curve(start_frame, source_start, layout, scale, fps):
    segments = []
    cursor_source = source_start
    for left, right, unscaled0, unscaled1 in layout:
        r0 = unscaled0 * scale
        r1 = unscaled1 * scale
        delta = Fraction(right - left) * (r0 + r1) / (2 * fps)
        segments.append(
            {
                "span": FrameRange(start=start_frame + left, end=start_frame + right),
                "source_in": cursor_source,
                "rate": r0,
                "end_rate": r1,
                "source_out": cursor_source + delta,
            }
        )
        cursor_source += delta
    return segments, cursor_source


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    existing = ctx.existing
    metadata = existing.metadata if existing is not None else {}
    baseline_raw = metadata.get("baseline_clip") if existing is not None else None
    old_segment_ids = list(metadata.get("segment_ids") or []) if existing is not None else []
    if old_segment_ids and "track" in metadata:
        track_id = metadata["track"]
        track = ctx.track(track_id)
        clip_id = metadata.get("clip_id") or old_segment_ids[0]
        current = next((clip for clip in track.clips if clip.id == clip_id), None)
        if current is None:
            raise ValueError(
                "The clip referenced by this motion.ramp instance no longer exists; detach it first"
            )
    else:
        pairs = ctx.clips(kind="video")
        if len(pairs) != 1:
            raise ValueError("motion.ramp requires exactly one selected video clip")
        track, current = pairs[0]
        track_id = track.id
        clip_id = current.id
    if baseline_raw is not None:
        baseline = Clip.model_validate(baseline_raw)
    else:
        baseline = current
    if params.beat_indices and old_segment_ids and params.rates == ():
        pass
    selected_frames, selected_rates, missing, beat_report, beat_sources, all_beats = (
        _choose_rates_and_beats(ctx, baseline)
    )

    old_len = baseline.span.length
    old_source_start = baseline.source_in
    old_source_end = baseline.map_time(baseline.span.end, fps)
    if old_source_end <= old_source_start or baseline.rate <= 0 or (
        baseline.end_rate is not None and baseline.end_rate <= 0
    ):
        raise ValueError("motion.ramp requires forward playback in the selected clip")
    old_source_seconds = old_source_end - old_source_start

    knots = []
    if selected_frames:
        if selected_frames[0] > baseline.span.start:
            knots.append((Fraction(0), _fraction_from_number(params.edge_rate)))
        for frame, rate in zip(selected_frames, selected_rates, strict=True):
            u = Fraction(frame - baseline.span.start, old_len)
            if u <= 0:
                if knots and knots[-1][0] == 0:
                    knots[-1] = (Fraction(0), rate)
                    continue
            if u >= 1:
                continue
            if knots and knots[-1][0] == u:
                knots[-1] = (u, rate)
            else:
                knots.append((u, rate))
        if knots and knots[-1][0] == Fraction(0) and len(knots) == 1:
            knots.append((Fraction(1), _fraction_from_number(params.edge_rate)))
        elif not knots or knots[-1][0] < 1:
            knots.append((Fraction(1), _fraction_from_number(params.edge_rate)))
    else:
        knots = [
            (Fraction(0), _fraction_from_number(params.edge_rate)),
            (Fraction(1), _fraction_from_number(params.edge_rate)),
        ]
    knots = sorted(knots)
    if len(knots) == 1:
        knots = [knots[0], (Fraction(1), knots[0][1])]
    if knots[0][0] > 0:
        knots.insert(0, (Fraction(0), knots[0][1]))
    if knots[-1][0] < 1:
        knots.append((Fraction(1), knots[-1][1]))
    avg = _average_rate(knots)
    if avg <= 0:
        raise ValueError("motion.ramp speed curve must stay positive")
    fit_hint = False
    duration = _duration(ctx.project, baseline)
    if params.mode == "source_extent":
        length_value = old_source_seconds * fps / avg
        length = max(1, _round_fraction(length_value))
        target_source_seconds = old_source_seconds
    else:
        length = params.target_frames or old_len
        target_source_seconds = Fraction(length) * avg / fps
        if duration is not None:
            max_source = duration - old_source_start
            if max_source <= 0:
                raise ValueError("No source remains after the clip in point for a speed ramp")
            if target_source_seconds > max_source:
                target_source_seconds = max_source
                fit_hint = True
    layout = _curve_layout(length, knots)
    disc_avg = _discrete_average(layout, length)
    total_unscaled_source = Fraction(length) * disc_avg / fps
    scale = target_source_seconds / total_unscaled_source
    knots = [(u, rate * scale) for u, rate in knots]
    target_start = baseline.span.start
    target_end = target_start + length
    # Validate layout before emitting a replacement.
    old_segment_clips = [
        clip for clip in track.clips if clip.id in set(old_segment_ids)
    ] if old_segment_ids else [current]
    old_chain_end = max(clip.span.end for clip in old_segment_clips)
    other_clips = [clip for clip in track.clips if clip.id not in set(old_segment_ids or [current.id])]
    if not params.ripple and target_end > old_chain_end:
        nearest = min((clip.span.start for clip in other_clips if clip.span.start >= old_chain_end), default=None)
        if nearest is not None and target_end > nearest:
            raise ValueError(
                "Ramp would overlap the next clip; enable ripple or choose output_length mode"
            )

    raw_segments, final_source_end = _segments_for_curve(
        target_start, old_source_start, layout, scale, fps
    )
    expected_source_end = old_source_start + target_source_seconds
    if final_source_end != expected_source_end:
        raise ValueError("Internal ramp integration mismatch")
    used = {
        clip.id
        for item in seq.tracks
        for clip in item.clips
        if clip.id not in set(old_segment_ids) and clip.id != clip_id
    }
    segment_specs = []
    for index, item in enumerate(raw_segments):
        if index == 0:
            name = clip_id
        else:
            base = f"{clip_id}.ramp.{index}"
            candidate = base
            suffix = 2
            while candidate in used:
                candidate = f"{base}.{suffix}"
                suffix += 1
            name = candidate
        used.add(name)
        segment_specs.append(
            RetimeSegment(
                id=name,
                span=item['span'],
                source_in=item['source_in'],
                rate=item['rate'],
                end_rate=None if item['rate'] == item['end_rate'] else item['end_rate'],
            )
        )
    replace_ids = tuple(old_segment_ids[1:]) if old_segment_ids else ()
    operation = RetimeSegments(
        sequence=seq.id,
        track=track.id,
        clip_id=clip_id,
        segments=tuple(segment_specs),
        replace=replace_ids,
        ripple=params.ripple,
    )
    generated = []
    for spec in segment_specs:
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{spec.id}"
        generated.extend(
            [
                ctx.own(prefix + "/span", spec.span.model_dump(mode="json")),
                ctx.own(prefix + "/source_in", str(spec.source_in)),
                ctx.own(prefix + "/rate", str(spec.rate)),
                ctx.own(
                    prefix + "/end_rate",
                    None if spec.end_rate is None else str(spec.end_rate),
                ),
            ]
        )
    # If ripple shifts following clips, own their spans so delete restores layout.
    if params.ripple:
        delta = target_end - old_chain_end
        if delta:
            for other in other_clips:
                if other.span.start >= old_chain_end:
                    shifted = FrameRange(
                        start=other.span.start + delta,
                        end=other.span.end + delta,
                    )
                    prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{other.id}"
                    generated.append(ctx.own(prefix + "/span", shifted.model_dump(mode="json")))

    hints = []
    tasks = []
    if missing:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason="No beat observations were available; knots were spaced evenly across the clip.",
                commands=("observe query --timeline --kind beat",),
                fallback=True,
                details={"beats_found": 0, "knots": len(selected_frames)},
            )
        )
        if baseline.asset:
            tasks.append(
                TaskRequest(
                    kind="analysis",
                    asset=baseline.asset,
                    stream="audio",
                    provider="beat-grid",
                    description="Detect beat anchors for the motion ramp.",
                )
            )
    if fit_hint:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "Requested speed curve exceeded available source extent; all rates were "
                    "scaled uniformly to fit the remaining clip source."
                ),
                commands=("query handles",),
                fallback=True,
                details={"rate_scale": str(scale)},
            )
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Plot source-time against output frame around each knot and inspect velocity "
                "near beat anchors; audio uses pitch-preserving atempo segments."
            ),
            commands=("inspect plan", "inspect sheet"),
            range=FrameRange(start=target_start, end=target_end),
            details={
                "knots": [
                    {"frame": target_start + _round_fraction(u * length), "rate": str(rate)}
                    for u, rate in knots
                ],
                "mode": params.mode,
                "length_delta": length - old_len,
            },
        )
    )
    metadata_out = {
        "track": track.id,
        "clip_id": baseline.id,
        "segment_ids": [spec.id for spec in segment_specs],
        "baseline_clip": baseline.model_dump(mode="json"),
        "mode": params.mode,
        "source_extent_seconds": str(target_source_seconds),
        "output_frames": length,
        "segment_count": len(segment_specs),
        "segments_are_editable_clips": True,
        "pitch_preserving": True,
        "rate_scale": str(scale),
        "knots": [
            {
                "frame": target_start + _round_fraction(u * length),
                "rate": str(rate),
            }
            for u, rate in knots
        ],
        "beat_frames": selected_frames,
        "all_beat_frames": all_beats,
        "beats_missing": missing,
        "audio_pitch_preserving": True,
        "sources": beat_sources[:64],
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=tuple(tasks),
        affected=(FrameRange(start=target_start, end=target_end),),
        hints=tuple(hints),
        metadata=metadata_out,
    )
