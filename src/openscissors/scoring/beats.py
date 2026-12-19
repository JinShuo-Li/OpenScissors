"""Observed beats in recordings are distinct from authored score beats.

An authored beat is a musical position interpreted through the meter and tempo
maps.  An observed beat is a source-time fact attached to a recording asset and
mapped through the project's existing clip time maps.  The two are never
silently interchanged: converting an observed beat requires the recording's
source mapping, and moving, retiming or replacing a clip changes only the
observed mapping.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Literal, Self

from pydantic import Field, model_validator

from ..model import Id, Observation, Project
from ..observations import locate_observation
from ..timing import Rational, Record
from .clock import MusicalClock


class AuthoredBeat(Record):
    kind: Literal["authored"] = "authored"
    position: Rational = Field(ge=0)
    bar: int | None = Field(default=None, ge=0)
    beat: int | None = Field(default=None, ge=1)
    label: str = ""

    @model_validator(mode="after")
    def check_bar(self) -> Self:
        if self.beat is not None and self.bar is None:
            raise ValueError("An authored beat number requires a bar number")
        return self


class ObservedBeat(Record):
    kind: Literal["observed"] = "observed"
    observation_id: Id
    asset: Id
    source_seconds: Rational = Field(ge=0)
    confidence: float | None = Field(default=None, ge=0, le=1)
    provider: str = "manual"
    version: str = "1"
    settings: str = ""
    fingerprint: str | None = None
    manual: bool = False
    label: str = ""

    @classmethod
    def from_observation(cls, observation: Observation) -> ObservedBeat:
        if observation.kind != "beat":
            raise ValueError(
                f"Observation {observation.id} is {observation.kind}, not a beat observation"
            )
        return cls(
            observation_id=observation.id,
            asset=observation.asset,
            source_seconds=observation.start,
            confidence=observation.confidence,
            provider=observation.provider,
            version=observation.version,
            settings=observation.settings,
            fingerprint=observation.fingerprint,
            manual=observation.manual,
            label=observation.text,
        )


class BeatLocation(Record):
    """Resolved beat on the shared picture clock."""

    kind: Literal["authored", "observed"]
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    sample: int = Field(ge=0)
    position: Rational | None = Field(default=None, ge=0)
    bar: int | None = Field(default=None, ge=0)
    asset: Id | None = None
    observation_id: Id | None = None
    clip_id: Id | None = None
    source_seconds: Rational | None = Field(default=None, ge=0)
    occurrence_index: int | None = None
    label: str = ""


def authored_beat_location(beat: AuthoredBeat, clock: MusicalClock) -> BeatLocation:
    """Resolve an authored score beat through the meter and tempo maps."""
    if not isinstance(beat, AuthoredBeat):
        raise ValueError(
            "Authored beat location requires an AuthoredBeat; observed beats are "
            "recording facts and must use observed_beat_location"
        )
    point = clock.position_time_point(beat.position)
    bar = beat.bar if beat.bar is not None else clock.meter.bar_for_position(beat.position)
    return BeatLocation(
        kind="authored",
        seconds=point.seconds,
        frame=point.frame,
        sample=point.sample,
        position=point.position,
        bar=bar,
        label=beat.label,
    )


def observed_beat_location(
    project: Project,
    beat: ObservedBeat,
    *,
    sequence: str = "main",
    clip_id: str | None = None,
    occurrence: int | None = None,
) -> BeatLocation:
    """Map an observed recording beat through the clip's exact source time map."""
    if not isinstance(beat, ObservedBeat):
        raise ValueError(
            "Observed beat location requires an ObservedBeat; authored score beats "
            "are resolved with authored_beat_location"
        )
    observation = next(
        (item for item in project.observations if item.id == beat.observation_id), None
    )
    if observation is None:
        raise ValueError(f"Unknown observation: {beat.observation_id}")
    if observation.kind != "beat":
        raise ValueError(f"Observation {observation.id} is not a beat observation")
    if observation.asset != beat.asset:
        raise ValueError(
            f"Observed beat asset {beat.asset} does not match observation asset "
            f"{observation.asset}"
        )
    if observation.start != beat.source_seconds:
        raise ValueError("Observed beat source seconds do not match its observation")
    located = locate_observation(
        project,
        beat.observation_id,
        sequence=sequence,
        clip_id=clip_id,
        occurrence=occurrence,
    )
    seq = project.sequence(sequence)
    frame = located["start"]
    if frame is None:
        raise ValueError("Beat observation did not resolve to a timeline frame")
    seconds = Fraction(frame) / seq.fps
    return BeatLocation(
        kind="observed",
        seconds=seconds,
        frame=frame,
        sample=seq.sample_at(frame),
        position=None,
        bar=None,
        asset=beat.asset,
        observation_id=beat.observation_id,
        clip_id=located["clip"],
        source_seconds=beat.source_seconds,
        occurrence_index=occurrence,
        label=beat.label,
    )


