"""Arrange four distinct clips in a gap-separated 2x2 cover-cropped grid."""

from openscissors.component_support import parse_region, resolve_clips_for_ref
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Shadow
from openscissors.model import Asset

SLOTS = (
    ("top_left", ("top_left", "tl", "a")),
    ("top_right", ("top_right", "tr", "b")),
    ("bottom_left", ("bottom_left", "bl", "c")),
    ("bottom_right", ("bottom_right", "br", "d")),
)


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
    usable = 1.0 - 2.0 * params.margin - params.gap
    if usable <= 0:
        raise ValueError(
            "gap and margin must leave positive space for all four grid panels"
        )
    width = height = usable / 2.0
    left = params.margin
    top = params.margin
    right = params.margin + width + params.gap
    bottom = params.margin + height + params.gap
    raw = (
        ("top_left", (left, top, width, height)),
        ("top_right", (right, top, width, height)),
        ("bottom_left", (left, bottom, width, height)),
        ("bottom_right", (right, bottom, width, height)),
    )
    result = {}
    for name, box in raw:
        try:
            result[name] = parse_region(box, f"{name} panel box")
        except ValueError as exc:
            raise ValueError(f"Invalid four-up panel geometry: {exc}") from None
    return result


def _slot_ref(ctx, aliases):
    for key in aliases:
        if key in ctx.selection.roles:
            return ctx.selection.roles[key], f"role {key}"
    for key in aliases:
        if key in ctx.inputs:
            return ctx.inputs[key], f"inputs.{key}"
    return None, None


def _one_clip(ctx, ref, label):
    if not isinstance(ref, str) or not ref:
        raise ValueError(f"four_up {label} must be a clip, track or asset ID")
    pairs = resolve_clips_for_ref(ctx, ref, label, kind="video")
    if len(pairs) != 1:
        raise ValueError(
            f"four_up {label} must resolve to exactly one video clip; found {len(pairs)}"
        )
    return pairs[0]


def _resolve_four(ctx):
    refs = {}
    labels = {}
    for slot, aliases in SLOTS:
        ref, label = _slot_ref(ctx, aliases)
        if ref is not None:
            refs[slot] = ref
            labels[slot] = label
    if refs:
        missing = [slot for slot, _ in SLOTS if slot not in refs]
        if missing:
            raise ValueError(
                "four_up requires all four panel clips (top_left/tl/a, top_right/tr/b, "
                f"bottom_left/bl/c, bottom_right/br/d); missing {', '.join(missing)}"
            )
        resolved = []
        for slot, _ in SLOTS:
            track, clip = _one_clip(ctx, refs[slot], labels[slot])
            resolved.append((slot, track, clip))
    elif "clips" in ctx.inputs:
        raw = ctx.inputs["clips"]
        if not isinstance(raw, list) or len(raw) != 4:
            raise ValueError(
                "four_up inputs.clips must be a list of four clip, track or asset references"
            )
        resolved = []
        for index, ((slot, _), ref) in enumerate(zip(SLOTS, raw, strict=True)):
            track, clip = _one_clip(ctx, ref, f"inputs.clips[{index}]")
            resolved.append((slot, track, clip))
    else:
        pairs = ctx.clips(kind="video")
        if len(pairs) != 4:
            raise ValueError(
                "four_up requires exactly four distinct selected video clips, four input slots, "
                f"or inputs.clips; found {len(pairs)} selected clips"
            )
        resolved = [
            (slot, track, clip)
            for (slot, _), (track, clip) in zip(SLOTS, pairs, strict=True)
        ]
    seen = {}
    for slot, _track, clip in resolved:
        if clip.id in seen:
            raise ValueError(
                "four_up requires four distinct clips; "
                f"{slot} and {seen[clip.id]} both resolve to {clip.id}"
            )
        seen[clip.id] = slot
    return resolved


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    resolved = _resolve_four(ctx)
    boxes = _panel_boxes(params)
    sample_box = boxes["top_left"]
    target_aspect = (sample_box[2] * seq.width) / (sample_box[3] * seq.height)
    shadow = (
        Shadow(
            color=params.shadow_color,
            offset=(params.shadow_offset[0], params.shadow_offset[1]),
            blur=params.shadow_blur,
        )
        if params.shadow
        else None
    )
    operations = []
    generated = []
    panels = []
    affected = []
    for slot, track, clip in resolved:
        box = boxes[slot]
        aspect = _source_aspect(ctx.project.asset(clip.asset), seq)
        crop = _cover_crop(aspect, target_aspect, params.focus[0], params.focus[1])
        updates = {
            "crop": crop,
            "corners": _quad(box),
            "corner_radius": params.corner_radius,
        }
        owned = ["crop", "corners", "corner_radius"]
        if shadow is not None:
            updates["drop_shadow"] = shadow
            owned.append("drop_shadow")
        picture = clip.picture.model_copy(update=updates)
        operations.append(
            Visual(sequence=seq.id, track=track.id, clip_id=clip.id, settings=picture)
        )
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture"
        for field in owned:
            generated.append(ctx.own(f"{prefix}/{field}", None))
        affected.append(clip.span)
        panels.append(
            {
                "panel": slot,
                "clip": clip.id,
                "track": track.id,
                "box": [round(value, 6) for value in box],
                "crop": [round(value, 6) for value in crop],
                "corners": [
                    [round(x, 6), round(y, 6)] for x, y in _quad(box)
                ],
                "source_aspect": round(aspect, 6),
            }
        )
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Inspect the 2x2 grid at the first and middle frames; adjust focus, gap, margin "
                "or corner_radius to balance the four panel crops."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=resolved[0][2].span,
        ),
    )
    metadata = {
        "panel_count": len(panels),
        "gap": params.gap,
        "margin": params.margin,
        "focus": [params.focus[0], params.focus[1]],
        "corner_radius": params.corner_radius,
        "shadow": params.shadow,
        "panels": panels,
        "clip_ids": [clip.id for _slot, _track, clip in resolved],
        "panel_clips": {slot: clip.id for slot, _track, clip in resolved},
        "panel_tracks": {slot: track.id for slot, track, _clip in resolved},
        "fallback": False,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=hints,
        metadata=metadata,
    )
