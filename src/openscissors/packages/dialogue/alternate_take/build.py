"""Replace selected timeline slots with alternate takes and editable offsets."""

from fractions import Fraction

from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Replace


def _parse_takes(ctx, targets):
    inputs = ctx.inputs
    raw = None
    source = None
    for key in ("takes", "take", "alternate", "alternates"):
        if key in inputs:
            raw = inputs[key]
            source = key
            break
    if raw is None and ctx.existing is not None and not inputs:
        stored = (ctx.existing.metadata or {}).get("takes")
        if isinstance(stored, list):
            raw = stored
            source = "existing-instance"
    if raw is None:
        raise ValueError(
            "dialogue.alternate_take requires inputs.takes, inputs.take or inputs.alternate"
        )
    if isinstance(raw, str):
        entries = [{"asset": raw}]
    elif isinstance(raw, dict):
        entries = [raw]
    elif isinstance(raw, list):
        if not raw:
            raise ValueError("inputs.takes must not be empty")
        entries = []
        for item in raw:
            if isinstance(item, str):
                entries.append({"asset": item})
            elif isinstance(item, dict):
                entries.append(item)
            else:
                raise ValueError("Each alternate take entry must be an asset ID or object")
    else:
        raise ValueError("inputs.takes must be an asset ID, object or list")
    takes = []
    for index, entry in enumerate(entries):
        allowed = {"asset", "offset_ms", "label"}
        unknown = sorted(set(entry) - allowed)
        if unknown:
            raise ValueError(f"Unknown take field: {unknown[0]}")
        asset = entry.get("asset")
        if not isinstance(asset, str) or not asset:
            raise ValueError(f"Take {index} requires a non-empty asset ID")
        offset = entry.get("offset_ms", 0)
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise ValueError(f"Take {index} offset_ms must be an integer")
        if not -600000 <= offset <= 600000:
            raise ValueError(f"Take {index} offset_ms is outside the supported range")
        takes.append(
            {
                "asset": asset,
                "offset_ms": offset,
                "label": entry.get("label"),
                "index": index,
            }
        )
    if len(takes) == 1 and len(targets) == 1:
        mapping = takes
    elif len(takes) == len(targets):
        mapping = takes
    else:
        raise ValueError(
            f"Provide one alternate take per selected clip: {len(targets)} clips need "
            f"{len(targets)} takes (or exactly one take for one clip), got {len(takes)} from inputs.{source}"
        )
    return mapping


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    project = ctx.project
    stored_meta = ctx.existing.metadata or {} if ctx.existing is not None else {}
    kind = ctx.inputs.get("kind", stored_meta.get("kind", "video"))
    if kind not in ("video", "audio"):
        raise ValueError("inputs.kind must be video or audio")
    role_clips = []
    for role in ("target", "take", "clip"):
        if role in ctx.selection.roles:
            ref = ctx.selection.roles[role]
            for track in seq.tracks:
                if track.id == ref:
                    role_clips.extend((track, clip) for clip in track.clips)
                for clip in track.clips:
                    if clip.id == ref:
                        role_clips.append((track, clip))
            break
    if role_clips:
        seen = set()
        targets = []
        for track, clip in role_clips:
            if clip.id not in seen:
                seen.add(clip.id)
                targets.append((track, clip))
    else:
        targets = ctx.clips(kind=kind)
    targets = sorted(
        targets, key=lambda pair: (pair[1].span.start, pair[0].id, pair[1].id)
    )
    if not targets:
        raise ValueError(
            f"dialogue.alternate_take requires at least one selected {kind} clip"
        )
    takes = _parse_takes(ctx, targets)
    operations = []
    generated = []
    affected = []
    replacements = []
    hints = []
    for (track, clip), take in zip(targets, takes, strict=True):
        if clip.nested:
            raise ValueError(
                f"Clip {clip.id} references a nested sequence; replace an ordinary media clip"
            )
        asset_id = take["asset"]
        try:
            asset = project.asset(asset_id)
        except ValueError:
            raise ValueError(f"Unknown alternate take asset: {asset_id}") from None
        if kind not in asset.streams:
            raise ValueError(
                f"Asset {asset_id} has no {kind} stream for track {track.id}"
            )
        offset = Fraction(params.offset_ms + take["offset_ms"], 1000)
        new_source_in = clip.source_in + offset
        if new_source_in < 0:
            raise ValueError(
                f"Alternate take offset moves source_in before zero for clip {clip.id} "
                f"({new_source_in}s); adjust offset_ms"
            )
        if asset.kind == "media" and asset.duration is not None:
            old_end = clip.map_time(clip.span.end, fps)
            new_end = old_end + offset
            low, high = sorted((new_source_in, new_end))
            if low < 0 or high > asset.duration:
                raise ValueError(
                    f"Alternate take {asset_id} is shorter than the slot for clip {clip.id}: "
                    f"needs source up to {float(high):.3f}s but asset is {float(asset.duration):.3f}s; "
                    "trim the slot or provide a longer take"
                )
        operation = Replace(
            sequence=seq.id,
            track=track.id,
            clip_id=clip.id,
            asset=asset_id,
            source_in=new_source_in,
        )
        operations.append(operation)
        base = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}"
        generated.append(ctx.own(f"{base}/asset", asset_id))
        generated.append(ctx.own(f"{base}/source_in", None))
        affected.append(clip.span)
        replacements.append(
            {
                "clip": clip.id,
                "track": track.id,
                "previous_asset": clip.asset,
                "asset": asset_id,
                "previous_source_in": str(clip.source_in),
                "source_in": str(new_source_in),
                "offset_ms": params.offset_ms + take["offset_ms"],
                "take_index": take["index"],
                "span": clip.span.model_dump(mode="json"),
            }
        )
        if asset is ctx.project.asset(clip.asset):
            hints.append(
                InspectionHint(
                    kind="review",
                    reason=f"Alternate take for {clip.id} resolves to the same asset as the current clip.",
                    commands=("inspect compare", "inspect peek"),
                    details={"clip": clip.id, "asset": asset_id},
                )
            )
    if affected:
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Check lip sync and continuity around each replacement; offsets can be "
                    "adjusted per take with update or directly on source_in."
                ),
                commands=("inspect compare", "inspect sheet"),
                range=span_bounding(affected),
            )
        )
    metadata = {
        "replacements": replacements,
        "replacement_count": len(replacements),
        "applied_count": len(replacements),
        "take_count": len(replacements),
        "target_count": len(targets),
        "offset_ms": params.offset_ms,
        "kind": kind,
        "clips": [item["clip"] for item in replacements],
        "assets": [item["asset"] for item in replacements],
        "takes": [
            {
                "asset": take["asset"],
                "offset_ms": take["offset_ms"],
                "label": take["label"],
            }
            for take in takes
        ],
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )


def span_bounding(spans):
    from openscissors.timing import FrameRange

    return FrameRange(
        start=min(span.start for span in spans), end=max(span.end for span in spans)
    )
