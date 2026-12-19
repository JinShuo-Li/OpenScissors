"""Place editable room-tone clips into free gaps between dialogue clips."""

from fractions import Fraction

import numpy as np

from openscissors.component_support import (
    decode_asset_audio,
    rms_db,
    sanitize_id,
    window_overlap,
)
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Place, Remove
from openscissors.sound import Mix
from openscissors.timing import FrameRange


def _quietest_start(samples: np.ndarray, rate: int, needed_seconds: Fraction) -> tuple[int, float]:
    window = max(1, round(float(needed_seconds) * rate))
    if len(samples) <= window:
        return 0, rms_db(samples)
    squared = samples.astype(np.float64) ** 2
    cumulative = np.concatenate([[0.0], np.cumsum(squared)])
    sums = cumulative[window:] - cumulative[:-window]
    index = int(np.argmin(sums))
    rms = float(np.sqrt(sums[index] / window))
    db = -120.0 if rms <= 1e-9 else 20.0 * np.log10(rms)
    return index, db


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    project = ctx.project
    tracks = [track for track in ctx.tracks() if track.kind == "audio"]
    if not tracks:
        raise ValueError("dialogue.room_tone_bridge requires a selected audio track")
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    explicit_tone = "room_tone" in ctx.inputs or "tone" in ctx.inputs
    tone_id = ctx.inputs.get("room_tone")
    if tone_id is None:
        tone_id = ctx.inputs.get("tone")
    if tone_id is None and not explicit_tone:
        stored_tone = existing_meta.get("room_tone_input")
        if isinstance(stored_tone, str):
            tone_id = stored_tone
    if tone_id is not None and not isinstance(tone_id, str):
        raise ValueError("inputs.room_tone must be an audio asset ID string")
    tone_asset = None
    if tone_id is not None:
        try:
            tone_asset = project.asset(tone_id)
        except ValueError:
            raise ValueError(f"Unknown room-tone asset: {tone_id}") from None
        if "audio" not in tone_asset.streams:
            raise ValueError(f"Room-tone asset {tone_id} has no audio stream")
    operations = []
    generated = []
    old_removals = []
    old_tone_ids = set()
    if ctx.existing is not None:
        raw_old = existing_meta.get("clip_ids")
        if isinstance(raw_old, list):
            old_tone_ids.update(str(item) for item in raw_old if isinstance(item, str))
    affected = []
    hints = []
    tasks = []
    filled = []
    skipped = 0
    used_ids: set[str] = {
        clip.id
        for track in seq.tracks
        for clip in track.clips
        if clip.id not in old_tone_ids
    }
    tone_sources: set[str] = set()
    fallback_modes: set[str] = set()
    for track in tracks:
        if track.locked:
            skipped += 1
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=f"Skipped locked audio track {track.id}.",
                    commands=("inspect plan",),
                    fallback=True,
                    details={"track": track.id},
                )
            )
            continue
        for clip in track.clips:
            if clip.id in old_tone_ids:
                old_removals.append(
                    Remove(sequence=seq.id, track=track.id, clip_id=clip.id)
                )
        clips = sorted(
            (clip for clip in track.clips if clip.id not in old_tone_ids),
            key=lambda clip: clip.span.start,
        )
        gaps = []
        for left, right in zip(clips, clips[1:], strict=False):
            if left.span.end < right.span.start:
                gap = FrameRange(start=left.span.end, end=right.span.start)
                if gap.length >= params.min_gap_frames:
                    gaps.append((left, right, gap))
        if ctx.window is not None:
            gaps = [
                item
                for item in gaps
                if item[2].end > ctx.window.start and item[2].start < ctx.window.end
            ]
        for left, right, raw_gap in gaps:
            gap = raw_gap
            if ctx.window is not None:
                overlap = window_overlap(raw_gap, ctx.window)
                if overlap is None:
                    continue
                gap = overlap
            blocked = None
            for protection in seq.protected:
                if protection.tracks and track.id not in protection.tracks:
                    continue
                if protection.span.intersect(gap):
                    blocked = protection.id
                    break
            if blocked:
                skipped += 1
                hints.append(
                    InspectionHint(
                        kind="fallback",
                        reason=f"Skipped gap {gap.start}-{gap.end} on {track.id}: protected range {blocked}.",
                        commands=("inspect plan",),
                        fallback=True,
                        details={"track": track.id, "protected": blocked},
                    )
                )
                continue
            gap_seconds = Fraction(gap.length, 1) / fps
            asset = tone_asset
            source_mode = "provided"
            source_in = Fraction(0)
            rate = Fraction(1)
            source_rms = None
            if asset is None:
                # Prefer the outgoing clip's asset, then the incoming clip's asset.
                candidates = [left.asset, right.asset]
                source_clip = left
                asset = None
                for candidate_id in candidates:
                    candidate = project.asset(candidate_id)
                    if candidate.kind != "media" or "audio" not in candidate.streams:
                        continue
                    try:
                        samples = decode_asset_audio(ctx, candidate)
                    except ValueError:
                        continue
                    asset = candidate
                    source_clip = left if candidate_id == left.asset else right
                    break
                if asset is None:
                    skipped += 1
                    hints.append(
                        InspectionHint(
                            kind="fallback",
                            reason=(
                                f"No decodable media audio asset is available for gap "
                                f"{gap.start}-{gap.end} on {track.id}; provide inputs.room_tone."
                            ),
                            commands=("query library",),
                            fallback=True,
                            details={"track": track.id, "gap": [gap.start, gap.end]},
                        )
                    )
                    continue
                source_mode = "quietest_source"
                samples = decode_asset_audio(ctx, asset)
                duration_seconds = asset.duration or Fraction(len(samples), 16000)
                if duration_seconds > gap_seconds:
                    start_sample, quiet_db = _quietest_start(samples, 16000, gap_seconds)
                    source_in = Fraction(start_sample, 16000)
                    source_rms = round(quiet_db, 3)
                    # Keep the clip within the asset's available source range.
                    if source_in + gap_seconds > duration_seconds:
                        source_in = max(Fraction(0), duration_seconds - gap_seconds)
                else:
                    # Stretch short room tone smoothly across the gap.
                    rate = duration_seconds * fps / gap.length
                    source_rms = round(rms_db(samples), 3)
                _ = source_clip
            else:
                duration = asset.duration
                if duration is not None and duration < gap_seconds:
                    rate = duration * fps / gap.length
                elif duration is not None and duration <= 0:
                    raise ValueError(f"Room-tone asset {asset.id} has no usable duration")
            base_id = sanitize_id(f"{ctx.instance_id}-tone-{gap.start}", "tone")
            clip_id = base_id
            suffix = 2
            while clip_id in used_ids:
                clip_id = f"{base_id}-{suffix}"
                suffix += 1
            used_ids.add(clip_id)
            fade = min(params.fade_frames, max(0, gap.length // 2))
            mix = Mix(gain_db=params.level_db, fade_in=fade, fade_out=fade)
            from openscissors.model import Clip

            clip = Clip(
                id=clip_id,
                asset=asset.id,
                span=gap,
                source_in=source_in,
                rate=rate,
                mix=mix,
            )
            operations.append(
                Place(sequence=seq.id, track=track.id, clip=clip)
            )
            prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip_id}"
            generated.extend(
                ctx.own(f"{prefix}/{key}", None)
                for key in Clip.model_fields
            )
            affected.append(gap)
            tone_sources.add(asset.id)
            fallback_modes.add(source_mode)
            filled.append(
                {
                    "track": track.id,
                    "clip": clip_id,
                    "asset": asset.id,
                    "span": gap.model_dump(mode="json"),
                    "source_in": str(source_in),
                    "rate": str(rate),
                    "source_mode": source_mode,
                    "source_rms_db": source_rms,
                    "fade_frames": fade,
                    "gain_db": params.level_db,
                }
            )
    if tone_asset is None and not filled:
        if any(track.kind == "audio" for track in tracks):
            assets = sorted(
                {
                    clip.asset
                    for track in tracks
                    for clip in track.clips
                    if clip.enabled
                }
            )
            if assets:
                tasks.append(
                    TaskRequest(
                        kind="analysis",
                        asset=assets[0],
                        stream="audio",
                        provider="audio-decode",
                        description="Locate quiet room-tone source windows for gap bridging.",
                    )
                )
    if filled:
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Listen across filled gaps for a natural room-tone bed and smooth fades. "
                    "Each tone is an ordinary editable clip with its own gain, source and fades."
                ),
                commands=("inspect listen", "inspect plan"),
                range=FrameRange(
                    start=min(span.start for span in affected),
                    end=max(span.end for span in affected),
                ),
            )
        )
    elif not hints:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "No free gaps between adjacent clips matched min_gap_frames inside the "
                    "selection; cut clips with Remove (no ripple) or adjust the range."
                ),
                commands=("query timeline", "inspect plan"),
                details={"min_gap_frames": params.min_gap_frames},
            )
        )
    metadata = {
        "gap_count": len(filled),
        "filled_gaps": len(filled),
        "clip_count": len(filled),
        "skipped": skipped,
        "gaps": filled,
        "clip_ids": [item["clip"] for item in filled],
        "tone_assets": sorted(tone_sources),
        "tone_source": "provided" if tone_asset is not None else ("quietest_source" if filled else None),
        "source_modes": sorted(fallback_modes),
        "fallback": bool(tone_asset is None and filled),
        "level_db": params.level_db,
        "fade_frames": params.fade_frames,
        "room_tone_input": tone_id,
    }
    return Proposal(
        operations=tuple(old_removals + operations),
        generated=tuple(generated),
        tasks=tuple(tasks),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
