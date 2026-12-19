"""Magnify a normalized source region in a synchronized rounded inset."""

from openscissors.component_support import (
    ensure_overlay_track,
    parse_region,
    plan_overlay_clips,
    resolve_clips_for_ref,
    sanitize_id,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.effects import Picture, Shadow
from openscissors.model import Asset, Clip

MAIN_ROLES = ("main", "source", "presenter", "clip", "target")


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


def _quad(box):
    x, y, width, height = box
    return (
        (round(x, 6), round(y, 6)),
        (round(x + width, 6), round(y, 6)),
        (round(x + width, 6), round(y + height, 6)),
        (round(x, 6), round(y + height, 6)),
    )


def _normalized_box(raw):
    bx, by, bw, bh = parse_region(raw, "box")
    if bx + bw > 1.0:
        bw = round(1.0 - bx, 6)
    if by + bh > 1.0:
        bh = round(1.0 - by, 6)
    if bw <= 0 or bh <= 0:
        raise ValueError("Inset box must have positive width and height inside the frame")
    return (bx, by, bw, bh)


def _region_fit(ctx, region_raw, box, source_aspect):
    region = parse_region(region_raw, "region")
    rx, ry, rw, rh = region
    left, top = round(rx, 6), round(ry, 6)
    right, bottom = round(min(1.0, rx + rw), 6), round(min(1.0, ry + rh), 6)
    if right <= left or bottom <= top:
        raise ValueError("Detail region must have positive width and height inside the frame")
    crop = (left, top, right, bottom)
    box_aspect = (box[2] * ctx.sequence.width) / (box[3] * ctx.sequence.height)
    region_aspect = source_aspect * (rw / rh)
    if abs(region_aspect / box_aspect - 1.0) > ctx.params.aspect_tolerance + 1e-12:
        raise ValueError(
            f"detail_magnifier region aspect {region_aspect:.4f} does not match inset box "
            f"aspect {box_aspect:.4f} within tolerance {ctx.params.aspect_tolerance}"
        )
    return crop, region, region_aspect, box_aspect


def _find_clip(ctx, clip_id):
    if not isinstance(clip_id, str):
        return None
    for track in ctx.sequence.tracks:
        for clip in track.clips:
            if clip.id == clip_id:
                return track, clip
    return None


def _one(ctx, ref, label):
    if not isinstance(ref, str) or not ref:
        raise ValueError(f"detail_magnifier {label} must be a clip, track or asset ID")
    pairs = resolve_clips_for_ref(ctx, ref, label, kind="video")
    if len(pairs) != 1:
        raise ValueError(
            f"detail_magnifier {label} must resolve to exactly one video clip; found {len(pairs)}"
        )
    return pairs[0]


def _explicit_main(ctx):
    for role in MAIN_ROLES:
        if role in ctx.selection.roles:
            return _one(ctx, ctx.selection.roles[role], f"role {role}")
    for key in ("main", "clip"):
        if key in ctx.inputs:
            return _one(ctx, ctx.inputs[key], f"inputs.{key}")
    return None


def _resolve_targets(ctx, metadata):
    detail_ref = None
    detail_label = None
    if "detail" in ctx.selection.roles:
        detail_ref = ctx.selection.roles["detail"]
        detail_label = "role detail"
    elif "detail" in ctx.inputs:
        detail_ref = ctx.inputs["detail"]
        detail_label = "inputs.detail"
    has_explicit = (
        detail_ref is not None
        or any(role in ctx.selection.roles for role in MAIN_ROLES)
        or any(key in ctx.inputs for key in ("main", "clip"))
    )
    if not has_explicit and ctx.existing is not None:
        if metadata.get("mode") == "transform":
            detail = _find_clip(ctx, metadata.get("detail_clip") or metadata.get("clip"))
            main = _find_clip(ctx, metadata.get("main_clip"))
            if detail is not None:
                if main is not None and main[1].id == detail[1].id:
                    raise ValueError(
                        "detail_magnifier detail clip and main clip must be distinct clips"
                    )
                return "transform", detail, main
        if metadata.get("mode") == "overlay":
            main = _find_clip(ctx, metadata.get("main_clip") or metadata.get("source_clip"))
            if main is not None:
                return "overlay", main, None
    if detail_ref is not None:
        detail = _one(ctx, detail_ref, detail_label)
        main = _explicit_main(ctx)
        if main is None:
            pairs = ctx.clips(kind="video")
            others = [
                pair
                for pair in pairs
                if not (pair[0].id == detail[0].id and pair[1].id == detail[1].id)
            ]
            if len(others) == 1:
                main = others[0]
            elif len(others) == 0:
                main = None
            else:
                raise ValueError(
                    "detail_magnifier with an existing detail target accepts at most one other "
                    "selected main clip; select one main clip or set the main role/input"
                )
        if main is not None and main[1].id == detail[1].id:
            raise ValueError(
                "detail_magnifier detail clip and main clip must be distinct clips"
            )
        return "transform", detail, main
    main = _explicit_main(ctx)
    if main is not None:
        return "overlay", main, None
    pairs = ctx.clips(kind="video")
    if len(pairs) == 1:
        return "overlay", pairs[0], None
    raise ValueError(
        "detail_magnifier requires exactly one selected main video clip (or roles main/source/"
        "presenter/clip/target, inputs.main, inputs.clip), or roles detail/inputs.detail to "
        f"transform an existing second clip; found {len(pairs)} selected clips"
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


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    old_meta = ctx.existing.metadata if ctx.existing is not None else {}
    mode, primary, secondary = _resolve_targets(ctx, old_meta)
    box = _normalized_box(params.box)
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

    if mode == "transform":
        detail_track, detail_clip = primary
        main_pair = secondary
        detail_asset = ctx.project.asset(detail_clip.asset) if not detail_clip.nested else None
        source_aspect = (
            _source_aspect(detail_asset, seq)
            if detail_asset is not None
            else seq.width / seq.height
        )
        crop, region, region_aspect, box_aspect = _region_fit(
            ctx, params.region, box, source_aspect
        )
        updates = {
            "crop": crop,
            "corners": _quad(box),
            "corner_radius": params.corner_radius,
        }
        owned = ["crop", "corners", "corner_radius"]
        if shadow is not None:
            updates["drop_shadow"] = shadow
            owned.append("drop_shadow")
        picture = detail_clip.picture.model_copy(update=updates)
        operations.append(
            Visual(
                sequence=seq.id,
                track=detail_track.id,
                clip_id=detail_clip.id,
                settings=picture,
            )
        )
        prefix = (
            f"sequences/{seq.id}/tracks/{detail_track.id}/clips/{detail_clip.id}/picture"
        )
        for field in owned:
            generated.append(ctx.own(f"{prefix}/{field}", None))
        clip_id = detail_clip.id
        track_id = detail_track.id
        track_created = False
        main_clip_id = main_pair[1].id if main_pair is not None else None
        main_track_id = main_pair[0].id if main_pair is not None else None
        source_clip = None
        span = detail_clip.span
        asset_id = detail_clip.asset
        mapping = None
    else:
        main_track, main_clip = primary
        asset_id = main_clip.asset
        main_asset = ctx.project.asset(asset_id) if not main_clip.nested else None
        source_aspect = (
            _source_aspect(main_asset, seq)
            if main_asset is not None
            else seq.width / seq.height
        )
        crop, region, region_aspect, box_aspect = _region_fit(
            ctx, params.region, box, source_aspect
        )
        updates = {
            "crop": crop,
            "corners": _quad(box),
            "corner_radius": params.corner_radius,
            "fit": "cover",
        }
        if shadow is not None:
            updates["drop_shadow"] = shadow
        picture = Picture().model_copy(update=updates)
        old_clip = old_meta.get("clip") if old_meta.get("mode") == "overlay" else None
        allowed_old = {old_clip} if isinstance(old_clip, str) else set()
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
            role_names=("detail_track", "magnifier", "overlay", "graphics"),
            default_track="DetailMagnifier",
        )
        if track_id == main_track.id:
            raise ValueError(
                "detail_magnifier overlay clip would overlap its source clip on track "
                f"{track_id}; choose another overlay track or detach the conflicting track"
            )
        clip_id = _unique_clip_id(
            ctx,
            f"{sanitize_id(ctx.instance_id, 'detail')}-detail",
            allowed_old,
            {main_clip.id},
        )
        overlay_clip = Clip(
            id=clip_id,
            asset=asset_id,
            span=main_clip.span,
            source_in=main_clip.source_in,
            rate=main_clip.rate,
            end_rate=main_clip.end_rate,
            interpolation=main_clip.interpolation,
            nested=main_clip.nested,
            picture=picture,
            enabled=main_clip.enabled,
        )
        clip_ops, clip_owned = plan_overlay_clips(
            ctx,
            track_id,
            [overlay_clip],
            old_clip_ids=[old_clip] if isinstance(old_clip, str) else [],
        )
        operations.extend(track_ops + clip_ops)
        generated.extend(track_owned + clip_owned)
        main_clip_id = main_clip.id
        main_track_id = main_track.id
        source_clip = main_clip.id
        span = main_clip.span
        mapping = {
            "source_in": str(main_clip.source_in),
            "rate": str(main_clip.rate),
            "end_rate": str(main_clip.end_rate) if main_clip.end_rate is not None else None,
            "interpolation": main_clip.interpolation,
            "nested": main_clip.nested,
        }

    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at the magnifier across the clip to confirm the region stays synchronized "
                "and the inset box and rounded shadow do not obscure important picture."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=span,
        ),
    )
    metadata = {
        "mode": mode,
        "clip": clip_id,
        "detail_clip": clip_id,
        "track": track_id,
        "track_created": track_created,
        "main_clip": main_clip_id,
        "main_track": main_track_id,
        "source_clip": source_clip,
        "asset": asset_id,
        "span": [span.start, span.end],
        "mapping": mapping,
        "region": [round(value, 6) for value in region],
        "box": [round(value, 6) for value in box],
        "crop": [round(value, 6) for value in crop],
        "corners": [[round(x, 6), round(y, 6)] for x, y in _quad(box)],
        "corner_radius": params.corner_radius,
        "shadow": params.shadow,
        "source_aspect": round(source_aspect, 6),
        "region_aspect": round(region_aspect, 6),
        "box_aspect": round(box_aspect, 6),
        "aspect_tolerance": params.aspect_tolerance,
        "clip_ids": [clip_id],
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
