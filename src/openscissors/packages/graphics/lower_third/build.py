"""Build a lower-left name and role panel with slide and fade keys."""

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
        raise ValueError("Lower-third card box is too small for its padding")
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
        "Lower-third text does not fit inside the card; shorten the name or role "
        "or extend the selection duration"
    )


def _resolve_span(ctx, params):
    if ctx.window is not None:
        return ctx.window
    if params.start_frame is not None:
        return FrameRange(
            start=params.start_frame,
            end=params.start_frame + params.duration_frames,
        )
    pairs = ctx.clips(kind="video")
    if pairs:
        track, clip = min(
            pairs, key=lambda pair: (pair[1].span.start, pair[0].id, pair[1].id)
        )
        end = min(clip.span.end, clip.span.start + params.duration_frames)
        if end - clip.span.start < 2:
            raise ValueError(
                f"Selected clip {clip.id} on track {track.id} is too short for a "
                "lower third; extend the clip or set start_frame and duration_frames"
            )
        return FrameRange(start=clip.span.start, end=end)
    return FrameRange(start=0, end=params.duration_frames)


def _fallback(params, name, role, reason):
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
                details={"component": "graphics.lower_third"},
            ),
        ),
        metadata={
            "fallback": True,
            "name": name,
            "role": role,
            "track": None,
            "track_created": False,
            "clip_id": None,
            "clip_ids": [],
            "asset_id": None,
            "asset_ids": [],
            "span": None,
            "slide_frames": params.slide_frames,
            "fade_frames": params.fade_frames,
            "slide_distance": round(params.slide_distance, 6),
            "key_count": 0,
            "line_count": 0,
            "font_size_scale": 1.0,
            "font_file": None,
        },
    )


def build(ctx):
    params = ctx.params
    name = params.name.strip()
    role = params.role.strip()
    if not (name or role):
        return _fallback(
            params,
            name,
            role,
            "No name or role text was provided; the lower third was skipped. "
            "Supply at least one text parameter to generate the panel.",
        )
    span = _resolve_span(ctx, params)
    if span.length < 2:
        raise ValueError(
            "graphics.lower_third requires an overlay span of at least two frames"
        )
    fade = params.fade_frames
    slide = params.slide_frames
    if fade > 0 and span.length < 2 * fade + 1:
        raise ValueError(
            f"fade_frames={fade} requires a lower third span of at least "
            f"{2 * fade + 1} frames; shorten the fade or extend the selection"
        )
    if slide > 0 and slide >= span.length:
        raise ValueError(
            f"slide_frames={slide} must be shorter than the lower third span of "
            f"{span.length} frames"
        )
    font = font_file_token(ctx, "graphics.font_file")
    name_color = token_text(
        ctx, "graphics.title_color", "#FFFFFF", "title.color", "brand.text"
    )
    role_color = token_text(
        ctx, "graphics.subtitle_color", "#D8E2F2", "subtitle.color", "brand.secondary"
    )
    accent_color = token_text(
        ctx, "graphics.accent_color", "#FFD166", "accent.color", "brand.accent"
    )
    fill = token_text(
        ctx, "graphics.card_fill", "#0B1220E0", "card.fill", "brand.background"
    )
    box = (0.055, 0.72, 0.56, 0.21)
    padding = 0.03
    specs = []
    if name:
        specs.append(
            (
                name,
                {
                    "size": 0.075,
                    "color": name_color,
                    "weight": "bold",
                    "align": "left",
                    "leading": 1.12,
                },
            )
        )
    if role:
        specs.append(
            (
                role,
                {
                    "size": 0.043,
                    "color": role_color,
                    "weight": "regular",
                    "align": "left",
                    "leading": 1.2,
                },
            )
        )
    lines, fit_scale = _fit_lines(ctx, specs, box, padding, font)
    line_count = sum(len(line.text.split("\n")) for line in lines)
    card = Card(
        box=box,
        radius=0.03,
        fill=fill,
        border=accent_color,
        border_width=0.004,
        padding=padding,
        lines=lines,
    )
    stem = sanitize_id(ctx.instance_id, "graphics")
    asset_id = f"{stem}-card"
    clip_id = f"{stem}-clip"
    asset = Asset(id=asset_id, kind="card", card=card)
    keys = []
    if slide > 0:
        keys.extend(
            [
                Key(
                    channel="x",
                    frame=0,
                    value=0.5 - params.slide_distance,
                    ease="out",
                ),
                Key(channel="x", frame=slide, value=0.5, ease="linear"),
            ]
        )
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
    picture = Picture(
        x=0.5,
        y=0.5,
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
                "Peek at the slide-in, settled panel and fade-out over the lower-left "
                "picture area to confirm the name remains readable and unobstructed."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        ),
    )
    metadata = {
        "fallback": False,
        "name": name,
        "role": role,
        "track": track_id,
        "track_created": track_created,
        "clip_id": clip_id,
        "clip_ids": [clip_id],
        "asset_id": asset_id,
        "asset_ids": [asset_id],
        "span": span.model_dump(mode="json"),
        "slide_frames": slide,
        "fade_frames": fade,
        "slide_distance": round(params.slide_distance, 6),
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
