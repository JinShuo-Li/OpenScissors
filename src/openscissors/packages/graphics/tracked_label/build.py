"""Build an animated label card that follows a tracked subject clip."""

from openscissors.component_support import (
    add_card_lines,
    asset_register_ops,
    ensure_overlay_track,
    font_file_token,
    parse_track_points,
    plan_overlay_clips,
    sanitize_id,
    single_clip,
    smooth_track_points,
    token_text,
    track_clip_centers,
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
        raise ValueError("Tracked label card box is too small for its padding")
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
        "Tracked label text does not fit inside the card; shorten the label or sublabel"
    )


def _stored_points(raw):
    if not isinstance(raw, list):
        raise ValueError("Existing track points must be a list of [frame, x, y] triples")
    points = []
    for index, item in enumerate(raw):
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise ValueError(
                f"Existing track points[{index}] must be a [frame, x, y] triple"
            )
        points.append({"frame": item[0], "x": item[1], "y": item[2]})
    return points


def _fallback(
    params,
    label,
    sublabel,
    reason,
    *,
    target_clip=None,
    target_track=None,
    point_source=None,
    point_count=0,
    lost_at=None,
    segments=(),
    raw_track=(),
):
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
                details={
                    "component": "graphics.tracked_label",
                    "target_clip": target_clip,
                    "target_track": target_track,
                    "lost_at": lost_at,
                    "point_count": point_count,
                },
            ),
        ),
        metadata={
            "fallback": True,
            "label": label,
            "sublabel": sublabel,
            "point_source": point_source,
            "point_count": point_count,
            "key_count": 0,
            "lost_at": lost_at,
            "target_clip": target_clip,
            "target_track": target_track,
            "track": None,
            "track_created": False,
            "clip_id": None,
            "clip_ids": [],
            "asset_id": None,
            "asset_ids": [],
            "span": None,
            "offset": [round(params.offset_x, 6), round(params.offset_y, 6)],
            "smoothed": bool(params.smoothing_frames),
            "smoothing_frames": params.smoothing_frames,
            "raw_point_count": len(raw_track),
            "segments": list(segments),
            "track_points": [list(item) for item in raw_track],
            "line_count": 0,
            "font_size_scale": 1.0,
            "font_file": None,
        },
    )