def authored_beat_grid(
    meter,
    length: Fraction,
    *,
    beat_unit: Fraction | None = None,
) -> tuple[AuthoredBeat, ...]:
    """Enumerate authored beats for every notated bar up to ``length``."""
    beats: list[AuthoredBeat] = []
    for bar in meter.bars_until(length):
        unit = beat_unit or Fraction(4, bar.denominator)
        if unit <= 0:
            raise ValueError("Beat unit must be positive")
        count = int(bar.length / unit)
        if count * unit < bar.length:
            count += 1
        for index in range(count):
            position = bar.start + index * unit
            if position >= length:
                break
            beats.append(
                AuthoredBeat(
                    position=position,
                    bar=bar.number,
                    beat=index + 1,
                    label=f"bar {bar.number} beat {index + 1}",
                )
            )
        else:
            continue
        break
    return tuple(beats)


def observed_beats_from_project(
    project: Project,
    *,
    asset: str | None = None,
) -> tuple[ObservedBeat, ...]:
    beats = []
    for observation in project.observations:
        if observation.kind != "beat":
            continue
        if asset is not None and observation.asset != asset:
            continue
        beats.append(ObservedBeat.from_observation(observation))
    return tuple(beats)


def authored_beats_from_score(score) -> tuple[AuthoredBeat, ...]:
    return authored_beat_grid(score.meter, score.length)


def compare_beat_grids(
    authored: tuple[AuthoredBeat, ...] | list[AuthoredBeat],
    observed: tuple[ObservedBeat, ...] | list[ObservedBeat],
    project: Project,
    *,
    sequence: str = "main",
    clip_id: str | None = None,
    occurrence: int | None = None,
    tolerance_seconds: Fraction | None = None,
) -> dict:
    """Report nearest observed-vs-authored drift without weakening either origin."""
    from .clock import MusicalClock

    seq = project.sequence(sequence)
    clock = MusicalClock(
        fps=seq.fps,
        sample_rate=seq.sample_rate,
    )
    authored_locations = [authored_beat_location(beat, clock) for beat in authored]
    observed_locations = [
        observed_beat_location(
            project, beat, sequence=sequence, clip_id=clip_id, occurrence=occurrence
        )
        for beat in observed
    ]
    rows = []
    for authored_beat, location in zip(authored, authored_locations, strict=True):
        if not observed_locations:
            nearest = None
            delta = None
        else:
            nearest = min(
                observed_locations,
                key=lambda item: abs(item.seconds - location.seconds),
            )
            delta = nearest.seconds - location.seconds
        rows.append(
            {
                "authored": authored_beat.model_dump(mode="json"),
                "authored_location": location.model_dump(mode="json"),
                "nearest_observed": (
                    nearest.model_dump(mode="json") if nearest is not None else None
                ),
                "drift_seconds": str(delta) if delta is not None else None,
                "drift_samples": round(delta * seq.sample_rate) if delta is not None else None,
                "within_tolerance": (
                    None
                    if delta is None or tolerance_seconds is None
                    else abs(delta) <= tolerance_seconds
                ),
            }
        )
    return {
        "sequence": seq.id,
        "authored_count": len(authored_locations),
        "observed_count": len(observed_locations),
        "observed_remains_source_bound": True,
        "authored_locations": [item.model_dump(mode="json") for item in authored_locations],
        "observed_locations": [item.model_dump(mode="json") for item in observed_locations],
        "rows": rows,
    }
