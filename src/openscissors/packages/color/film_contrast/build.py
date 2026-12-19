"""Compose a filmic S-curve with existing clip grade curves."""

from openscissors.component_support import resolve_clips_for_ref
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.timing import FrameRange

_EPS = 1e-9


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _targets(ctx, component: str):
    roles = ctx.selection.roles
    inputs = ctx.inputs

    def collect(raw, label):
        if isinstance(raw, str):
            refs = [raw]
        elif isinstance(raw, (list, tuple)):
            if not raw:
                raise ValueError(f"{label} must not be empty")
            refs = list(raw)
        else:
            raise ValueError(f"{label} must be a clip, track or asset ID or a list of them")
        pairs = []
        for item in refs:
            if not isinstance(item, str) or not item:
                raise ValueError(f"Each entry in {label} must be a non-empty ID string")
            pairs.extend(
                resolve_clips_for_ref(ctx, item, f"{label} clip", kind="video")
            )
        return pairs

    role_key = next((key for key in ("targets", "target") if key in roles), None)
    input_key = next((key for key in ("targets", "target") if key in inputs), None)
    if role_key is not None:
        pairs = collect(roles[role_key], f"role {role_key}")
    elif input_key is not None:
        pairs = collect(inputs[input_key], f"inputs.{input_key}")
    else:
        pairs = ctx.clips(kind="video")
    seen = set()
    unique = []
    for track, clip in pairs:
        if clip.id in seen:
            continue
        seen.add(clip.id)
        unique.append((track, clip))
    if ctx.window is not None:
        unique = [
            (track, clip)
            for track, clip in unique
            if clip.span.start < ctx.window.end and clip.span.end > ctx.window.start
        ]
        if not unique:
            raise ValueError(
                f"{component} target clips do not overlap the selected temporal range"
            )
    unique.sort(key=lambda pair: (pair[1].span.start, pair[0].id, pair[1].id))
    if not unique:
        raise ValueError(
            f"{component} requires at least one selected video clip for its target set"
        )
    return unique


def _interp(points, x: float) -> float:
    if not points:
        return x
    if len(points) == 1:
        return points[0][1]
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        if x <= x1:
            if x1 == x0:
                return y1
            t = (x - x0) / (x1 - x0)
            return y0 + t * (y1 - y0)
    return points[-1][1]


def _film_points(params):
    black = params.toe_lift
    white = 1.0 - params.shoulder_rolloff
    low = black + (0.25 - black) * (1.0 - 0.6 * params.strength)
    high = 0.75 + (white - 0.75) * (0.6 * params.strength)
    anchors = (
        (0.0, black),
        (0.25, low),
        (0.5, 0.5),
        (0.75, high),
        (1.0, white),
    )
    return tuple((round(x, 6), round(y, 6)) for x, y in anchors)


def _validate_existing(points, clip_id: str):
    for x, y in points:
        if x < -_EPS or x > 1.0 + _EPS or y < -_EPS or y > 1.0 + _EPS:
            raise ValueError(
                f"Existing grade curve on clip {clip_id} contains a point outside [0, 1]"
            )
    if any(a[0] >= b[0] for a, b in zip(points, points[1:], strict=False)):
        raise ValueError(
            f"Existing grade curve on clip {clip_id} must have strictly increasing inputs"
        )


def _compose(existing, film):
    if not existing:
        return film
    candidates = {0.0, 1.0}
    for x, _ in existing:
        candidates.add(x)
    film_targets = [x for x, _ in film]
    for (x0, y0), (x1, y1) in zip(existing, existing[1:], strict=False):
        if abs(y1 - y0) <= 1e-12:
            continue
        for target in film_targets:
            fraction = (target - y0) / (y1 - y0)
            if -_EPS <= fraction <= 1.0 + _EPS:
                x = x0 + _clamp(fraction, 0.0, 1.0) * (x1 - x0)
                if -_EPS <= x <= 1.0 + _EPS:
                    candidates.add(_clamp(x, 0.0, 1.0))
    points = []
    for x in sorted(candidates):
        y = _interp(film, _interp(existing, x))
        rx = round(_clamp(x, 0.0, 1.0), 6)
        ry = round(_clamp(y, 0.0, 1.0), 6)
        if points and rx <= points[-1][0]:
            continue
        points.append((rx, ry))
    if len(points) < 2:
        raise ValueError("Composed film contrast curve collapsed to fewer than two points")
    return tuple(points)


def _nondecreasing(points) -> bool:
    return all(
        right[1] >= left[1] - 1e-6
        for left, right in zip(points, points[1:], strict=False)
    )


def _existing_curve(ctx, prefix: str, clip) -> tuple[tuple[float, float], ...]:
    raw = ctx.original(prefix + "/curve", None)
    if raw is None:
        return tuple((float(x), float(y)) for x, y in clip.picture.grade.curve)
    points = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(
                f"Stored grade curve on clip {clip.id} is malformed; detach the instance first"
            )
        points.append((float(item[0]), float(item[1])))
    return tuple(points)


def _baseline_saturation(ctx, prefix: str, clip) -> float:
    raw = ctx.original(prefix + "/saturation", None)
    return float(clip.picture.grade.saturation if raw is None else raw)