def build(ctx):
    params = ctx.params
    label = params.label.strip()
    sublabel = params.sublabel.strip()
    if not (label or sublabel):
        return _fallback(
            params,
            label,
            sublabel,
            "No label or sublabel text was provided; the tracked label was skipped. "
            "Supply at least one text parameter to generate the card.",
        )
    target_track, target_clip = single_clip(
        ctx,
        roles=("subject", "clip", "target"),
        input_key="clip",
        label="label target video clip",
        kind="video",
    )
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    if "track" in ctx.inputs:
        points = parse_track_points(ctx, target_clip, ctx.inputs["track"], "inputs.track")
        point_source = "manual"
        lost_at = None
        segments = []
    elif (
        ctx.existing is not None
        and existing_meta.get("target_clip") == target_clip.id
        and isinstance(existing_meta.get("track_points"), list)
    ):
        points = parse_track_points(
            ctx,
            target_clip,
            _stored_points(existing_meta["track_points"]),
            "existing track points",
        )
        point_source = existing_meta.get("point_source", "manual")
        if not isinstance(point_source, str):
            point_source = "manual"
        lost_at = existing_meta.get("lost_at")
        if lost_at is not None and (isinstance(lost_at, bool) or not isinstance(lost_at, int)):
            lost_at = None
        segments = existing_meta.get("segments") or []
        if not isinstance(segments, list):
            segments = []
    else:
        asset = ctx.project.asset(target_clip.asset)
        if asset.kind != "media":
            raise ValueError(
                "graphics.tracked_label requires a recorded media clip for automatic "
                "tracking, or provide inputs.track points"
            )
        points, result = track_clip_centers(
            ctx,
            target_track,
            target_clip,
            params.region,
            params.sampling_step,
            params.weighting,
        )
        point_source = "tracking"
        lost_at = result.get("lost_at")
        segments = result.get("segments") or []
    raw_track = [
        [int(frame), round(float(x), 6), round(float(y), 6)]
        for frame, x, y in points
    ]
    if not points:
        return _fallback(
            params,
            label,
            sublabel,
            "No tracking points were produced for this clip; supply inputs.track or "
            "run tracking with a different region.",
            target_clip=target_clip.id,
            target_track=target_track.id,
            point_source=point_source,
            point_count=0,
            lost_at=lost_at,
            segments=segments,
            raw_track=raw_track,
        )
    if params.smoothing_frames:
        points = smooth_track_points(points, params.smoothing_frames)
    span_end = target_clip.span.end
    if point_source == "tracking" and lost_at is not None and segments:
        segment_end = segments[0].get("end") if isinstance(segments[0], dict) else None
        if isinstance(segment_end, int) and not isinstance(segment_end, bool):
            span_end = min(span_end, segment_end)
    span_end = max(span_end, target_clip.span.start + points[-1][0] + 1)
    span = FrameRange(start=target_clip.span.start, end=span_end)
    if span.length < 2:
        return _fallback(
            params,
            label,
            sublabel,
            "The tracked range is shorter than two frames; supply additional "
            "inputs.track points or select a longer target clip.",
            target_clip=target_clip.id,
            target_track=target_track.id,
            point_source=point_source,
            point_count=len(points),
            lost_at=lost_at,
            segments=segments,
            raw_track=raw_track,
        )
    mapped = []
    new_keys = []
    for frame, x, y in points:
        px = x + params.offset_x
        py = y + params.offset_y
        mapped.append((frame, px, py))
        new_keys.append(Key(channel="x", frame=frame, value=px, ease="linear"))
        new_keys.append(Key(channel="y", frame=frame, value=py, ease="linear"))
    font = font_file_token(ctx, "graphics.font_file")
    label_color = token_text(
        ctx, "graphics.title_color", "#FFFFFF", "title.color", "brand.text"
    )
    sublabel_color = token_text(
        ctx, "graphics.subtitle_color", "#D8E2F2", "subtitle.color", "brand.secondary"
    )
    accent_color = token_text(
        ctx, "graphics.accent_color", "#FFD166", "accent.color", "brand.accent"
    )
    fill = token_text(
        ctx,
        "graphics.label_fill",
        "#101827E6",
        "graphics.card_fill",
        "card.fill",
    )
    box = (0.22, 0.405, 0.56, 0.19)
    padding = 0.03
    specs = []
    if label:
        specs.append(
            (
                label,
                {
                    "size": 0.055,
                    "color": label_color,
                    "weight": "bold",
                    "align": "center",
                    "leading": 1.12,
                },
            )
        )
    if sublabel:
        specs.append(
            (
                sublabel,
                {
                    "size": 0.032,
                    "color": sublabel_color,
                    "weight": "regular",
                    "align": "center",
                    "leading": 1.2,
                },
            )
        )
    lines, fit_scale = _fit_lines(ctx, specs, box, padding, font)
    line_count = sum(len(line.text.split("\n")) for line in lines)
    card = Card(
        box=box,
        radius=0.035,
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
    picture = Picture(
        x=mapped[0][1],
        y=mapped[0][2],
        scale=1.0,
        opacity=1.0,
        fit="contain",
        keys=tuple(new_keys),
    )
    clip = Clip(id=clip_id, asset=asset_id, span=span, picture=picture)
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
    hints = []
    fallback = lost_at is not None
    if fallback:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    f"Tracking was lost at frame {lost_at}; the label clip and keys "
                    f"cover the tracked range {span.start}-{span.end} only. Supply "
                    "inputs.track with resume points or trim the target clip."
                ),
                commands=("inspect peek", "inspect sheet"),
                fallback=True,
                details={
                    "lost_at": lost_at,
                    "target_clip": target_clip.id,
                    "target_track": target_track.id,
                    "span": span.model_dump(mode="json"),
                    "point_count": len(points),
                },
            )
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the start, middle and end of the tracked range to confirm the "
                "label remains centered on the subject without drifting or covering "
                "the face."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        )
    )
    metadata = {
        "fallback": fallback,
        "label": label,
        "sublabel": sublabel,
        "point_source": point_source,
        "point_count": len(points),
        "key_count": len(new_keys),
        "lost_at": lost_at,
        "target_clip": target_clip.id,
        "target_track": target_track.id,
        "track": track_id,
        "track_created": track_created,
        "clip_id": clip_id,
        "clip_ids": [clip_id],
        "asset_id": asset_id,
        "asset_ids": [asset_id],
        "span": span.model_dump(mode="json"),
        "offset": [round(params.offset_x, 6), round(params.offset_y, 6)],
        "smoothed": bool(params.smoothing_frames),
        "smoothing_frames": params.smoothing_frames,
        "raw_point_count": len(raw_track),
        "segments": segments,
        "track_points": raw_track,
        "line_count": line_count,
        "font_size_scale": round(fit_scale, 4),
        "font_file": font,
    }
    return Proposal(
        operations=tuple(asset_ops + track_ops + clip_ops),
        generated=tuple(asset_owned + track_owned + clip_owned),
        tasks=(),
        affected=(span,),
        hints=tuple(hints),
        metadata=metadata,
    )
