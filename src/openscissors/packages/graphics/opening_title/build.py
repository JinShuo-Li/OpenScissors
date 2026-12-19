"""Build a centered full-frame opening title card with fade and scale keys."""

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


def _fit_lines(ctx, specs, box, padding, font_file):
    seq = ctx.sequence
    min_dim = min(seq.width, seq.height)
    available = box[3] * seq.height - 2.0 * padding * min_dim
    if available <= 0:
        raise ValueError("Title card box is too small for its padding")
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
        "Opening title text does not fit inside the card; shorten the lines or "
        "increase the selection duration"
    )


def _fallback(params, title, subtitle, kicker, reason):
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
                details={"component": "graphics.opening_title"},
            ),
        ),
        metadata={
            "fallback": True,
            "title": title,
            "subtitle": subtitle,
            "kicker": kicker,
            "track": None,
            "track_created": False,
            "clip_id": None,
            "clip_ids": [],
            "asset_id": None,
            "asset_ids": [],
            "span": None,
            "fade_frames": params.fade_frames,
            "scale_start": round(params.scale_start, 6),
            "scale_end": round(params.scale_end, 6),
            "ease": params.ease,
            "key_count": 0,
            "line_count": 0,
            "font_size_scale": 1.0,
            "font_file": None,
        },
    )


def build(ctx):
    params = ctx.params
    title = params.title.strip()
    subtitle = params.subtitle.strip()
    kicker = params.kicker.strip()
    if not (title or subtitle or kicker):
        return _fallback(
            params,
            title,
            subtitle,
            kicker,
            "No title, subtitle or kicker text was provided; the opening title "
            "was skipped. Supply at least one text parameter to generate the card.",
        )
    span = ctx.window
    if span is None:
        span = FrameRange(
            start=params.start_frame,
            end=params.start_frame + params.duration_frames,
        )
    if span.length < 2:
        raise ValueError(
            "graphics.opening_title requires an overlay span of at least two frames"
        )
    fade = params.fade_frames
    if fade > 0 and span.length < 2 * fade + 1:
        raise ValueError(
            f"fade_frames={fade} requires an opening title span of at least "
            f"{2 * fade + 1} frames; shorten the fade or extend the selection"
        )
    font = font_file_token(ctx, "graphics.font_file")
    title_color = token_text(
        ctx, "graphics.title_color", "#FFFFFF", "title.color", "brand.text"
    )
    subtitle_color = token_text(
        ctx, "graphics.subtitle_color", "#D8E2F2", "subtitle.color", "brand.secondary"
    )
    accent_color = token_text(
        ctx, "graphics.accent_color", "#FFD166", "accent.color", "brand.accent"
    )
    fill = token_text(
        ctx, "graphics.card_fill", "#0B1220E0", "card.fill", "brand.background"
    )
    box = (0.08, 0.31, 0.84, 0.38)
    padding = 0.045
    specs = []
    if kicker:
        specs.append(
            (
                kicker,
                {
                    "size": 0.038,
                    "color": accent_color,
                    "weight": "bold",
                    "align": "center",
                    "leading": 1.15,
                },
            )
        )
    if title:
        specs.append(
            (
                title,
                {
                    "size": 0.125,
                    "color": title_color,
                    "weight": "bold",
                    "align": "center",
                    "leading": 1.12,
                },
            )
        )
    if subtitle:
        specs.append(
            (
                subtitle,
                {
                    "size": 0.052,
                    "color": subtitle_color,
                    "weight": "regular",
                    "align": "center",
                    "leading": 1.25,
                },
            )
        )
    lines, fit_scale = _fit_lines(ctx, specs, box, padding, font)
    line_count = sum(len(line.text.split("\n")) for line in lines)
    card = Card(
        box=box,
        radius=0.045,
        fill=fill,
        border=accent_color,
        border_width=0.003,
        padding=padding,
        lines=lines,
    )
    stem = sanitize_id(ctx.instance_id, "graphics")
    asset_id = f"{stem}-card"
    clip_id = f"{stem}-clip"
    asset = Asset(id=asset_id, kind="card", card=card)
    keys = []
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
                Key(channel="opacity", frame=span.length - 1, value=0.0, ease="linear"),
            ]
        )
    keys.extend(
        [
            Key(
                channel="scale",
                frame=0,
                value=params.scale_start,
                ease=params.ease,
            ),
            Key(
                channel="scale",
                frame=span.length - 1,
                value=params.scale_end,
                ease="linear",
            ),
        ]
    )
    picture = Picture(
        x=0.5,
        y=0.5,
        scale=params.scale_start,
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
                "Peek at the opening fade, settled title and final fade to confirm "
                "legibility, timing and contrast over the underlying picture."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        ),
    )
    metadata = {
        "fallback": False,
        "title": title,
        "subtitle": subtitle,
        "kicker": kicker,
        "track": track_id,
        "track_created": track_created,
        "clip_id": clip_id,
        "clip_ids": [clip_id],
        "asset_id": asset_id,
        "asset_ids": [asset_id],
        "span": span.model_dump(mode="json"),
        "fade_frames": fade,
        "scale_start": round(params.scale_start, 6),
        "scale_end": round(params.scale_end, 6),
        "ease": params.ease,
        "key_count": len(keys),
        "line_count": line_count,
        "font_size_scale": round(fit_scale, 4),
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
