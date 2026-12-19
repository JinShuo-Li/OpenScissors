"""Build sequential step cards interpolating a numeric range."""

import math

from openscissors.animation import ease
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
from openscissors.effects import Card, Picture
from openscissors.model import Asset, Clip
from openscissors.timing import FrameRange


def _fit_lines(ctx, specs, box, padding, font_file):
    seq = ctx.sequence
    min_dim = min(seq.width, seq.height)
    available = box[3] * seq.height - 2.0 * padding * min_dim
    if available <= 0:
        raise ValueError("Counter card box is too small for its padding")
    factor = 1.0
    for _ in range(10):
        adjusted = []
        for raw, options in specs:
            sized = dict(options)
            sized["size"] = round(float(options.get("size", 0.06)) * factor, 6)
            adjusted.append((raw, sized))
        lines = add_card_lines(
            ctx, adjusted, box=box, padding=padding, font_file=font_file
        )
        total = sum(
            len(line.text.split("\n")) * line.size * min_dim * line.leading
            for line in lines
        )
        if total <= available + 1e-6:
            return lines, factor
        ratio = available / total
        next_factor = max(0.1, min(factor * 0.92, factor * ratio * 0.98))
        if next_factor >= factor - 1e-4:
            break
        factor = next_factor
    raise ValueError(
        "Counter text does not fit inside the card; shorten the prefix, suffix or "
        "label or reduce the number of displayed digits"
    )


def _step_spans(span, steps):
    quotient, remainder = divmod(span.length, steps)
    result = []
    cursor = span.start
    for index in range(steps):
        length = quotient + (1 if index < remainder else 0)
        result.append(FrameRange(start=cursor, end=cursor + length))
        cursor += length
    return result


def _format_value(value, params):
    rounded = round(value, params.decimals)
    if rounded == 0:
        rounded = 0.0
    if params.grouping:
        number = f"{rounded:,.{params.decimals}f}"
    else:
        number = f"{rounded:.{params.decimals}f}"
    return f"{params.prefix}{number}{params.suffix}"


def build(ctx):
    params = ctx.params
    span = ctx.window
    if span is None:
        span = FrameRange(
            start=params.start_frame,
            end=params.start_frame + params.duration_frames,
        )
    if span.length < 2:
        raise ValueError(
            "graphics.data_counter requires an overlay span of at least two frames"
        )
    if params.steps > span.length:
        raise ValueError(
            f"steps={params.steps} exceeds the overlay span of {span.length} frames; "
            "reduce steps or extend the duration"
        )
    spans = _step_spans(span, params.steps)
    values = []
    texts = []
    for index in range(params.steps):
        progress = 1.0 if params.steps == 1 else ease(index / (params.steps - 1), params.ease)
        value = params.start_value + (params.end_value - params.start_value) * progress
        if not math.isfinite(value):
            raise ValueError("Interpolated counter value is not finite")
        stored = round(float(value), 6)
        if stored == 0:
            stored = 0.0
        display = _format_value(value, params)
        values.append(stored)
        texts.append(display)
    font = font_file_token(ctx, "graphics.font_file")
    number_color = token_text(
        ctx,
        "graphics.counter_color",
        "#FFD166",
        "graphics.accent_color",
        "accent.color",
    )
    label_color = token_text(
        ctx, "graphics.subtitle_color", "#D8E2F2", "subtitle.color", "brand.secondary"
    )
    fill = token_text(
        ctx, "graphics.card_fill", "#0B1220E0", "card.fill", "brand.background"
    )
    label = params.label.strip()
    box = (0.24, 0.34, 0.52, 0.30)
    padding = 0.045
    stem = sanitize_id(ctx.instance_id, "graphics")
    assets = []
    clips = []
    asset_ids = []
    clip_ids = []
    line_counts = []
    fit_scales = []
    for index, (step_span, display) in enumerate(zip(spans, texts, strict=True)):
        specs = [
            (
                display,
                {
                    "size": 0.115,
                    "color": number_color,
                    "weight": "bold",
                    "align": "center",
                    "leading": 1.1,
                },
            )
        ]
        if label:
            specs.append(
                (
                    label,
                    {
                        "size": 0.045,
                        "color": label_color,
                        "weight": "regular",
                        "align": "center",
                        "leading": 1.2,
                    },
                )
            )
        lines, fit_scale = _fit_lines(ctx, specs, box, padding, font)
        line_counts.append(sum(len(line.text.split("\n")) for line in lines))
        fit_scales.append(round(fit_scale, 4))
        card = Card(
            box=box,
            radius=0.035,
            fill=fill,
            border=number_color,
            border_width=0.004,
            padding=padding,
            lines=lines,
        )
        asset_id = f"{stem}-card-{index + 1}"
        clip_id = f"{stem}-step-{index + 1}"
        asset_ids.append(asset_id)
        clip_ids.append(clip_id)
        assets.append(Asset(id=asset_id, kind="card", card=card))
        clips.append(
            Clip(
                id=clip_id,
                asset=asset_id,
                span=step_span,
                picture=Picture(
                    x=0.5,
                    y=0.5,
                    scale=1.0,
                    opacity=1.0,
                    fit="contain",
                ),
            )
        )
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
    asset_ops, asset_owned = asset_register_ops(ctx, assets)
    old_clip_ids = (
        existing_meta.get("clip_ids")
        if isinstance(existing_meta.get("clip_ids"), list)
        else []
    )
    clip_ops, clip_owned = plan_overlay_clips(
        ctx,
        track_id,
        clips,
        old_clip_ids=[str(item) for item in old_clip_ids],
    )
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Review the sequence of step cards as a quick playback to confirm the "
                "interpolation pace, formatting, prefix/suffix and label read clearly."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        ),
    )
    metadata = {
        "fallback": False,
        "start_value": round(float(params.start_value), 6),
        "end_value": round(float(params.end_value), 6),
        "ease": params.ease,
        "steps": params.steps,
        "prefix": params.prefix,
        "suffix": params.suffix,
        "label": label,
        "decimals": params.decimals,
        "grouping": params.grouping,
        "values": values,
        "texts": texts,
        "step_spans": [item.model_dump(mode="json") for item in spans],
        "span": span.model_dump(mode="json"),
        "track": track_id,
        "track_created": track_created,
        "asset_ids": asset_ids,
        "clip_ids": clip_ids,
        "key_count": 0,
        "line_counts": line_counts,
        "font_size_scales": fit_scales,
        "font_file": font,
    }
    return Proposal(
        operations=tuple(asset_ops + track_ops + clip_ops),
        generated=tuple(asset_owned + track_owned + clip_owned),
        tasks=(),
        affected=tuple(spans),
        hints=hints,
        metadata=metadata,
    )
