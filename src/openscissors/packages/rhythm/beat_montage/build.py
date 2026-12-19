"""Build a beat-driven montage of editable clips from source assets."""

from fractions import Fraction

from openscissors.component_support import (
    ensure_overlay_track,
    parse_seconds,
    plan_overlay_clips,
    sanitize_id,
)
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.effects import Picture
from openscissors.model import Clip
from openscissors.timing import FrameRange


def _parse_sources(ctx, fps):
    raw = ctx.inputs.get("sources")
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    if raw is None and ctx.existing is not None:
        raw = existing_meta.get("sources")
    if raw is None:
        pairs = ctx.clips(kind="video")
        assets = []
        seen = set()
        for _track, clip in sorted(pairs, key=lambda item: item[1].span.start):
            if clip.asset not in seen:
                seen.add(clip.asset)
                assets.append(clip.asset)
        if not assets:
            raise ValueError(
                "rhythm.beat_montage requires inputs.sources asset IDs or selected video clips"
            )
        raw = assets
    if isinstance(raw, str):
        entries = [raw]
    elif isinstance(raw, list) and raw:
        entries = raw
    else:
        raise ValueError("inputs.sources must be an asset ID or a non-empty list")
    sources = []
    for index, item in enumerate(entries):
        if isinstance(item, str):
            item = {"asset": item}
        if not isinstance(item, dict):
            raise ValueError(f"inputs.sources[{index}] must be an asset ID or object")
        allowed = {"asset", "source_in", "source_in_frames", "label"}
        unknown = sorted(set(item) - allowed)
        if unknown:
            raise ValueError(f"Unknown inputs.sources[{index}] field: {unknown[0]}")
        asset_id = item.get("asset")
        if not isinstance(asset_id, str) or not asset_id:
            raise ValueError(f"inputs.sources[{index}] requires an asset ID")
        try:
            asset = ctx.project.asset(asset_id)
        except ValueError:
            raise ValueError(f"Unknown source asset: {asset_id}") from None
        if "video" not in asset.streams:
            raise ValueError(f"Source asset {asset_id} has no video stream")
        if "source_in" in item and "source_in_frames" in item:
            raise ValueError(
                f"inputs.sources[{index}] cannot set both source_in and source_in_frames"
            )
        if "source_in_frames" in item:
            frames = item["source_in_frames"]
            if isinstance(frames, bool) or not isinstance(frames, int) or frames < 0:
                raise ValueError(
                    f"inputs.sources[{index}] source_in_frames must be a non-negative integer"
                )
            start = Fraction(frames, 1) / fps
        else:
            start = parse_seconds(item.get("source_in", 0), f"inputs.sources[{index}].source_in")
            if start < 0:
                raise ValueError(f"inputs.sources[{index}].source_in must not be negative")
        if asset.kind == "media" and asset.duration is not None and start >= asset.duration:
            raise ValueError(
                f"Source {asset_id} source_in {start}s is at or past its duration {asset.duration}s"
            )
        sources.append(
            {
                "asset": asset_id,
                "source_in": start,
                "label": item.get("label"),
            }
        )
    return sources


