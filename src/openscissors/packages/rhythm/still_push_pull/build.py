"""Animate a deliberate push, pull or focus drift across one clip."""

from openscissors.component_support import single_clip
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Key


def _cover_scale(focus_x, focus_y):
    need = 1.0
    for focus in (focus_x, focus_y):
        if focus <= 1e-9 or focus >= 1.0 - 1e-9:
            raise ValueError(
                "Focus point is on the frame edge; choose a normalized focus strictly inside (0, 1)"
            )
        need = max(need, 0.5 / min(focus, 1.0 - focus))
    return need


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    track, clip = single_clip(
        ctx,
        roles=("still", "clip", "target"),
        input_key="clip",
        label="still or video clip",
        kind="video",
    )
    if clip.span.length < 2:
        raise ValueError("rhythm.still_push_pull requires a clip of at least two frames")
    if (
        params.start_scale == params.end_scale
        and params.start_x == params.end_x
        and params.start_y == params.end_y
    ):
        raise ValueError(
            "rhythm.still_push_pull needs motion: change start_scale/end_scale or the focus point"
        )
    old_owned = {item.path for item in ctx.existing.fields} if ctx.existing is not None else set()
    keys_path = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture/keys"
    transform_keys = [key for key in clip.picture.keys if key.channel in ("x", "y", "scale")]
    if transform_keys and keys_path not in old_owned:
        raise ValueError(
            "Clip already has x/y/scale picture keys not owned by this component; remove them or detach first"
        )
    start_scale = params.start_scale
    end_scale = params.end_scale
    adjusted = False
    if params.ensure_fill:
        start_need = max(
            _cover_scale(params.start_x, params.start_y),
            1.0 if params.start_x == 0.5 and params.start_y == 0.5 else 0.0,
        )
        end_need = max(
            _cover_scale(params.end_x, params.end_y),
            1.0 if params.end_x == 0.5 and params.end_y == 0.5 else 0.0,
        )
        if start_scale < start_need:
            start_scale = start_need
            adjusted = True
        if end_scale < end_need:
            end_scale = end_need
            adjusted = True
    if max(start_scale, end_scale) > 64.0:
        raise ValueError(
            "Requested focus/scale requires picture scale above the supported limit 64"
        )
    start_px = 0.5 - (params.start_x - 0.5) * start_scale
    start_py = 0.5 - (params.start_y - 0.5) * start_scale
    end_px = 0.5 - (params.end_x - 0.5) * end_scale
    end_py = 0.5 - (params.end_y - 0.5) * end_scale
    last = clip.span.length - 1
    new_keys = [
        Key(channel="x", frame=0, value=start_px, ease=params.ease),
        Key(channel="x", frame=last, value=end_px, ease="linear"),
        Key(channel="y", frame=0, value=start_py, ease=params.ease),
        Key(channel="y", frame=last, value=end_py, ease="linear"),
        Key(channel="scale", frame=0, value=start_scale, ease=params.ease),
        Key(channel="scale", frame=last, value=end_scale, ease="linear"),
    ]
    preserved = [
        key for key in clip.picture.keys if key.channel not in ("x", "y", "scale")
    ]
    picture = clip.picture.model_copy(
        update={
            "fit": "cover",
            "scale": start_scale,
            "x": start_px,
            "y": start_py,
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
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the first, middle and final frames to confirm the move feels intentional "
                "and no borders are exposed; edit the ease or scales to change the pace."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=clip.span,
        ),
    )
    metadata = {
        "clip": clip.id,
        "track": track.id,
        "start_scale": round(start_scale, 6),
        "end_scale": round(end_scale, 6),
        "start_focus": [params.start_x, params.start_y],
        "end_focus": [params.end_x, params.end_y],
        "ease": params.ease,
        "key_count": len(new_keys),
        "length_frames": clip.span.length,
        "fill_adjusted": adjusted,
        "direction": "push"
        if end_scale > start_scale
        else "pull"
        if end_scale < start_scale
        else "pan",
        "fallback": False,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=(),
        affected=(clip.span,),
        hints=hints,
        metadata=metadata,
    )
