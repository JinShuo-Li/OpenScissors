"""Apply dialogue cleanup settings to selected audio track mixes."""

from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Mixdown
from openscissors.sound import Mix
from openscissors.timing import FrameRange

_EQ_LIMIT = 24.0


def _clamp_eq(value: float) -> float:
    return max(-_EQ_LIMIT, min(_EQ_LIMIT, round(float(value), 6)))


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
        raise ValueError("audio.cleanup requires at least one selected audio track")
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
        base_highpass = int(ctx.original(f"{prefix}/highpass", track.mix.highpass))
        base_denoise = bool(ctx.original(f"{prefix}/denoise", track.mix.denoise))
        raw_eq = ctx.original(f"{prefix}/eq", list(track.mix.eq))
        base_eq = [float(item) for item in raw_eq]
        if len(base_eq) != 3:
            raise ValueError(f"Track {track.id} mix EQ must contain three bands")
        target_highpass = max(base_highpass, params.highpass_hz)
        target_denoise = base_denoise or params.denoise
        adjustments = (params.low_eq_db, params.presence_eq_db, params.high_eq_db)
        raw_targets = [base_eq[index] + adjustments[index] for index in range(3)]
        target_eq = tuple(_clamp_eq(value) for value in raw_targets)
        clamped = any(
            abs(target - round(raw, 6)) > 1e-9
            for target, raw in zip(target_eq, raw_targets, strict=True)
        )
        new_mix = Mix.model_validate(
            {
                **track.mix.model_dump(mode="json"),
                "highpass": target_highpass,
                "denoise": target_denoise,
                "eq": list(target_eq),
            }
        )
        changed = []
        if new_mix.highpass != track.mix.highpass:
            changed.append("highpass")
        if new_mix.denoise != track.mix.denoise:
            changed.append("denoise")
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
                ctx.own(f"{prefix}/highpass", None),
                ctx.own(f"{prefix}/denoise", None),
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
                    "highpass": track.mix.highpass,
                    "denoise": track.mix.denoise,
                    "eq": list(track.mix.eq),
                },
                "highpass": new_mix.highpass,
                "denoise": new_mix.denoise,
                "eq": list(new_mix.eq),
                "clamped_eq": clamped,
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
                    "Selected track mixes already meet the cleanup settings; no mix values "
                    "changed. Adjust the preset or parameters to alter filtering."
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
                    "Listen to cleaned dialogue in solo for rumble removal, hiss tail and "
                    "natural presence; strong high-pass or denoise settings can thin speech."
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
        "highpass_hz": params.highpass_hz,
        "denoise": params.denoise,
        "eq_adjustments": [
            params.low_eq_db,
            params.presence_eq_db,
            params.high_eq_db,
        ],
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