def _parse_beats(ctx):
    for key in ("beats", "beat_frames"):
        if key not in ctx.inputs:
            continue
        raw = ctx.inputs[key]
        if not isinstance(raw, list):
            raise ValueError(f"inputs.{key} must be a list of integer timeline frames")
        beats = []
        for index, item in enumerate(raw):
            if isinstance(item, dict):
                allowed = {"at", "frame"}
                unknown = sorted(set(item) - allowed)
                if unknown:
                    raise ValueError(f"Unknown inputs.{key}[{index}] field: {unknown[0]}")
                if "at" in item and "frame" in item:
                    raise ValueError(f"inputs.{key}[{index}] cannot set both at and frame")
                value = item.get("at", item.get("frame"))
            else:
                value = item
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"inputs.{key}[{index}] must be an integer timeline frame")
            if value < 0:
                raise ValueError(f"inputs.{key}[{index}] must not be negative")
            beats.append(value)
        return sorted(set(beats)), "inputs"
    if ctx.existing is not None:
        stored = (ctx.existing.metadata or {}).get("beats")
        if isinstance(stored, list) and stored:
            return [int(item) for item in stored], "existing-instance"
    audio_tracks = [track.id for track in ctx.sequence.tracks if track.kind == "audio"]
    report = ctx.observations(("beat",), track_ids=audio_tracks)
    beats = sorted(
        {
            int(row["start"])
            for row in report["occurrences"]
            if row.get("start") is not None
        }
    )
    return beats, "observations"


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    beats, beat_source = _parse_beats(ctx)
    if ctx.window is not None:
        beats = [
            frame
            for frame in beats
            if ctx.window.start <= frame < ctx.window.end
        ]
    if len(beats) < 2:
        assets = sorted(
            {
                clip.asset
                for track in seq.tracks
                if track.kind == "audio"
                for clip in track.clips
                if clip.enabled and ctx.project.asset(clip.asset).kind == "media"
            }
        )
        tasks = tuple(
            TaskRequest(
                kind="analysis",
                asset=asset,
                stream="audio",
                provider="beat-grid",
                description="Detect beats for a beat-cut montage.",
            )
            for asset in assets
        )
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    "Fewer than two beat positions were available inside the selection; no "
                    "montage clips were created. Import or analyze beats, or provide inputs.beats."
                ),
                commands=("observe query --timeline --kind beat", "analyze --kind beats"),
                fallback=True,
                details={"beat_count": len(beats)},
            ),
        )
        return Proposal(
            operations=(),
            generated=(),
            tasks=tasks,
            affected=(),
            hints=hints,
            metadata={
                "beats": beats,
                "beat_count": len(beats),
                "beat_source": beat_source,
                "shot_count": 0,
                "intervals": [],
                "clip_ids": [],
                "assets": [],
                "track": None,
                "fallback": True,
                "missing_beats": True,
            },
        )
    start_index = params.start_beat_index
    if start_index >= len(beats):
        raise ValueError(
            f"start_beat_index {start_index} is outside the beat list of length {len(beats)}"
        )
    sources = _parse_sources(ctx, fps)
    intervals = []
    cursor_index = start_index
    while cursor_index + params.beats_per_shot < len(beats):
        start = beats[cursor_index]
        end = beats[cursor_index + params.beats_per_shot]
        if end - start >= params.min_shot_frames:
            intervals.append((start, end))
            if params.max_shots and len(intervals) >= params.max_shots:
                break
        cursor_index += params.beats_per_shot
    if not intervals:
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    "No complete beat interval met min_shot_frames; lower min_shot_frames or "
                    "choose another start_beat_index."
                ),
                commands=("query timeline", "observe query --timeline --kind beat"),
                fallback=True,
                details={"beats": beats, "beats_per_shot": params.beats_per_shot},
            ),
        )
        return Proposal(
            operations=(),
            generated=(),
            tasks=(),
            affected=(),
            hints=hints,
            metadata={
                "beats": beats,
                "beat_count": len(beats),
                "beat_source": beat_source,
                "shot_count": 0,
                "intervals": [],
                "clip_ids": [],
                "assets": [],
                "track": None,
                "fallback": True,
                "missing_beats": False,
            },
        )
    cursors = [source["source_in"] for source in sources]
    clips = []
    used_assets = []
    used_ids: set[str] = {
        clip.id
        for track in seq.tracks
        for clip in track.clips
        if clip.id not in set(existing_meta.get("clip_ids") or [])
    }
    stem = sanitize_id(ctx.instance_id, "montage")
    for shot_index, (start, end) in enumerate(intervals):
        source_index = shot_index % len(sources)
        source = sources[source_index]
        asset = ctx.project.asset(source["asset"])
        length = end - start
        needed = Fraction(length, 1) / fps
        cursor = cursors[source_index]
        if asset.kind == "media" and asset.duration is not None:
            if asset.duration < needed:
                raise ValueError(
                    f"Source asset {asset.id} duration {asset.duration}s is shorter than "
                    f"the beat interval {start}-{end} ({float(needed):.3f}s); retime or choose another source"
                )
            if cursor + needed > asset.duration:
                cursor = source["source_in"]
                if cursor + needed > asset.duration:
                    cursor = Fraction(0)
            cursors[source_index] = cursor + needed
        else:
            cursors[source_index] = cursor + needed
        base_id = f"{stem}-shot-{shot_index + 1}"
        clip_id = base_id
        suffix = 2
        while clip_id in used_ids:
            clip_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(clip_id)
        clips.append(
            Clip(
                id=clip_id,
                asset=asset.id,
                span=FrameRange(start=start, end=end),
                source_in=cursor,
                rate=Fraction(1),
                picture=Picture(fit="cover"),
            )
        )
        used_assets.append(asset.id)
    stored_track = existing_meta.get("track") if isinstance(existing_meta.get("track"), str) else None
    track_id, track_created, track_ops, track_owned = ensure_overlay_track(
        ctx,
        existing_track=stored_track,
        existing_track_created=bool(existing_meta.get("track_created", False)),
        role_names=("montage", "target", "overlay"),
        default_track="Montage",
    )
    old_clip_ids = existing_meta.get("clip_ids") if isinstance(existing_meta.get("clip_ids"), list) else []
    clip_ops, clip_owned = plan_overlay_clips(
        ctx,
        track_id,
        clips,
        old_clip_ids=[str(item) for item in old_clip_ids],
    )
    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Play the montage against the music and inspect each beat cut; clips are "
                "ordinary editable timeline clips on the montage track."
            ),
            commands=("inspect sheet", "inspect plan", "inspect listen"),
            range=FrameRange(start=clips[0].span.start, end=clips[-1].span.end),
        )
    ]
    metadata = {
        "beats": beats,
        "beat_count": len(beats),
        "beat_source": beat_source,
        "shot_count": len(clips),
        "intervals": [[start, end] for start, end in intervals],
        "clip_ids": [clip.id for clip in clips],
        "assets": used_assets,
        "sources": [
            {
                "asset": source["asset"],
                "source_in": str(source["source_in"]),
                "label": source["label"],
            }
            for source in sources
        ],
        "track": track_id,
        "track_created": track_created,
        "beats_per_shot": params.beats_per_shot,
        "fallback": False,
        "missing_beats": False,
    }
    return Proposal(
        operations=tuple(track_ops + clip_ops),
        generated=tuple(track_owned + clip_owned),
        tasks=(),
        affected=tuple(clip.span for clip in clips),
        hints=tuple(hints),
        metadata=metadata,
    )
