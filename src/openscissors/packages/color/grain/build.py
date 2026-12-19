"""Apply deterministic monochrome film grain to selected video clips."""

from openscissors.component_support import resolve_clips_for_ref
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Visual
from openscissors.timing import FrameRange

_MAX_SEED = 2147483647
_SEED_STRIDE = 104729
_DEFAULT_GRAIN_SEED = 0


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


def _seed_for(index: int, base: int) -> int:
    if index == 0:
        return int(base)
    seed = (int(base) + index * _SEED_STRIDE) % _MAX_SEED
    if not 0 <= seed <= _MAX_SEED:
        raise ValueError("Generated grain seed is outside the supported range")
    return int(seed)


def build(ctx):
    params = ctx.params
    component = ctx.manifest.id
    seq = ctx.sequence
    targets = _targets(ctx, component)
    operations = []
    generated = []
    affected = []
    entries = []
    seeds = {}
    for index, (track, clip) in enumerate(targets):
        prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}/picture"
        grain_path = prefix + "/grain"
        seed_path = prefix + "/grain_seed"
        owned = ctx.existing_paths()
        if grain_path not in owned and abs(clip.picture.grain) > 1e-12:
            raise ValueError(
                f"Clip {clip.id} already has picture grain not owned by this component; "
                "remove it or detach the existing instance first"
            )
        if seed_path not in owned and clip.picture.grain_seed != _DEFAULT_GRAIN_SEED:
            raise ValueError(
                f"Clip {clip.id} already has a picture grain_seed not owned by this "
                "component; remove it or detach the existing instance first"
            )
        seed = _seed_for(index, params.seed)
        picture = clip.picture.model_copy(
            update={"grain": params.amount, "grain_seed": seed}
        )
        operations.append(
            Visual(
                sequence=seq.id,
                track=track.id,
                clip_id=clip.id,
                settings=picture,
            )
        )
        generated.append(ctx.own(grain_path, params.amount))
        generated.append(ctx.own(seed_path, seed))
        affected.append(clip.span)
        seeds[clip.id] = seed
        entries.append(
            {
                "clip": clip.id,
                "track": track.id,
                "asset": clip.asset,
                "amount": params.amount,
                "seed": seed,
            }
        )
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Evaluate grain at final output scale and confirm it suits the clip's "
                "texture; each clip keeps its own editable grain and deterministic seed."
            ),
            commands=("inspect peek", "inspect sheet", "inspect scopes"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
            details={"amount": params.amount, "seeds": seeds},
        ),
    )
    metadata = {
        "target_count": len(targets),
        "clip_ids": [clip.id for _, clip in targets],
        "amount": params.amount,
        "seed": params.seed,
        "seeds": seeds,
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
