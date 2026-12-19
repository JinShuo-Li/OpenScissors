"""Build transparent rolling credits that move vertically from below to above."""

from openscissors.component_support import (
    add_card_lines,
    asset_register_ops,
    ensure_overlay_track,
    font_file_token,
    plan_overlay_clips,
    sanitize_id,
    token_text,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.effects import Card, Key, Picture
from openscissors.model import Asset, Clip
from openscissors.timing import FrameRange


def _fit_credits(ctx, text, box, padding, font_file, params, color):
    seq = ctx.sequence
    min_dim = min(seq.width, seq.height)
    available = box[3] * seq.height - 2.0 * padding * min_dim
    if available <= 0:
        raise ValueError("Credits card box is too small for its padding")
    minimum_size = min(params.font_size, 0.012)
    factor = 1.0
    for _ in range(12):
        size = round(params.font_size * factor, 6)
        lines = add_card_lines(
            ctx,
            [
                (
                    text,
                    {
                        "size": size,
                        "color": color,
                        "weight": params.weight,
                        "align": params.align,
                        "leading": params.leading,
                        "font_file": font_file,
                    },
                )
            ],
            box=box,
            padding=padding,
            font_file=font_file,
        )
        line = lines[0]
        wrapped_count = len(line.text.split("\n"))
        total = wrapped_count * line.size * min_dim * line.leading
        if total <= available + 1e-6:
            return line, factor, wrapped_count
        ratio = available / total
        next_factor = min(factor * 0.92, factor * ratio * 0.98)
        if params.font_size * next_factor < minimum_size - 1e-9:
            raise ValueError(
                "Credits text is too long for one card at a legible size; split the "
                "credits across multiple rolling_credits instances or reduce leading"
            )
        if next_factor >= factor - 1e-4:
            break
        factor = next_factor
    raise ValueError(
        "Credits text does not fit inside the card; split the credits into multiple "
        "rolling_credits instances"
    )


def _fallback(params, lines, reason):
    return Proposal(
        operations=(),
        generated=(),
        tasks=(),
        affected=(),
        hints=(
            InspectionHint(
                kind="fallback",
                reason=reason,
                commands=("query timeline", "inspect plan"),
                fallback=True,
                details={"component": "graphics.rolling_credits"},
            ),
        ),
        metadata={
            "fallback": True,
            "lines": list(lines),
            "line_count": 0,
            "nonempty_lines": 0,
            "track": None,
            "track_created": False,
            "clip_id": None,
            "clip_ids": [],
            "asset_id": None,
            "asset_ids": [],
            "span": None,
            "start_y": round(params.start_y, 6),
            "end_y": round(params.end_y, 6),
            "ease": params.ease,
            "fade_frames": params.fade_frames,
            "font_size": None,
            "requested_font_size": round(params.font_size, 6),
            "font_size_scale": 1.0,
            "key_count": 0,
            "font_file": None,
        },
    )


def build(ctx):
    params = ctx.params
    lines = list(params.lines)
    if len(lines) > 200:
        raise ValueError("rolling_credits accepts at most 200 lines; split long credits")
    nonempty = [line.strip() for line in lines if line.strip()]
    if not nonempty:
        return _fallback(
            params,
            lines,
            "No credit lines were provided; rolling credits were skipped. Supply at "
            "least one non-empty line in params.lines.",
        )
    if any(len(line) > 500 for line in nonempty):
        raise ValueError("Each credit line must be 500 characters or fewer")
    span = ctx.window
    if span is None:
        span = FrameRange(
            start=params.start_frame,
            end=params.start_frame + params.duration_frames,
        )
    if span.length < 2:
        raise ValueError(
            "graphics.rolling_credits requires an overlay span of at least two frames"
        )
    fade = params.fade_frames
    if fade > 0 and span.length < 2 * fade + 1:
        raise ValueError(
            f"fade_frames={fade} requires a credits span of at least "
            f"{2 * fade + 1} frames; shorten the fade or extend the selection"
        )
    font = font_file_token(ctx, "graphics.font_file")
    color = token_text(
        ctx,
        "graphics.credits_color",
        "#FFFFFF",
        "graphics.subtitle_color",
        "subtitle.color",
    )
    fill = token_text(
        ctx,
        "graphics.credits_fill",
        "#00000000",
        "graphics.card_fill",
        "card.fill",
    )
    box = (0.16, 0.02, 0.68, 0.96)
    padding = 0.04
    joined = "\n".join(line.strip() if line.strip() else "" for line in lines)
    line, fit_scale, wrapped_count = _fit_credits(
        ctx, joined, box, padding, font, params, color
    )
    card = Card(
        box=box,
        radius=0.04,
        fill=fill,
        border="transparent",
        border_width=0.0,
        padding=padding,
        lines=(line,),
    )
    stem = sanitize_id(ctx.instance_id, "graphics")
    asset_id = f"{stem}-card"
    clip_id = f"{stem}-clip"
    asset = Asset(id=asset_id, kind="card", card=card)
    last = span.length - 1
    keys = [
        Key(channel="y", frame=0, value=params.start_y, ease=params.ease),
        Key(channel="y", frame=last, value=params.end_y, ease="linear"),
    ]
    if fade > 0:
        keys.extend(
            [
                Key(channel="opacity", frame=0, value=0.0, ease="out"),
                Key(channel="opacity", frame=fade, value=1.0, ease="linear"),
                Key(
                    channel="opacity",
                    frame=span.length - fade,
                    value=1.0,
                    ease="in",
                ),
                Key(channel="opacity", frame=last, value=0.0, ease="linear"),
            ]
        )
    picture = Picture(
        x=0.5,
        y=params.start_y,
        scale=1.0,
        opacity=0.0 if fade > 0 else 1.0,
        fit="contain",
        keys=tuple(keys),
    )
    clip = Clip(id=clip_id, asset=asset_id, span=span, picture=picture)
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    stored_track = (
        existing_meta.get("track") if isinstance(existing_meta.get("track"), str) else None
    )
    track_id, track_created, track_ops, track_owned = ensure_overlay_track(
        ctx,
        existing_track=stored_track,
        existing_track_created=bool(existing_meta.get("track_created", False)),
        default_track="Graphics",
    )
    asset_ops, asset_owned = asset_register_ops(ctx, [asset])
    old_clip_ids = (
        existing_meta.get("clip_ids")
        if isinstance(existing_meta.get("clip_ids"), list)
        else []
    )
    clip_ops, clip_owned = plan_overlay_clips(
        ctx,
        track_id,
        [clip],
        old_clip_ids=[str(item) for item in old_clip_ids],
    )
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the start, middle and end of the credits roll to confirm "
                "all lines enter from below, clear the frame and exit above at a "
                "comfortable reading speed."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        ),
    )
    metadata = {
        "fallback": False,
        "lines": lines,
        "line_count": wrapped_count,
        "nonempty_lines": len(nonempty),
        "track": track_id,
        "track_created": track_created,
        "clip_id": clip_id,
        "clip_ids": [clip_id],
        "asset_id": asset_id,
        "asset_ids": [asset_id],
        "span": span.model_dump(mode="json"),
        "start_y": round(params.start_y, 6),
        "end_y": round(params.end_y, 6),
        "ease": params.ease,
        "fade_frames": fade,
        "font_size": round(line.size, 6),
        "requested_font_size": round(params.font_size, 6),
        "font_size_scale": round(fit_scale, 4),
        "key_count": len(keys),
        "font_file": font,
    }
    return Proposal(
        operations=tuple(asset_ops + track_ops + clip_ops),
        generated=tuple(asset_owned + track_owned + clip_owned),
        tasks=(),
        affected=(span,),
        hints=hints,
        metadata=metadata,
    )
