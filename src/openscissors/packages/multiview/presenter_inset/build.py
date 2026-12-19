"""Reframe a presenter clip as a rounded, bordered or shadowed inset."""

from fractions import Fraction

from openscissors.component_support import (
    asset_register_ops,
    ensure_overlay_track,
    parse_region,
    parse_seconds,
    plan_overlay_clips,
    sanitize_id,
    single_clip,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Card, Picture, Shadow
from openscissors.model import Asset, Clip
from openscissors.timing import FrameRange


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


def _normalized_box(raw):
    box = parse_region(raw, "box")
    bx, by, bw, bh = box
    if bx + bw > 1.0:
        bw = round(1.0 - bx, 6)
    if by + bh > 1.0:
        bh = round(1.0 - by, 6)
    if bw <= 0 or bh <= 0:
        raise ValueError("Inset box must have positive width and height inside the frame")
    return (bx, by, bw, bh)


def _inset_picture(ctx, base, box, crop):
    params = ctx.params
    center_x = round(box[0] + box[2] / 2.0, 6)
    center_y = round(box[1] + box[3] / 2.0, 6)
    scale = round(max(box[2], box[3]), 6)
    shadow = (
        Shadow(
            color=params.shadow_color,
            offset=(params.shadow_offset[0], params.shadow_offset[1]),
            blur=params.shadow_blur,
        )
        if params.shadow
        else None
    )
    return base.model_copy(
        update={
            "crop": crop,
            "corners": _quad(box),
            "x": center_x,
            "y": center_y,
            "scale": scale,
            "corner_radius": params.corner_radius,
            "drop_shadow": shadow,
        }
    )


def _unique_clip_id(ctx, base, allowed_old, extra=()):
    forbidden = set(extra)
    for track in ctx.sequence.tracks:
        for clip in track.clips:
            if clip.id not in allowed_old:
                forbidden.add(clip.id)
    candidate = base
    index = 2
    while candidate in forbidden:
        candidate = f"{base}-{index}"
        index += 1
    return candidate


def _stored_clip(ctx, metadata):
    clip_id = metadata.get("clip")
    if not isinstance(clip_id, str):
        return None
    for track in ctx.sequence.tracks:
        for clip in track.clips:
            if clip.id == clip_id:
                return track, clip
    return None


def _matches_clip_or_track(ctx, ref):
    return any(
        track.id == ref or clip.id == ref or clip.asset == ref
        for track in ctx.sequence.tracks
        for clip in track.clips
    ) or any(track.id == ref for track in ctx.sequence.tracks)


def _parse_overlay_input(ctx, metadata, override=None):
    existing = ctx.existing is not None
    stored_overlay = existing and metadata.get("mode") == "overlay"
    if override is not None:
        raw_asset = override
    elif "asset" in ctx.inputs:
        raw_asset = ctx.inputs["asset"]
    else:
        raw_asset = metadata.get("input_asset")
    if not isinstance(raw_asset, str) or not raw_asset:
        raise ValueError(
            "presenter_inset overlay mode requires inputs.asset naming a registered video asset"
        )
    try:
        asset = ctx.project.asset(raw_asset)
    except ValueError:
        raise ValueError(f"Unknown presenter asset: {raw_asset}") from None
    if "video" not in asset.streams:
        raise ValueError(f"Presenter asset {raw_asset} has no video stream")
    seq = ctx.sequence
    if "source_in" in ctx.inputs and "source_in_frames" in ctx.inputs:
        raise ValueError("inputs cannot set both source_in and source_in_frames")
    if "source_in_frames" in ctx.inputs:
        frames = ctx.inputs["source_in_frames"]
        if isinstance(frames, bool) or not isinstance(frames, int) or frames < 0:
            raise ValueError("inputs.source_in_frames must be a non-negative integer")
        source_in = Fraction(frames, 1) / seq.fps
        source = "inputs"
    elif "source_in" in ctx.inputs:
        source_in = parse_seconds(ctx.inputs["source_in"], "inputs.source_in")
        if source_in < 0:
            raise ValueError("inputs.source_in must not be negative")
        source = "inputs"
    elif stored_overlay and override is None:
        source_in = parse_seconds(metadata.get("source_in", "0"), "source_in")
        if source_in < 0:
            raise ValueError("Stored source_in must not be negative")
        source = "stored"
    else:
        source_in = Fraction(0)
        source = "inputs"
    if (
        asset.kind == "media"
        and asset.duration is not None
        and source_in >= asset.duration
    ):
        raise ValueError(
            f"Source_in {source_in}s is at or past asset duration {asset.duration}s"
        )
    if ctx.window is not None:
        span = ctx.window
    elif stored_overlay and override is None:
        raw_span = metadata.get("span")
        if not (
            isinstance(raw_span, list)
            and len(raw_span) == 2
            and all(isinstance(item, int) and not isinstance(item, bool) for item in raw_span)
        ):
            raise ValueError("Stored overlay span is missing or invalid; reapply with a range")
        span = FrameRange(start=raw_span[0], end=raw_span[1])
    else:
        span = FrameRange(start=0, end=seq.duration_frames)
    if span.end <= span.start:
        raise ValueError(
            "presenter_inset requires a non-empty timeline span or selection range to overlay an asset"
        )
    return asset, span, source_in, source


def _resolve_target(ctx, metadata):
    roles = ("presenter", "inset", "clip", "target")
    has_role = any(role in ctx.selection.roles for role in roles)
    clip_key = (
        "presenter"
        if "presenter" in ctx.inputs
        else ("clip" if "clip" in ctx.inputs else None)
    )
    if "asset" in ctx.inputs and not has_role:
        asset, span, source_in, source = _parse_overlay_input(ctx, metadata)
        return "overlay", asset, span, source_in, source
    if has_role or clip_key is not None:
        if clip_key == "presenter" and not has_role:
            raw = ctx.inputs.get("presenter")
            if isinstance(raw, str) and not _matches_clip_or_track(ctx, raw):
                try:
                    ctx.project.asset(raw)
                except ValueError:
                    pass
                else:
                    asset, span, source_in, source = _parse_overlay_input(
                        ctx, metadata, raw
                    )
                    return "overlay", asset, span, source_in, source
        track, clip = single_clip(
            ctx,
            roles=roles,
            input_key=clip_key,
            label="presenter clip",
            kind="video",
        )
        return "transform", (track, clip), clip.span, None, "selection"
    if ctx.existing is not None and metadata.get("mode") == "overlay":
        asset, span, source_in, source = _parse_overlay_input(ctx, metadata)
        return "overlay", asset, span, source_in, source
    if ctx.existing is not None and metadata.get("mode") == "transform":
        found = _stored_clip(ctx, metadata)
        if found is not None:
            track, clip = found
            return "transform", (track, clip), clip.span, None, "stored"
    pairs = ctx.clips(kind="video")
    if len(pairs) == 1:
        track, clip = pairs[0]
        return "transform", (track, clip), clip.span, None, "selection"
    if not pairs and len(ctx.selection.assets) == 1:
        asset, span, source_in, source = _parse_overlay_input(
            ctx, metadata, ctx.selection.assets[0]
        )
        return "overlay", asset, span, source_in, "selection"
    raise ValueError(
        "presenter_inset requires one presenter video clip (selection, roles presenter/inset/clip/target, "
        "inputs.clip or inputs.presenter) or inputs.asset to overlay a registered asset"
    )


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    old_meta = ctx.existing.metadata if ctx.existing is not None else {}
    mode, target, span, source_in, input_source = _resolve_target(ctx, old_meta)
    box = _normalized_box(params.box)
    bx, by, bw, bh = box
    target_aspect = (bw * seq.width) / (bh * seq.height)
    center_x = round(bx + bw / 2.0, 6)
    center_y = round(by + bh / 2.0, 6)
    operations = []
    generated = []

    old_inset_clip = old_meta.get("clip") if old_meta.get("mode") == "overlay" else None
    old_border_clip = old_meta.get("border_clip")
    allowed_old = {
        item for item in (old_inset_clip, old_border_clip) if isinstance(item, str)
    }
    used_ids: set[str] = set()

    if mode == "transform":
        track, clip = target
        asset = ctx.project.asset(clip.asset)
        source_aspect = _source_aspect(asset, seq)
        crop = _cover_crop(
            source_aspect, target_aspect, params.focus[0], params.focus[1]
        )
        picture = _inset_picture(ctx, clip.picture, box, crop)
        operations.append(
            Visual(sequence=seq.id, track=track.id, clip_id=clip.id, settings=picture)
        )
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture"
        for field in (
            "crop",
            "corners",
            "x",
            "y",
            "scale",
            "corner_radius",
            "drop_shadow",
        ):
            generated.append(ctx.own(f"{prefix}/{field}", None))
        clip_id = clip.id
        track_id = track.id
        track_created = False
        source_clip = clip.id
        input_asset = None
    else:
        asset, span, source_in, input_source = target, span, source_in, input_source
        source_aspect = _source_aspect(asset, seq)
        crop = _cover_crop(
            source_aspect, target_aspect, params.focus[0], params.focus[1]
        )
        picture = _inset_picture(ctx, Picture(), box, crop)
        stored_track = (
            old_meta.get("track")
            if old_meta.get("mode") == "overlay"
            and isinstance(old_meta.get("track"), str)
            else None
        )
        track_id, track_created, track_ops, track_owned = ensure_overlay_track(
            ctx,
            existing_track=stored_track,
            existing_track_created=bool(old_meta.get("track_created", False)),
            role_names=("inset_track", "presenter_track", "overlay", "graphics"),
            default_track="PresenterInset",
        )
        stem = sanitize_id(ctx.instance_id, "inset")
        clip_id = _unique_clip_id(ctx, f"{stem}-inset", allowed_old)
        used_ids.add(clip_id)
        inset_clip = Clip(
            id=clip_id,
            asset=asset.id,
            span=span,
            source_in=source_in,
            picture=picture,
        )
        clip_ops, clip_owned = plan_overlay_clips(
            ctx,
            track_id,
            [inset_clip],
            old_clip_ids=[old_inset_clip] if isinstance(old_inset_clip, str) else [],
        )
        operations.extend(track_ops + clip_ops)
        generated.extend(track_owned + clip_owned)
        source_clip = None
        input_asset = asset.id

    border_clip_id = None
    border_asset_id = None
    border_track_id = None
    border_track_created = False
    if params.border_width > 0:
        card_radius = round(
            min(
                0.5,
                params.corner_radius
                * min(box[2] * seq.width, box[3] * seq.height)
                / min(seq.width, seq.height),
            ),
            6,
        )
        border_card = Card(
            box=box,
            radius=card_radius,
            fill="#00000000",
            border=params.border_color,
            border_width=params.border_width,
            padding=0.0,
            lines=(),
        )
        border_asset_id = sanitize_id(f"{ctx.instance_id}-border-card", "inset")
        border_asset = Asset(id=border_asset_id, kind="card", card=border_card)
        asset_ops, asset_owned = asset_register_ops(ctx, [border_asset])
        stored_border_track = (
            old_meta.get("border_track")
            if isinstance(old_meta.get("border_track"), str)
            else None
        )
        (
            border_track_id,
            border_track_created,
            border_track_ops,
            border_track_owned,
        ) = ensure_overlay_track(
            ctx,
            existing_track=stored_border_track,
            existing_track_created=bool(old_meta.get("border_track_created", False)),
            role_names=("border_track", "inset_border"),
            default_track="InsetBorder",
        )
        border_clip_id = _unique_clip_id(
            ctx,
            f"{sanitize_id(ctx.instance_id, 'inset')}-border-clip",
            allowed_old,
            used_ids,
        )
        used_ids.add(border_clip_id)
        border_clip = Clip(
            id=border_clip_id,
            asset=border_asset_id,
            span=span,
            picture=Picture(),
        )
        border_clip_ops, border_clip_owned = plan_overlay_clips(
            ctx,
            border_track_id,
            [border_clip],
            old_clip_ids=[old_border_clip] if isinstance(old_border_clip, str) else [],
        )
        operations.extend(asset_ops + border_track_ops + border_clip_ops)
        generated.extend(asset_owned + border_track_owned + border_clip_owned)

    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the inset edges and subject framing to confirm the cover crop, corner "
                "radius, border and shadow read cleanly; all fields remain ordinary editable picture and clip data."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        ),
    )
    metadata = {
        "mode": mode,
        "clip": clip_id,
        "track": track_id,
        "source_clip": source_clip,
        "input_asset": input_asset,
        "input_source": input_source,
        "span": [span.start, span.end],
        "source_in": str(source_in) if mode == "overlay" else None,
        "box": [round(value, 6) for value in box],
        "center": [center_x, center_y],
        "size": [round(bw, 6), round(bh, 6)],
        "crop": [round(value, 6) for value in crop],
        "corners": [[round(x, 6), round(y, 6)] for x, y in _quad(box)],
        "corner_radius": params.corner_radius,
        "source_aspect": round(source_aspect, 6),
        "shadow": params.shadow,
        "border": bool(params.border_width > 0),
        "border_width": params.border_width,
        "border_clip": border_clip_id,
        "border_asset": border_asset_id,
        "border_track": border_track_id,
        "border_track_created": border_track_created,
        "track_created": track_created,
        "fallback": False,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=(span,),
        hints=hints,
        metadata=metadata,
    )
