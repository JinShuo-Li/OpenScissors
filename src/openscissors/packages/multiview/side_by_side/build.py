"""Frame two clips in gap-separated half-canvas panels with cover crops."""

import math

from openscissors.component_support import parse_region, resolve_clips_for_ref
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Shadow
from openscissors.model import Asset


def _source_aspect(asset: Asset, seq) -> float:
    width, height = asset.info.width, asset.info.height
    if width and height and width > 0 and height > 0:
        if asset.info.rotation % 180 == 90:
            width, height = height, width
        return width / height
    aspect = asset.info.aspect
    if isinstance(aspect, str) and aspect:
        for separator in (":", "/"):
            if separator in aspect:
                left, _, right = aspect.partition(separator)
                try:
                    a, b = float(left), float(right)
                except ValueError:
                    break
                if a > 0 and b > 0:
                    return a / b
    return seq.width / seq.height


def _cover_crop(
    source_aspect: float,
    target_aspect: float,
    focus_x: float,
    focus_y: float,
) -> tuple[float, float, float, float]:
    if source_aspect >= target_aspect:
        width = target_aspect / source_aspect
        height = 1.0
        left = min(max(focus_x - width / 2.0, 0.0), 1.0 - width)
        top = 0.0
    else:
        width = 1.0
        height = source_aspect / target_aspect
        left = 0.0
        top = min(max(focus_y - height / 2.0, 0.0), 1.0 - height)
    return (
        round(left, 6),
        round(top, 6),
        round(left + width, 6),
        round(top + height, 6),
    )


def _quad(box):
    x, y, width, height = box
    return (
        (round(x, 6), round(y, 6)),
        (round(x + width, 6), round(y, 6)),
        (round(x + width, 6), round(y + height, 6)),
        (round(x, 6), round(y + height, 6)),
    )


def _panel_boxes(params):
    margin = params.margin
    usable = 1.0 - 2.0 * margin - params.gap
    if usable <= 0:
        raise ValueError(
            "gap and margin must leave positive space for both half-canvas panels"
        )
    if params.layout == "left-right":
        width = usable / 2.0
        height = 1.0 - 2.0 * margin
        raw_a = (margin, margin, width, height)
        raw_b = (margin + width + params.gap, margin, width, height)
    else:
        width = 1.0 - 2.0 * margin
        height = usable / 2.0
        raw_a = (margin, margin, width, height)
        raw_b = (margin, margin + height + params.gap, width, height)
    try:
        return (
            parse_region(raw_a, "clip A panel box"),
            parse_region(raw_b, "clip B panel box"),
        )
    except ValueError as exc:
        raise ValueError(f"Invalid side-by-side panel geometry: {exc}") from None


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
        raise ValueError(f"side_by_side {label} must be a clip, track or asset ID")
    pairs = resolve_clips_for_ref(ctx, ref, label, kind="video")
    if len(pairs) != 1:
        raise ValueError(
            f"side_by_side {label} must resolve to exactly one video clip; found {len(pairs)}"
        )
    return pairs[0]


def _resolve_pair(ctx):
    raw_a, label_a = _slot_ref(ctx, ("left", "a"), ("a", "left"))
    raw_b, label_b = _slot_ref(ctx, ("right", "b"), ("b", "right"))
    if raw_a is not None or raw_b is not None:
        if raw_a is None or raw_b is None:
            missing = "inputs.b/right role" if raw_a is not None else "inputs.a/left role"
            raise ValueError(
                f"side_by_side requires both clips when one is provided; missing {missing}"
            )
        track_a, clip_a = _one_clip(ctx, raw_a, label_a)
        track_b, clip_b = _one_clip(ctx, raw_b, label_b)
    else:
        pairs = ctx.clips(kind="video")
        if len(pairs) != 2:
            raise ValueError(
                "side_by_side requires exactly two selected video clips, or roles left/right, "
                f"or inputs.a/inputs.b; found {len(pairs)} selected clips"
            )
        track_a, clip_a = pairs[0]
        track_b, clip_b = pairs[1]
    if clip_a.id == clip_b.id:
        raise ValueError(
            f"side_by_side requires two distinct clips; both slots resolved to {clip_a.id}"
        )
    return track_a, clip_a, track_b, clip_b


def _picture_update(ctx, clip, box, crop, source_aspect):
    params = ctx.params
    updates = {
        "crop": crop,
        "corners": _quad(box),
        "corner_radius": params.corner_radius,
    }
    owned = ["crop", "corners", "corner_radius"]
    if params.shadow:
        updates["drop_shadow"] = Shadow(
            color=params.shadow_color,
            offset=(params.shadow_offset[0], params.shadow_offset[1]),
            blur=params.shadow_blur,
        )
        owned.append("drop_shadow")
    return clip.picture.model_copy(update=updates), owned, source_aspect


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    track_a, clip_a, track_b, clip_b = _resolve_pair(ctx)
    box_a, box_b = _panel_boxes(params)
    target_aspect = (box_a[2] * seq.width) / (box_a[3] * seq.height)
    if not math.isclose(
        target_aspect,
        (box_b[2] * seq.width) / (box_b[3] * seq.height),
        rel_tol=1e-6,
        abs_tol=1e-9,
    ):
        raise ValueError("Side-by-side panels must have matching pixel aspect ratios")
    aspect_a = _source_aspect(ctx.project.asset(clip_a.asset), seq)
    aspect_b = _source_aspect(ctx.project.asset(clip_b.asset), seq)
    crop_a = _cover_crop(aspect_a, target_aspect, params.focus_a[0], params.focus_a[1])
    crop_b = _cover_crop(aspect_b, target_aspect, params.focus_b[0], params.focus_b[1])

    operations = []
    generated = []
    for track, clip, box, crop, aspect in (
        (track_a, clip_a, box_a, crop_a, aspect_a),
        (track_b, clip_b, box_b, crop_b, aspect_b),
    ):
        picture, owned, _ = _picture_update(ctx, clip, box, crop, aspect)
        operations.append(
            Visual(sequence=seq.id, track=track.id, clip_id=clip.id, settings=picture)
        )
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture"
        for field in owned:
            generated.append(ctx.own(f"{prefix}/{field}", None))

    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Inspect both panel crops and the gap at the first and middle frames; use "
                "focus_a/focus_b to recenter subjects independently."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=clip_a.span,
        ),
    )
    metadata = {
        "layout": params.layout,
        "gap": params.gap,
        "margin": params.margin,
        "focus_a": [params.focus_a[0], params.focus_a[1]],
        "focus_b": [params.focus_b[0], params.focus_b[1]],
        "corner_radius": params.corner_radius,
        "shadow": params.shadow,
        "clip_a": clip_a.id,
        "track_a": track_a.id,
        "clip_b": clip_b.id,
        "track_b": track_b.id,
        "clip_ids": [clip_a.id, clip_b.id],
        "box_a": [round(value, 6) for value in box_a],
        "box_b": [round(value, 6) for value in box_b],
        "crop_a": [round(value, 6) for value in crop_a],
        "crop_b": [round(value, 6) for value in crop_b],
        "corners_a": [[round(x, 6), round(y, 6)] for x, y in _quad(box_a)],
        "corners_b": [[round(x, 6), round(y, 6)] for x, y in _quad(box_b)],
        "source_aspect_a": round(aspect_a, 6),
        "source_aspect_b": round(aspect_b, 6),
        "fallback": False,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=(clip_a.span, clip_b.span),
        hints=hints,
        metadata=metadata,
    )
