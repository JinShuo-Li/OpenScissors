"""Apply validated mastering settings to the sequence master bus."""

from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Mixdown
from openscissors.sound import Mix
from openscissors.timing import FrameRange

_EQ_LIMIT_DB = 24.0
_GAIN_MIN_DB = -100.0
_GAIN_MAX_DB = 48.0


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    current = seq.master
    prefix = f"sequences/{seq.id}/master"
    base_gain = float(ctx.original(f"{prefix}/gain_db", current.gain_db))
    raw_eq = ctx.original(f"{prefix}/eq", list(current.eq))
    base_eq = [float(item) for item in raw_eq]
    if len(base_eq) != 3:
        raise ValueError(f"Sequence {seq.id} master EQ must contain three bands")
    target_gain = round(base_gain + params.gain_db, 6)
    if not _GAIN_MIN_DB <= target_gain <= _GAIN_MAX_DB:
        raise ValueError(
            f"Master gain_db {target_gain} dB is outside the supported range "
            f"{_GAIN_MIN_DB:g}..{_GAIN_MAX_DB:g} dB"
        )
    trims = (params.eq_low_db, params.eq_presence_db, params.eq_high_db)
    raw_targets = [base_eq[index] + trims[index] for index in range(3)]
    target_eq = tuple(round(value, 6) for value in raw_targets)
    for band, value in zip(("low", "presence", "high"), target_eq, strict=True):
        if not -_EQ_LIMIT_DB <= value <= _EQ_LIMIT_DB:
            raise ValueError(
                f"Master {band} EQ {value} dB is outside the supported range "
                f"-{_EQ_LIMIT_DB:g}..{_EQ_LIMIT_DB:g} dB"
            )
    target_lufs = params.target_lufs
    if target_lufs is not None and not -70.0 <= float(target_lufs) <= -5.0:
        raise ValueError("target_lufs must lie between -70 and -5 LUFS")
    new_master = Mix.model_validate(
        {
            **current.model_dump(mode="json"),
            "gain_db": target_gain,
            "compress": params.compress,
            "limit": params.limit,
            "eq": list(target_eq),
        }
    )
    operations = []
    changed = []
    if new_master.gain_db != current.gain_db:
        changed.append("gain_db")
    if new_master.compress != current.compress:
        changed.append("compress")
    if new_master.limit != current.limit:
        changed.append("limit")
    if tuple(new_master.eq) != current.eq:
        changed.append("eq")
    if seq.lufs != target_lufs:
        changed.append("lufs")
    if new_master != current or seq.lufs != target_lufs:
        operations.append(
            Mixdown(
                sequence=seq.id,
                settings=new_master,
                lufs=target_lufs,
            )
        )
    hints = []
    if changed:
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Measure rendered loudness and true peak against the target before "
                    "release; loudnorm on the sequence graph uses the sequence LUFS value."
                ),
                commands=("inspect measure", "inspect listen", "inspect plan"),
                range=(
                    FrameRange(start=0, end=seq.duration_frames)
                    if seq.duration_frames > 0
                    else None
                ),
            )
        )
    else:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "Master bus settings and loudness target already match the request; "
                    "no values changed."
                ),
                commands=("inspect measure", "query timeline"),
            )
        )
    if target_lufs is not None and target_lufs > -9.0:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    f"Loudness target {target_lufs} LUFS is very hot for typical dialogue "
                    "and music; verify true peak and dynamics after rendering."
                ),
                commands=("inspect measure",),
                details={"target_lufs": target_lufs, "true_peak_limit_db": -1.5},
            )
        )
    affected = (
        (FrameRange(start=0, end=seq.duration_frames),) if seq.duration_frames > 0 else ()
    )
    generated = [
        ctx.own(f"{prefix}/gain_db", None),
        ctx.own(f"{prefix}/compress", None),
        ctx.own(f"{prefix}/limit", None),
        ctx.own(f"{prefix}/eq", None),
        ctx.own(f"sequences/{seq.id}/lufs", None),
    ]
    metadata = {
        "sequence": seq.id,
        "target_lufs": target_lufs,
        "previous_lufs": seq.lufs,
        "master_gain_db": new_master.gain_db,
        "master_compress": new_master.compress,
        "master_limit": new_master.limit,
        "master_eq": list(new_master.eq),
        "base_gain_db": base_gain,
        "base_eq": base_eq,
        "gain_trim_db": params.gain_db,
        "eq_trim_db": [
            params.eq_low_db,
            params.eq_presence_db,
            params.eq_high_db,
        ],
        "changed_fields": sorted(changed),
        "loudness_normalized": target_lufs is not None,
        "loudness_valid": target_lufs is None or -70.0 <= target_lufs <= -5.0,
        "fallback": False,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
