"""Add editable highlight halation to selected video clips."""

from openscissors.component_support import resolve_clips_for_ref
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.timing import FrameRange

_DEFAULT_THRESHOLD = 0.75
_DEFAULT_RADIUS = 0.012
_EPS = 1e-12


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


def build(ctx):
    params = ctx.params
    component = ctx.manifest.id
    seq = ctx.sequence
    targets = _targets(ctx, component)
    operations = []
    generated = []
    affected = []
    entries = []
    for track, clip in targets:
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture"
        amount_path = prefix + "/halation"
        threshold_path = prefix + "/halation_threshold"
        radius_path = prefix + "/halation_radius"
        owned = ctx.existing_paths()
        unowned = []
        if amount_path not in owned and abs(clip.picture.halation) > _EPS:
            unowned.append("halation")
        if (
            threshold_path not in owned
            and abs(clip.picture.halation_threshold - _DEFAULT_THRESHOLD) > _EPS
        ):
            unowned.append("halation_threshold")
        if (
            radius_path not in owned
            and abs(clip.picture.halation_radius - _DEFAULT_RADIUS) > _EPS
        ):
            unowned.append("halation_radius")
        if unowned:
            raise ValueError(
                f"Clip {clip.id} already has unowned halation picture fields "
                f"({', '.join(unowned)}); remove them or detach the existing "
                "instance first"
            )
        picture = clip.picture.model_copy(
            update={
                "halation": params.amount,
                "halation_threshold": params.threshold,
                "halation_radius": params.radius,
            }
        )
        operations.append(
            Visual(
                sequence=seq.id,
                track=track.id,
                clip_id=clip.id,
                settings=picture,
            )
        )
        generated.append(ctx.own(amount_path, params.amount))
        generated.append(ctx.own(threshold_path, params.threshold))
        generated.append(ctx.own(radius_path, params.radius))
        affected.append(clip.span)
        entries.append(
            {
                "clip": clip.id,
                "track": track.id,
                "asset": clip.asset,
                "amount": params.amount,
                "threshold": params.threshold,
                "radius": params.radius,
            }
        )
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Check bright windows, practicals and skin highlights for a natural red-orange "
                "halo; amount, threshold and radius stay editable on each clip."
            ),
            commands=("inspect compare", "inspect scopes", "inspect peek"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
            details={
                "amount": params.amount,
                "threshold": params.threshold,
                "radius": params.radius,
            },
        ),
    )
    metadata = {
        "target_count": len(targets),
        "clip_ids": [clip.id for _, clip in targets],
        "amount": params.amount,
        "threshold": params.threshold,
        "radius": params.radius,
        "targets": entries,
        "fallback": False,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=hints,
        metadata=metadata,
    )
