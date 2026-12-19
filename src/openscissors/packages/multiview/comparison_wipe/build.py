"""Compare two clips with a rectangular split mask on the upper clip."""

from openscissors.component_support import resolve_clips_for_ref
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Key, Mask


def _slot_ref(ctx, role_keys, input_keys):
    for key in role_keys:
        if key in ctx.selection.roles:
            return ctx.selection.roles[key], f"role {key}"
    for key in input_keys:
        if key in ctx.inputs:
            return ctx.inputs[key], f"inputs.{key}"
    return None, None


def _one_clip(ctx, ref, label):
    if not isinstance(ref, str) or not ref:
        raise ValueError(f"comparison_wipe {label} must be a clip, track or asset ID")
    pairs = resolve_clips_for_ref(ctx, ref, label, kind="video")
    if len(pairs) != 1:
        raise ValueError(
            f"comparison_wipe {label} must resolve to exactly one video clip; found {len(pairs)}"
        )
    return pairs[0]


def _resolve_pair(ctx):
    raw_a, label_a = _slot_ref(
        ctx, ("a", "left", "before"), ("a", "left", "before")
    )
    raw_b, label_b = _slot_ref(
        ctx, ("b", "right", "after"), ("b", "right", "after")
    )
    if raw_a is not None or raw_b is not None:
        if raw_a is None or raw_b is None:
            missing = "clip B (role b/right or inputs.b)" if raw_a is not None else (
                "clip A (role a/left or inputs.a)"
            )
            raise ValueError(
                f"comparison_wipe requires both clips when one is provided; missing {missing}"
            )
        track_a, clip_a = _one_clip(ctx, raw_a, label_a)
        track_b, clip_b = _one_clip(ctx, raw_b, label_b)
    else:
        pairs = ctx.clips(kind="video")
        if len(pairs) != 2:
            raise ValueError(
                "comparison_wipe requires exactly two selected video clips, roles a/b, or "
                f"inputs.a/inputs.b; found {len(pairs)} selected clips"
            )
        track_a, clip_a = pairs[0]
        track_b, clip_b = pairs[1]
    if clip_a.id == clip_b.id:
        raise ValueError(
            f"comparison_wipe requires two distinct clips; both slots resolved to {clip_a.id}"
        )
    if track_a.id == track_b.id:
        raise ValueError(
            "comparison_wipe requires clips on different tracks so the top clip can mask over "
            f"the bottom clip; both resolved to track {track_a.id}"
        )
    overlap = clip_a.span.intersect(clip_b.span)
    if overlap is None:
        raise ValueError(
            "comparison_wipe requires overlapping clip spans; "
            f"{clip_a.id} {clip_a.span.start}-{clip_a.span.end} and "
            f"{clip_b.id} {clip_b.span.start}-{clip_b.span.end} do not overlap"
        )
    return (track_a, clip_a), (track_b, clip_b), overlap


def _side_geometry(split, top_is_a):
    split = round(split, 6)
    if top_is_a:
        return round(split / 2.0, 6), split
    width = round(1.0 - split, 6)
    return round(split + width / 2.0, 6), width


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    (track_a, clip_a), (track_b, clip_b), overlap = _resolve_pair(ctx)
    order = {track.id: index for index, track in enumerate(seq.tracks)}
    top_is_a = order[track_a.id] > order[track_b.id]
    if top_is_a:
        top_track, top_clip = track_a, clip_a
        bottom_track, bottom_clip = track_b, clip_b
    else:
        top_track, top_clip = track_b, clip_b
        bottom_track, bottom_clip = track_a, clip_a
    if params.end_split is not None and top_clip.span.length < 2:
        raise ValueError(
            "comparison_wipe animation requires the masked top clip to span at least two frames"
        )
    prefix = f"sequences/{seq.id}/tracks/{top_track.id}/clips/{top_clip.id}/picture"
    mask_path = f"{prefix}/mask"
    keys_path = f"{prefix}/keys"
    old_owned = {item.path for item in ctx.existing.fields} if ctx.existing is not None else set()
    if top_clip.picture.mask is not None and mask_path not in old_owned:
        raise ValueError(
            "Masked clip already has a picture mask not owned by this component; remove it or "
            "detach the other component first"
        )
    existing_mask_keys = [
        key for key in top_clip.picture.keys if key.channel.startswith("mask_")
    ]
    if existing_mask_keys and keys_path not in old_owned:
        raise ValueError(
            "Masked clip already has mask_x/mask_y/mask_w/mask_h picture keys not owned by this "
            "component; remove them or detach the other component first"
        )

    start_x, start_width = _side_geometry(params.split, top_is_a)
    mask = Mask(
        shape="rectangle",
        x=start_x,
        y=0.5,
        width=start_width,
        height=1.0,
        feather=params.feather,
        invert=False,
        action="clip",
    )
    preserved = [key for key in top_clip.picture.keys if not key.channel.startswith("mask_")]
    animation_keys = []
    if params.end_split is not None:
        end_x, end_width = _side_geometry(params.end_split, top_is_a)
        last = top_clip.span.length - 1
        animation_keys = [
            Key(channel="mask_x", frame=0, value=start_x, ease=params.ease),
            Key(channel="mask_x", frame=last, value=end_x, ease="linear"),
            Key(channel="mask_w", frame=0, value=start_width, ease=params.ease),
            Key(channel="mask_w", frame=last, value=end_width, ease="linear"),
        ]
    updates = {"mask": mask}
    owned = ["mask"]
    if animation_keys:
        updates["keys"] = tuple(preserved + animation_keys)
        owned.append("keys")
    elif existing_mask_keys:
        updates["keys"] = tuple(preserved)
        owned.append("keys")
    picture = top_clip.picture.model_copy(update=updates)
    operations = (
        Visual(
            sequence=seq.id,
            track=top_track.id,
            clip_id=top_clip.id,
            settings=picture,
        ),
    )
    generated = [ctx.own(f"{prefix}/{field}", None) for field in owned]
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the first, middle and final frames of the overlap to verify the split "
                "position and mask edge; adjust split, end_split, ease or feather as needed."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=overlap,
        ),
    )
    metadata = {
        "clip_a": clip_a.id,
        "track_a": track_a.id,
        "clip_b": clip_b.id,
        "track_b": track_b.id,
        "top_clip": top_clip.id,
        "top_track": top_track.id,
        "bottom_clip": bottom_clip.id,
        "bottom_track": bottom_track.id,
        "top_slot": "a" if top_is_a else "b",
        "top_side": "left" if top_is_a else "right",
        "split": params.split,
        "end_split": params.end_split,
        "animated": params.end_split is not None,
        "ease": params.ease,
        "feather": params.feather,
        "mask": {
            "shape": "rectangle",
            "x": start_x,
            "y": 0.5,
            "width": start_width,
            "height": 1.0,
            "feather": params.feather,
            "invert": False,
            "action": "clip",
        },
        "initial_mask_x": start_x,
        "initial_mask_width": start_width,
        "mask_key_count": len(animation_keys),
        "clip_ids": [top_clip.id],
        "source_clip_ids": [clip_a.id, clip_b.id],
        "overlap": [overlap.start, overlap.end],
        "fallback": False,
    }
    return Proposal(
        operations=operations,
        generated=tuple(generated),
        tasks=(),
        affected=(overlap,),
        hints=hints,
        metadata=metadata,
    )
