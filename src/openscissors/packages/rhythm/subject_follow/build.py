"""Reframe one clip around a tracked subject with fill-safe picture keys."""


from openscissors.component_support import (
    parse_track_points,
    single_clip,
    smooth_track_points,
    track_clip_centers,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Key


def _required_scale(anchor_x, anchor_y, points):
    need = 1.0
    for _frame, x, y in points:
        for anchor, coord in ((anchor_x, x), (anchor_y, y)):
            if coord <= 1e-9:
                if anchor > 1e-9:
                    raise ValueError(
                        "Tracked subject reaches the frame edge; choose a reachable anchor or crop the source"
                    )
                continue
            if coord >= 1.0 - 1e-9:
                if anchor < 1.0 - 1e-9:
                    raise ValueError(
                        "Tracked subject reaches the frame edge; choose a reachable anchor or crop the source"
                    )
                continue
            need = max(need, anchor / coord, (1.0 - anchor) / (1.0 - coord))
    return need


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    track, clip = single_clip(
        ctx,
        roles=("subject", "clip", "target"),
        input_key="clip",
        label="subject video clip",
        kind="video",
    )
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    old_owned = {item.path for item in ctx.existing.fields} if ctx.existing is not None else set()
    keys_path = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture/keys"
    if "track" in ctx.inputs:
        raw_points = ctx.inputs["track"]
        points = parse_track_points(ctx, clip, raw_points, "inputs.track")
        point_source = "manual"
        lost_at = None
        segments = []
    elif ctx.existing is not None and isinstance(existing_meta.get("track_points"), list) and "track" not in ctx.inputs:
        stored = [
            {"frame": item[0], "x": item[1], "y": item[2]}
            for item in existing_meta["track_points"]
        ]
        points = parse_track_points(ctx, clip, stored, "existing track points")
        point_source = existing_meta.get("point_source", "manual")
        lost_at = existing_meta.get("lost_at")
        segments = existing_meta.get("segments") or []
    else:
        asset = ctx.project.asset(clip.asset)
        if asset.kind != "media":
            raise ValueError(
                "rhythm.subject_follow requires a recorded media clip for automatic tracking, "
                "or provide inputs.track points"
            )
        points, result = track_clip_centers(
            ctx,
            track,
            clip,
            params.region,
            params.sampling_step,
            params.weighting,
        )
        point_source = "tracking"
        lost_at = result.get("lost_at")
        segments = result.get("segments") or []
    if not points:
        return Proposal(
            operations=(),
            generated=(),
            tasks=(),
            affected=(),
            hints=(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        "No tracking points were produced for this clip; supply inputs.track or "
                        "run tracking with a different region."
                    ),
                    commands=("inspect peek", "query handles"),
                    fallback=True,
                ),
            ),
            metadata={
                "fallback": True,
                "point_source": point_source,
                "point_count": 0,
                "key_count": 0,
                "lost_at": lost_at,
                "clip": clip.id,
                "track": track.id,
                "segments": segments,
            },
        )
    raw_track = [[frame, round(x, 6), round(y, 6)] for frame, x, y in points]
    if params.smoothing_frames:
        points = smooth_track_points(points, params.smoothing_frames)
    transform_keys = [key for key in clip.picture.keys if key.channel in ("x", "y", "scale")]
    if transform_keys and keys_path not in old_owned:
        raise ValueError(
            "Clip already has x/y/scale picture keys not owned by this component; remove them or detach first"
        )
    required = _required_scale(params.anchor_x, params.anchor_y, points)
    scale = max(params.zoom, required if params.fill_frame else 1.0)
    if scale > 64.0:
        raise ValueError(
            f"Subject follow would require picture scale {scale:.3f}, above the supported limit 64; "
            "choose a closer anchor or crop the source"
        )
    new_keys = []
    mapped = []
    for frame, x, y in points:
        px = params.anchor_x - (x - 0.5) * scale
        py = params.anchor_y - (y - 0.5) * scale
        mapped.append((frame, px, py))
        new_keys.append(Key(channel="x", frame=frame, value=px, ease="linear"))
        new_keys.append(Key(channel="y", frame=frame, value=py, ease="linear"))
    preserved = [
        key for key in clip.picture.keys if key.channel not in ("x", "y", "scale")
    ]
    picture = clip.picture.model_copy(
        update={
            "fit": "cover",
            "scale": scale,
            "x": mapped[0][1],
            "y": mapped[0][2],
            "keys": tuple(preserved + new_keys),
        }
    )
    operation = Visual(
        sequence=seq.id,
        track=track.id,
        clip_id=clip.id,
        settings=picture,
    )
    prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture"
    generated = [
        ctx.own(f"{prefix}/{field}", None)
        for field in ("fit", "scale", "x", "y", "keys")
    ]
    hints = []
    fallback = lost_at is not None
    if fallback:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    f"Tracking lost at frame {lost_at}; keys cover the tracked portion only. "
                    "Supply inputs.track with resume points or trim the clip to the tracked range."
                ),
                commands=("inspect peek", "inspect sheet"),
                fallback=True,
                details={"lost_at": lost_at, "clip": clip.id, "track": track.id},
            )
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the start, tracked motion peaks and end of the clip to confirm the "
                "subject remains inside the chosen anchor without exposing borders."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=clip.span,
        )
    )
    metadata = {
        "fallback": fallback,
        "point_source": point_source,
        "point_count": len(points),
        "key_count": len(new_keys),
        "lost_at": lost_at,
        "clip": clip.id,
        "track": track.id,
        "anchor": [params.anchor_x, params.anchor_y],
        "scale": round(scale, 6),
        "required_scale": round(required, 6),
        "fill_adjusted": params.fill_frame and required > params.zoom,
        "smoothed": bool(params.smoothing_frames),
        "smoothing_frames": params.smoothing_frames,
        "raw_point_count": len(raw_track),
        "segments": segments,
        "track_points": raw_track,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=(),
        affected=(clip.span,),
        hints=tuple(hints),
        metadata=metadata,
    )
