"""Cover cuts with a sweeping editable foreground overlay clip on an owned track."""

from fractions import Fraction

from openscissors.component_support import (
    asset_register_ops,
    ensure_overlay_track,
    plan_overlay_clips,
    sanitize_id,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.effects import Card, Key, Picture
from openscissors.model import Asset, Clip
from openscissors.timing import FrameRange


def _discover_cuts(ctx, tracks):
    selected_pairs = ctx.clips(kind="video", tracks=tracks)
    cuts = []
    if ctx.selection.clips:
        seen = set()
        for track, clip in selected_pairs:
            clips = list(track.clips)
            index = next(i for i, item in enumerate(clips) if item.id == clip.id)
            incoming = None
            if index > 0 and clips[index - 1].span.end == clip.span.start:
                incoming = clip
            elif index + 1 < len(clips) and clip.span.end == clips[index + 1].span.start:
                incoming = clips[index + 1]
            else:
                raise ValueError(f"Selected clip {clip.id} has no adjacent cut")
            key = (track.id, incoming.id)
            if key in seen:
                continue
            seen.add(key)
            incoming_index = next(
                i for i, item in enumerate(clips) if item.id == incoming.id
            )
            cuts.append((track, clips[incoming_index - 1], incoming))
    else:
        for track in tracks:
            clips = list(track.clips)
            for prev, incoming in zip(clips, clips[1:], strict=False):
                if prev.span.end != incoming.span.start:
                    continue
                cut = incoming.span.start
                if ctx.window is not None and not (ctx.window.start < cut < ctx.window.end):
                    continue
                cuts.append((track, prev, incoming))
    cuts.sort(key=lambda item: (item[2].span.start, item[0].id, item[2].id))
    return cuts


def _sweep_keys(clip_start, clip_end, hold_start, hold_end, lead, ease):
    length = clip_end - clip_start
    local_hold_start = hold_start - clip_start
    local_hold_end = hold_end - clip_start
    last_hold_index = local_hold_end - 1
    points = []
    if lead > 0:
        points.append((0, -0.5, ease))
        if last_hold_index > local_hold_start:
            points.append((local_hold_start, 0.5, "linear"))
            points.append((last_hold_index, 0.5, ease))
        else:
            points.append((local_hold_start, 0.5, ease))
    else:
        if last_hold_index > 0:
            points.append((0, 0.5, "linear"))
            points.append((last_hold_index, 0.5, ease))
        else:
            points.append((0, 0.5, ease))
    final_index = length - 1
    if final_index > points[-1][0]:
        points.append((final_index, 1.5, "linear"))
    keys = tuple(
        Key(channel="x", frame=frame, value=value, ease=key_ease)
        for frame, value, key_ease in points
    )
    return Picture(
        x=points[0][1],
        y=0.5,
        scale=1.0,
        fit="cover",
        keys=keys,
    )


def _resolve_foreground(ctx, project, existing_meta):
    explicit_present = False
    explicit_clear = False
    provided_ref = None
    for key in ("foreground", "foreground_asset"):
        if key not in ctx.inputs:
            continue
        explicit_present = True
        raw = ctx.inputs[key]
        if raw is None:
            explicit_clear = True
            continue
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"inputs.{key} must be an asset ID string")
        provided_ref = raw.strip()
    if provided_ref is not None:
        try:
            asset = project.asset(provided_ref)
        except ValueError:
            raise ValueError(f"Unknown foreground asset: {provided_ref}") from None
        if "video" not in asset.streams:
            raise ValueError(f"Foreground asset {provided_ref} has no video stream")
        return asset, "provided"
    if (
        not explicit_present
        and ctx.existing is not None
        and existing_meta.get("foreground_source") == "provided"
    ):
        stored = existing_meta.get("foreground_asset")
        if not isinstance(stored, str):
            raise ValueError("Stored foreground asset is missing; supply inputs.foreground")
        try:
            asset = project.asset(stored)
        except ValueError:
            raise ValueError(f"Unknown foreground asset: {stored}") from None
        if "video" not in asset.streams:
            raise ValueError(f"Foreground asset {stored} has no video stream")
        return asset, "provided"
    stored_id = None
    if existing_meta.get("foreground_source") == "generated":
        raw_id = existing_meta.get("foreground_asset")
        if isinstance(raw_id, str) and raw_id:
            stored_id = raw_id
    asset_id = stored_id or sanitize_id(f"{ctx.instance_id}-occluder", "occluder")
    asset = Asset(
        id=asset_id,
        kind="card",
        card=Card(
            box=(0.0, 0.0, 1.0, 1.0),
            radius=0.0,
            fill=ctx.params.color,
            padding=0.0,
        ),
    )
    _ = explicit_clear
    return asset, "generated"


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    project = ctx.project
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    fg_asset, fg_source = _resolve_foreground(ctx, project, existing_meta)
    stored_track = existing_meta.get("track") if isinstance(existing_meta.get("track"), str) else None
    track_id, track_created, track_ops, track_owned = ensure_overlay_track(
        ctx,
        existing_track=stored_track,
        existing_track_created=bool(existing_meta.get("track_created", False)),
        role_names=("occluder", "overlay", "occlusion"),
        default_track="Occlusion",
    )
    source_tracks = [
        track
        for track in ctx.tracks()
        if track.kind == "video" and track.id != track_id
    ]
    if not source_tracks:
        raise ValueError(
            "transitions.foreground_occlusion requires at least one selected source video track"
        )
    cuts = _discover_cuts(ctx, source_tracks)
    old_clip_ids: set[str] = set()
    if ctx.existing is not None:
        raw_old = existing_meta.get("clip_ids")
        if isinstance(raw_old, list):
            old_clip_ids.update(str(item) for item in raw_old if isinstance(item, str))
        for owned in ctx.existing.fields:
            tokens = owned.path.split("/")
            if (
                len(tokens) >= 6
                and tokens[0] == "sequences"
                and tokens[1] == seq.id
                and tokens[2] == "tracks"
                and tokens[3] == track_id
                and tokens[4] == "clips"
            ):
                old_clip_ids.add(tokens[5])
    reserved_ids = {
        clip.id
        for track in seq.tracks
        for clip in track.clips
        if clip.id not in old_clip_ids
    }
    overlay_track = next((track for track in seq.tracks if track.id == track_id), None)
    remaining_overlay = (
        []
        if overlay_track is None
        else [clip for clip in overlay_track.clips if clip.id not in old_clip_ids]
    )
    accepted_windows = []
    accepted_clips = []
    cut_records = []
    hints = []
    affected = []
    adjusted_any = False
    used_ids: set[str] = set()
    stem = sanitize_id(ctx.instance_id, "occlusion")
    timeline_end = seq.duration_frames

    for track, outgoing, incoming in cuts:
        cut = incoming.span.start
        hold_start = max(0, cut - params.hold_frames // 2)
        hold_end_raw = hold_start + params.hold_frames
        lead = min(params.lead_frames, hold_start)
        clip_start = hold_start - lead
        raw_end = hold_end_raw + params.tail_frames
        clip_end = min(raw_end, timeline_end)
        if clip_end <= clip_start:
            clip_end = clip_start + 1
        hold_end = min(hold_end_raw, clip_end)
        if hold_end <= hold_start:
            hold_end = min(clip_start + 1, clip_end)
        window = FrameRange(start=clip_start, end=clip_end)
        lead_truncated = lead < params.lead_frames
        applied_tail = max(0, clip_end - hold_end)
        tail_truncated = clip_end < raw_end
        record = {
            "track": track.id,
            "outgoing": outgoing.id,
            "incoming": incoming.id,
            "cut": cut,
            "window": None,
            "clip": None,
            "applied": False,
            "adjusted": False,
            "fallback_reason": None,
        }
        blocked = None
        for protection in seq.protected:
            if (
                protection.tracks
                and track.id not in protection.tracks
                and track_id not in protection.tracks
            ):
                continue
            if protection.span.intersect(window) is not None:
                blocked = protection.id
                break
        if blocked is not None:
            record["fallback_reason"] = "protected"
            cut_records.append(record)
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Skipped occlusion at cut {cut} on {track.id}: protected range {blocked} "
                        "overlaps the sweep window."
                    ),
                    commands=("inspect plan",),
                    fallback=True,
                    details={"cut": cut, "track": track.id, "protected": blocked},
                )
            )
            continue
        if any(
            window.start < end and start < window.end
            for start, end in accepted_windows
        ):
            record["fallback_reason"] = "overlap"
            cut_records.append(record)
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Skipped occlusion at cut {cut} on {track.id}: its sweep window overlaps "
                        "an earlier occlusion sweep on the shared overlay track; increase hold/tail "
                        "spacing or select a subset of cuts."
                    ),
                    commands=("inspect plan", "query timeline"),
                    fallback=True,
                    details={"cut": cut, "track": track.id, "window": window.model_dump(mode="json")},
                )
            )
            continue
        occupied = None
        for other in remaining_overlay:
            if window.start < other.span.end and other.span.start < window.end:
                occupied = other.id
                break
        if occupied is not None:
            record["fallback_reason"] = "track_occupied"
            cut_records.append(record)
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Skipped occlusion at cut {cut}: sweep window overlaps existing clip "
                        f"{occupied} on target track {track_id}."
                    ),
                    commands=("inspect plan", "query timeline"),
                    fallback=True,
                    details={"cut": cut, "track": track_id, "clip": occupied},
                )
            )
            continue
        if fg_source == "provided" and fg_asset.kind == "media":
            needed = Fraction(window.length, 1) / fps
            if fg_asset.duration is not None and fg_asset.duration < needed:
                raise ValueError(
                    f"Foreground asset {fg_asset.id} duration {fg_asset.duration}s is shorter "
                    f"than the occlusion window of {window.length} frames ({float(needed):.3f}s); "
                    "shorten lead/hold/tail or supply a longer asset"
                )
        base_id = f"{stem}-occ-{len(accepted_clips) + 1}"
        clip_id = base_id
        suffix = 2
        while clip_id in reserved_ids or clip_id in used_ids:
            clip_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(clip_id)
        reserved_ids.add(clip_id)
        picture = _sweep_keys(
            clip_start, clip_end, hold_start, hold_end, lead, params.ease
        )
        clip = Clip(
            id=clip_id,
            asset=fg_asset.id,
            span=window,
            picture=picture,
        )
        accepted_clips.append(clip)
        accepted_windows.append((window.start, window.end))
        affected.append(window)
        record.update(
            {
                "window": window.model_dump(mode="json"),
                "clip": clip_id,
                "applied": True,
                "adjusted": bool(lead_truncated or tail_truncated),
            }
        )
        cut_records.append(record)
        if lead_truncated:
            adjusted_any = True
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Shortened foreground lead-in at cut {cut} near the timeline start to "
                        f"{lead} frames; it still covers the cut frames."
                    ),
                    commands=("inspect plan", "inspect peek"),
                    fallback=True,
                    details={
                        "cut": cut,
                        "clip": incoming.id,
                        "requested_lead": params.lead_frames,
                        "applied_lead": lead,
                        "suggested_lead": max(1, lead),
                    },
                )
            )
        if tail_truncated:
            adjusted_any = True
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Shortened foreground tail at cut {cut} to {applied_tail} frames so the "
                        "overlay does not extend past the current timeline end."
                    ),
                    commands=("inspect plan", "inspect peek"),
                    fallback=True,
                    details={
                        "cut": cut,
                        "clip": incoming.id,
                        "requested_tail": params.tail_frames,
                        "applied_tail": applied_tail,
                        "suggested_tail": max(1, applied_tail),
                    },
                )
            )
    metadata = {
        "transition_kind": "foreground_occlusion",
        "cut_count": len(cuts),
        "applied_count": len(accepted_clips),
        "fallback": bool(cuts)
        and (len(accepted_clips) != len(cuts) or adjusted_any),
        "cuts": cut_records,
        "clip_ids": [clip.id for clip in accepted_clips],
        "track": track_id
        if accepted_clips
        else (
            stored_track
            if stored_track and any(track.id == stored_track for track in seq.tracks)
            else None
        ),
        "track_created": bool(track_created)
        if accepted_clips
        else bool(existing_meta.get("track_created", False)),
        "foreground_asset": fg_asset.id,
        "foreground_source": fg_source,
        "generated_foreground": fg_source == "generated",
        "lead_frames": params.lead_frames,
        "hold_frames": params.hold_frames,
        "tail_frames": params.tail_frames,
        "ease": params.ease,
        "color": params.color,
    }
    if not cuts:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "No adjacent source video cuts matched the selection; select a cut clip, "
                    "narrow the range or check that clips are adjacent on a source video track."
                ),
                commands=("query timeline", "inspect plan"),
                fallback=True,
            )
        )
        return Proposal(
            operations=(),
            generated=(),
            tasks=(),
            affected=(),
            hints=tuple(hints),
            metadata=metadata,
        )
    if not accepted_clips:
        return Proposal(
            operations=(),
            generated=(),
            tasks=(),
            affected=(),
            hints=tuple(hints),
            metadata=metadata,
        )
    old_clip_ids_list = sorted(old_clip_ids)
    asset_ops = []
    asset_owned = []
    if fg_source == "generated":
        asset_ops, asset_owned = asset_register_ops(ctx, [fg_asset])
    clip_ops, clip_owned = plan_overlay_clips(
        ctx,
        track_id,
        accepted_clips,
        old_clip_ids=old_clip_ids_list,
    )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Inspect the sweep around each cut; the foreground is an ordinary editable "
                "overlay clip with x keys and can be retimed, replaced, restyled or deleted."
            ),
            commands=("inspect sheet", "inspect peek", "inspect plan"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
        )
    )
    return Proposal(
        operations=tuple(asset_ops + track_ops + clip_ops),
        generated=tuple(asset_owned + track_owned + clip_owned),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
