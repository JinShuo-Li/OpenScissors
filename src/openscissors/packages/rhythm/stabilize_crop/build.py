"""Stabilize a clip with inverse picture translation keys and border-hiding scale."""

import statistics

from openscissors.component_support import (
    parse_track_points,
    single_clip,
    smooth_track_points,
    track_clip_centers,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Key


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    track, clip = single_clip(
        ctx,
        roles=("stabilize", "clip", "target"),
        input_key="clip",
        label="stabilization video clip",
        kind="video",
    )
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    old_owned = {item.path for item in ctx.existing.fields} if ctx.existing is not None else set()
    keys_path = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture/keys"
    if "track" in ctx.inputs:
        points = parse_track_points(ctx, clip, ctx.inputs["track"], "inputs.track")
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
                "rhythm.stabilize_crop requires a recorded media clip for automatic tracking, "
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
                        "No trajectory points were produced for this clip; supply inputs.track "
                        "or choose a trackable background region."
                    ),
                    commands=("inspect sheet", "query handles"),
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
    ref_x = float(statistics.median([point[1] for point in points]))
    ref_y = float(statistics.median([point[2] for point in points]))
    max_dx = max(abs(point[1] - ref_x) for point in points) * params.strength
    max_dy = max(abs(point[2] - ref_y) for point in points) * params.strength
    max_excursion = max(max_dx, max_dy)
    if max_excursion >= 0.5 - 1e-9:
        raise ValueError(
            "Tracked trajectory excursion is too large to stabilize within one frame; "
            "reduce strength, smooth more or crop the source"
        )
    required = max(1.0, 1.0 / (1.0 - 2.0 * max_excursion))
    scale = max(params.zoom, required)
    if scale > 64.0:
        raise ValueError(
            f"Stabilization would require picture scale {scale:.3f}, above the supported limit 64"
        )
    new_keys = []
    mapped = []
    for frame, x, y in points:
        px = 0.5 + (ref_x - x) * params.strength * scale
        py = 0.5 + (ref_y - y) * params.strength * scale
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
                    f"Tracking lost at frame {lost_at}; stabilization keys cover the tracked "
                    "portion only. Provide resume points in inputs.track or trim the clip."
                ),
                commands=("inspect sheet", "inspect peek"),
                fallback=True,
                details={"lost_at": lost_at, "clip": clip.id, "track": track.id},
            )
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Compare frames across the stabilized range for residual jitter, smooth "
                "motion and any border exposure; adjust strength, smoothing or zoom if needed."
            ),
            commands=("inspect sheet", "inspect peek", "inspect plan"),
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
        "reference": [round(ref_x, 6), round(ref_y, 6)],
        "strength": params.strength,
        "smoothing_frames": params.smoothing_frames,
        "smoothed": bool(params.smoothing_frames),
        "max_excursion": round(max_excursion, 6),
        "scale": round(scale, 6),
        "required_scale": round(required, 6),
        "fill_adjusted": required > params.zoom,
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
