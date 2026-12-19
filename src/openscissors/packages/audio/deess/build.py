"""Enable de-essing and high-shelf attenuation on selected audio track mixes."""

from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Mixdown
from openscissors.sound import Mix
from openscissors.timing import FrameRange

_HIGH_FLOOR_DB = -24.0


def _clip_bounds(track, window):
    spans = []
    for clip in track.clips:
        span = clip.span
        if window is not None:
            overlap = span.intersect(window)
            if overlap is None:
                continue
            span = overlap
        spans.append(span)
    if not spans:
        return None
    return FrameRange(
        start=min(span.start for span in spans),
        end=max(span.end for span in spans),
    )


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    tracks = ctx.tracks(kind="audio")
    if not tracks:
        raise ValueError("audio.deess requires at least one selected audio track")
    operations = []
    generated = []
    results = []
    hints = []
    affected = []
    changed_union = set()
    locked = 0
    for track in tracks:
        if track.locked:
            locked += 1
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=f"Skipped locked audio track {track.id}.",
                    commands=("inspect plan",),
                    fallback=True,
                    details={"track": track.id},
                )
            )
            continue
        prefix = f"sequences/{seq.id}/tracks/{track.id}/mix"
        base_deess = bool(ctx.original(f"{prefix}/deess", track.mix.deess))
        raw_eq = ctx.original(f"{prefix}/eq", list(track.mix.eq))
        base_eq = [float(item) for item in raw_eq]
        if len(base_eq) != 3:
            raise ValueError(f"Track {track.id} mix EQ must contain three bands")
        raw_high = round(base_eq[2] - params.attenuation_db, 6)
        target_high = max(_HIGH_FLOOR_DB, raw_high)
        target_eq = (base_eq[0], base_eq[1], target_high)
        target_deess = True
        new_mix = Mix.model_validate(
            {
                **track.mix.model_dump(mode="json"),
                "deess": target_deess,
                "eq": list(target_eq),
            }
        )
        changed = []
        if new_mix.deess != track.mix.deess:
            changed.append("deess")
        if tuple(new_mix.eq) != track.mix.eq:
            changed.append("eq")
        if new_mix != track.mix:
            operations.append(
                Mixdown(
                    sequence=seq.id,
                    track=track.id,
                    settings=new_mix,
                    muted=track.muted,
                    duck_by=track.duck_by,
                )
            )
        generated.extend(
            [
                ctx.own(f"{prefix}/deess", None),
                ctx.own(f"{prefix}/eq", None),
            ]
        )
        bounds = _clip_bounds(track, ctx.window)
        if bounds is not None:
            affected.append(bounds)
        changed_union.update(changed)
        results.append(
            {
                "track": track.id,
                "previous": {
                    "deess": track.mix.deess,
                    "eq": list(track.mix.eq),
                },
                "deess": new_mix.deess,
                "eq": list(new_mix.eq),
                "low_shelf_db": new_mix.eq[0],
                "presence_db": new_mix.eq[1],
                "high_shelf_db": new_mix.eq[2],
                "clamped": abs(target_high - raw_high) > 1e-9,
                "base_deess": base_deess,
                "changed_fields": sorted(changed),
            }
        )
    applied_ids = [item["track"] for item in results]
    fallback = bool(locked)
    if results and not changed_union:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "De-essing and the requested high-shelf attenuation were already applied "
                    "to the selected tracks; no mix values changed."
                ),
                commands=("query timeline", "inspect listen"),
                details={"tracks": applied_ids},
            )
        )
    elif results:
        bounds = None
        if affected:
            bounds = FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            )
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Listen to sibilant consonants in solo to confirm the de-esser reduces "
                    "harshness without lisping; adjust attenuation_db if needed."
                ),
                commands=(
                    "inspect listen --solo " + applied_ids[0],
                    "inspect measure",
                    "inspect plan",
                ),
                range=bounds,
            )
        )
    metadata = {
        "target_count": len(tracks),
        "applied_count": len(results),
        "changed_count": sum(1 for item in results if item["changed_fields"]),
        "skipped_locked": locked,
        "fallback": fallback,
        "tracks": applied_ids,
        "deess": bool(results),
        "attenuation_db": params.attenuation_db,
        "changed_fields": sorted(changed_union),
        "results": results,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