def build(ctx):
    params = ctx.params
    component = ctx.manifest.id
    seq = ctx.sequence
    targets = _targets(ctx, component)
    film = _film_points(params)
    identity_curve = (
        params.strength == 0.0
        and params.toe_lift == 0.0
        and params.shoulder_rolloff == 0.0
    )
    operations = []
    generated = []
    affected = []
    entries = []
    hints = []
    changed_any = False
    for track, clip in targets:
        clip_prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}"
        grade_prefix = clip_prefix + "/picture/grade"
        curve_path = grade_prefix + "/curve"
        saturation_path = grade_prefix + "/saturation"
        old_owned = ctx.existing_paths()
        existing = _existing_curve(ctx, grade_prefix, clip)
        _validate_existing(existing, clip.id)
        base_saturation = _baseline_saturation(ctx, grade_prefix, clip)
        if identity_curve:
            final_curve = existing
            curve_changed = False
        else:
            final_curve = _compose(existing, film)
            base_pairs = [
                [round(float(x), 6), round(float(y), 6)] for x, y in existing
            ]
            final_pairs = [[float(x), float(y)] for x, y in final_curve]
            curve_changed = final_pairs != base_pairs
        if params.saturation == 1.0:
            final_saturation = base_saturation
            saturation_changed = False
        else:
            final_saturation = round(
                _clamp(base_saturation * params.saturation, 0.0, 8.0), 6
            )
            saturation_changed = abs(final_saturation - base_saturation) > _EPS
        if not curve_changed and not saturation_changed:
            entries.append(
                {
                    "clip": clip.id,
                    "track": track.id,
                    "asset": clip.asset,
                    "existing_curve_points": len(existing),
                    "curve_point_count": len(final_curve),
                    "curve": [[float(x), float(y)] for x, y in final_curve],
                    "curve_changed": False,
                    "curve_monotonic": _nondecreasing(final_curve)
                    if final_curve
                    else True,
                    "base_saturation": round(base_saturation, 6),
                    "saturation": round(final_saturation, 6),
                    "saturation_changed": False,
                    "strength": params.strength,
                    "toe_lift": params.toe_lift,
                    "shoulder_rolloff": params.shoulder_rolloff,
                    "saturation_factor": params.saturation,
                }
            )
            continue
        grade_updates = {}
        if curve_changed:
            grade_updates["curve"] = final_curve
        elif curve_path in old_owned:
            grade_updates["curve"] = existing
        if saturation_changed:
            grade_updates["saturation"] = final_saturation
        elif saturation_path in old_owned:
            grade_updates["saturation"] = round(base_saturation, 6)
        new_grade = clip.picture.grade.model_copy(update=grade_updates)
        picture = clip.picture.model_copy(update={"grade": new_grade})
        operations.append(
            Visual(
                sequence=seq.id,
                track=track.id,
                clip_id=clip.id,
                settings=picture,
            )
        )
        if curve_changed:
            generated.append(ctx.own(curve_path, [list(point) for point in final_curve]))
        if saturation_changed:
            generated.append(ctx.own(saturation_path, final_saturation))
        affected.append(clip.span)
        monotonic = _nondecreasing(final_curve) if final_curve else True
        entries.append(
            {
                "clip": clip.id,
                "track": track.id,
                "asset": clip.asset,
                "existing_curve_points": len(existing),
                "curve_point_count": len(final_curve),
                "curve": [[float(x), float(y)] for x, y in final_curve],
                "curve_changed": curve_changed,
                "curve_monotonic": monotonic,
                "base_saturation": round(base_saturation, 6),
                "saturation": round(final_saturation, 6),
                "saturation_changed": saturation_changed,
                "strength": params.strength,
                "toe_lift": params.toe_lift,
                "shoulder_rolloff": params.shoulder_rolloff,
                "saturation_factor": params.saturation,
            }
        )
        changed_any = True
        if not monotonic:
            hints.append(
                InspectionHint(
                    kind="review",
                    reason=(
                        f"Existing grade curve on clip {clip.id} is non-monotonic; the "
                        "composed film curve preserves its tone reversals. Verify the look "
                        "or reset the curve before adding contrast."
                    ),
                    commands=("inspect scopes", "inspect peek"),
                    range=clip.span,
                    details={"clip": clip.id, "existing_curve_points": len(existing)},
                )
            )
    metadata = {
        "target_count": len(targets),
        "changed_count": sum(
            1 for entry in entries if entry["curve_changed"] or entry["saturation_changed"]
        ),
        "clip_ids": [clip.id for _, clip in targets],
        "curve_composed": any(entry["curve_changed"] for entry in entries),
        "curve_point_count": max(
            (entry["curve_point_count"] for entry in entries), default=0
        ),
        "curve_monotonic": all(entry["curve_monotonic"] for entry in entries),
        "saturation_changed": any(entry["saturation_changed"] for entry in entries),
        "strength": params.strength,
        "toe_lift": params.toe_lift,
        "shoulder_rolloff": params.shoulder_rolloff,
        "saturation": params.saturation,
        "targets": entries,
        "fallback": not changed_any,
    }
    if changed_any:
        range_span = FrameRange(
            start=min(span.start for span in affected),
            end=max(span.end for span in affected),
        )
        hints.insert(
            0,
            InspectionHint(
                kind="inspect",
                reason=(
                    "Compare shadows, midtones and highlights before and after the film "
                    "curve; the generated grade.curve values are ordinary editable fields."
                ),
                commands=("inspect compare", "inspect scopes", "inspect sheet"),
                range=range_span,
                details={
                    "clips": [clip.id for _, clip in targets],
                    "strength": params.strength,
                    "saturation": params.saturation,
                },
            ),
        )
    else:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "The selected film contrast settings leave every target unchanged; "
                    "adjust strength, toe_lift, shoulder_rolloff or saturation."
                ),
                commands=("inspect scopes", "inspect plan"),
                fallback=True,
                details={"clips": [clip.id for _, clip in targets]},
            )
        )
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
