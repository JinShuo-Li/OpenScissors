"""Composition tools: spotting, motif development and arrangement candidates.

Every generator returns editable :class:`CompositionCandidate` records rather
than mutating the source score.  Candidates carry their full candidate score,
operation records and advisory hints (range, voice-leading, breath, bowing and
density).  Hints are advisory only; no review gate blocks editing.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from ..model import Id
from ..timing import Rational, Record
from .clock import MusicalClock
from .models import (
    Chord,
    Motif,
    MotifNote,
    Note,
    Pitch,
    Score,
    Voice,
    score_digest,
)
from .session import change_record

_CADENCE_EPSILON = Fraction(1, 10**9)

_INSTRUMENT_RANGES: dict[str, tuple[int, int]] = {
    "osc.piano": (21, 108),
    "osc.electric-piano": (21, 108),
    "osc.harpsichord": (29, 89),
    "osc.guitar": (40, 88),
    "osc.bass": (28, 67),
    "osc.strings": (28, 96),
    "osc.violin": (55, 103),
    "osc.viola": (48, 91),
    "osc.cello": (36, 76),
    "osc.contrabass": (28, 67),
    "osc.flute": (60, 96),
    "osc.oboe": (58, 91),
    "osc.clarinet": (50, 91),
    "osc.bassoon": (34, 75),
    "osc.horn": (34, 77),
    "osc.trumpet": (54, 82),
    "osc.trombone": (40, 72),
    "osc.tuba": (26, 58),
    "osc.harp": (24, 103),
    "osc.choir": (36, 84),
    "osc.synth-pad": (24, 108),
    "osc.synth-lead": (36, 96),
    "osc.organ": (24, 96),
    "osc.percussion": (0, 127),
    "osc.drums": (0, 127),
}
_BREATH_INSTRUMENTS = {
    "osc.flute",
    "osc.oboe",
    "osc.clarinet",
    "osc.bassoon",
    "osc.horn",
    "osc.trumpet",
    "osc.trombone",
    "osc.tuba",
    "osc.choir",
}
_BOWING_INSTRUMENTS = {
    "osc.strings",
    "osc.violin",
    "osc.viola",
    "osc.cello",
    "osc.contrabass",
}
_PERCUSSION_INSTRUMENTS = {"osc.percussion", "osc.drums"}


class Hint(Record):
    kind: Literal[
        "range",
        "voice-leading",
        "breath",
        "bowing",
        "density",
        "cadence",
        "tempo",
        "snap",
        "structure",
        "style",
        "motion",
    ]
    severity: Literal["info", "warning", "error"] = "info"
    message: str
    voice: Id | None = None
    note_id: Id | None = None
    position: Rational | None = None
    bar: int | None = None
    value: float | None = None
    detail: dict[str, JsonValue] = Field(default_factory=dict)


class CompositionCandidate(Record):
    id: Id
    kind: Literal[
        "spotting",
        "motif",
        "reharmonization",
        "voicing",
        "counterline",
        "orchestration",
        "ending",
    ]
    title: str
    description: str = ""
    score: Score
    hints: tuple[Hint, ...] = ()
    operations: tuple[dict[str, JsonValue], ...] = ()
    parameters: dict[str, JsonValue] = Field(default_factory=dict)
    source_score_id: Id | None = None

    @model_validator(mode="after")
    def check_ops(self) -> Self:
        for operation in self.operations:
            if not isinstance(operation.get("op"), str):
                raise ValueError("Candidate operation records require an 'op' field")
        return self


class HitCue(Record):
    id: Id
    frame: int | None = Field(default=None, ge=0)
    seconds: Rational | None = Field(default=None, ge=0)
    position: Rational | None = Field(default=None, ge=0)
    label: str = ""

    @model_validator(mode="after")
    def check_anchor(self) -> Self:
        if self.frame is None and self.seconds is None and self.position is None:
            raise ValueError("A hit cue requires a frame, seconds or musical position")
        return self


class HitSuggestion(Record):
    cue_id: Id
    label: str = ""
    target_seconds: Rational = Field(ge=0)
    target_frame: int = Field(ge=0)
    target_sample: int = Field(ge=0)
    target_position: Rational = Field(ge=0)
    bar: int = Field(ge=0)
    bar_start_position: Rational = Field(ge=0)
    bar_start_seconds: Rational = Field(ge=0)
    bar_start_frame: int = Field(ge=0)
    bar_start_sample: int = Field(ge=0)
    offset_to_bar_seconds: Rational
    options: tuple[dict[str, JsonValue], ...] = ()


def _fresh_id(base: str, used: set[str]) -> str:
    candidate = base or "item"
    suffix = 2
    while candidate in used:
        candidate = f"{base}.{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _unique_voice_id(score: Score, base: str) -> str:
    used = {voice.id for voice in score.voices}
    return _fresh_id(base, used)


def _note_ids(score: Score) -> set[str]:
    return {note.id for voice in score.voices for note in voice.notes}


def _selected_voices(score: Score, voices: tuple[str, ...] | list[str] | None) -> list[Voice]:
    if voices is None:
        return list(score.voices)
    wanted = set(voices)
    for voice_id in wanted:
        score.voice(voice_id)
    return [voice for voice in score.voices if voice.id in wanted]


def _range_hint_text(instrument: str) -> tuple[int, int]:
    return _INSTRUMENT_RANGES.get(instrument, (0, 127))


def composition_hints(
    score: Score,
    *,
    voices: tuple[str, ...] | list[str] | None = None,
    include_voice_leading: bool = True,
    include_range: bool = True,
    include_breath: bool = True,
    include_bowing: bool = True,
    include_density: bool = True,
    limit: int = 96,
) -> tuple[Hint, ...]:
    """Advisory range, voice-leading, breath, bowing and density hints."""
    selected = _selected_voices(score, voices)
    selected_ids = {voice.id for voice in selected}
    hints: list[Hint] = []
    for voice in selected:
        instrument = voice.instrument
        low, high = _range_hint_text(instrument)
        pitched = [
            note
            for note in sorted(voice.notes, key=lambda item: (item.onset, item.id))
            if not note.is_rest and note.pitch is not None
        ]
        if include_range and instrument not in _PERCUSSION_INSTRUMENTS:
            for note in pitched:
                assert note.pitch is not None
                midi = note.pitch.midi
                if midi < low or midi > high:
                    hints.append(
                        Hint(
                            kind="range",
                            severity="warning",
                            message=(
                                f"{voice.id} {instrument} note {note.id} ({midi}) lies "
                                f"outside {low}..{high}"
                            ),
                            voice=voice.id,
                            note_id=note.id,
                            position=note.onset,
                            bar=score.meter.bar_for_position(note.onset),
                            value=float(midi),
                            detail={"instrument": instrument, "low": low, "high": high},
                        )
                    )
        if include_voice_leading:
            for previous, current in zip(pitched, pitched[1:], strict=False):
                assert previous.pitch is not None and current.pitch is not None
                leap = current.pitch.midi - previous.pitch.midi
                if abs(leap) >= 12:
                    hints.append(
                        Hint(
                            kind="voice-leading",
                            severity="warning",
                            message=(
                                f"{voice.id} leaps {leap:+d} semitones from "
                                f"{previous.id} to {current.id}"
                            ),
                            voice=voice.id,
                            note_id=current.id,
                            position=current.onset,
                            bar=score.meter.bar_for_position(current.onset),
                            value=float(leap),
                            detail={"from": previous.id, "to": current.id},
                        )
                    )
        if include_breath and instrument in _BREATH_INSTRUMENTS and pitched:
            chain_start: Fraction | None = None
            chain_end: Fraction | None = None
            for note in pitched:
                if chain_start is None or chain_end is None:
                    chain_start, chain_end = note.onset, note.end
                    continue
                if note.onset <= chain_end + Fraction(1, 8):
                    chain_end = max(chain_end, note.end)
                else:
                    if chain_end - chain_start > 8:
                        hints.append(
                            Hint(
                                kind="breath",
                                severity="warning",
                                message=(
                                    f"{voice.id} continuous phrase lasts "
                                    f"{float(chain_end - chain_start):.1f} quarter notes"
                                ),
                                voice=voice.id,
                                position=chain_start,
                                bar=score.meter.bar_for_position(chain_start),
                                value=float(chain_end - chain_start),
                            )
                        )
                    chain_start, chain_end = note.onset, note.end
            if chain_start is not None and chain_end is not None and chain_end - chain_start > 8:
                hints.append(
                    Hint(
                        kind="breath",
                        severity="warning",
                        message=(
                            f"{voice.id} continuous phrase lasts "
                            f"{float(chain_end - chain_start):.1f} quarter notes"
                        ),
                        voice=voice.id,
                        position=chain_start,
                        bar=score.meter.bar_for_position(chain_start),
                        value=float(chain_end - chain_start),
                    )
                )
        if include_bowing and instrument in _BOWING_INSTRUMENTS:
            for note in pitched:
                if note.duration > 8:
                    hints.append(
                        Hint(
                            kind="bowing",
                            severity="info",
                            message=(
                                f"{voice.id} sustains {note.id} for "
                                f"{float(note.duration):.1f} quarter notes; consider bow change"
                            ),
                            voice=voice.id,
                            note_id=note.id,
                            position=note.onset,
                            bar=score.meter.bar_for_position(note.onset),
                            value=float(note.duration),
                        )
                    )
            for previous, current in zip(pitched, pitched[1:], strict=False):
                assert previous.pitch is not None and current.pitch is not None
                leap = abs(current.pitch.midi - previous.pitch.midi)
                if leap >= 12:
                    hints.append(
                        Hint(
                            kind="bowing",
                            severity="warning",
                            message=(
                                f"{voice.id} large string leap {leap} semitones "
                                f"between {previous.id} and {current.id}"
                            ),
                            voice=voice.id,
                            note_id=current.id,
                            position=current.onset,
                            bar=score.meter.bar_for_position(current.onset),
                            value=float(leap),
                        )
                    )
            run: list[Note] = []
            for note in pitched:
                if (
                    run
                    and note.pitch is not None
                    and run[-1].pitch is not None
                    and note.pitch.midi == run[-1].pitch.midi
                    and note.onset <= run[-1].end + Fraction(1, 16)
                    and note.duration <= Fraction(1, 2)
                ):
                    run.append(note)
                else:
                    if len(run) >= 4:
                        hints.append(
                            Hint(
                                kind="bowing",
                                severity="warning",
                                message=(
                                    f"{voice.id} has {len(run)} rapid repeated notes "
                                    f"at {run[0].onset}; consider alternate/ricochet bowing"
                                ),
                                voice=voice.id,
                                note_id=run[0].id,
                                position=run[0].onset,
                                bar=score.meter.bar_for_position(run[0].onset),
                                value=float(len(run)),
                            )
                        )
                    run = [note]
            if len(run) >= 4:
                hints.append(
                    Hint(
                        kind="bowing",
                        severity="warning",
                        message=(
                            f"{voice.id} has {len(run)} rapid repeated notes "
                            f"at {run[0].onset}; consider alternate/ricochet bowing"
                        ),
                        voice=voice.id,
                        note_id=run[0].id,
                        position=run[0].onset,
                        bar=score.meter.bar_for_position(run[0].onset),
                        value=float(len(run)),
                    )
                )
        if include_density:
            for bar in score.meter.bars_until(score.length):
                count = sum(
                    1
                    for note in voice.notes
                    if not note.is_rest and note.onset < bar.end and note.end > bar.start
                )
                if count > 8:
                    hints.append(
                        Hint(
                            kind="density",
                            severity="warning" if count > 12 else "info",
                            message=(
                                f"{voice.id} has {count} notes in bar {bar.number}; "
                                "consider rests or simplification"
                            ),
                            voice=voice.id,
                            position=bar.start,
                            bar=bar.number,
                            value=float(count),
                        )
                    )
    if include_voice_leading:
        candidates = [
            voice
            for voice in selected
            if voice.id in selected_ids
            and voice.instrument not in _PERCUSSION_INSTRUMENTS
            and not voice.percussion
        ]
        for left_index in range(len(candidates)):
            for right_index in range(left_index + 1, len(candidates)):
                left, right = candidates[left_index], candidates[right_index]
                left_by_onset = _top_notes(left)
                right_by_onset = _top_notes(right)
                common = sorted(set(left_by_onset) & set(right_by_onset))
                previous: tuple[int, int, Fraction] | None = None
                for onset in common:
                    one = left_by_onset[onset]
                    two = right_by_onset[onset]
                    assert one.pitch is not None and two.pitch is not None
                    interval = abs(two.pitch.midi - one.pitch.midi) % 12
                    if previous is not None and interval in (0, 7):
                        prior_interval, prior_one, prior_two, prior_onset = previous
                        move_one = one.pitch.midi - prior_one
                        move_two = two.pitch.midi - prior_two
                        if (
                            move_one * move_two > 0
                            and prior_interval == interval
                        ):
                            label = "octaves" if interval == 0 else "fifths"
                            hints.append(
                                Hint(
                                    kind="voice-leading",
                                    severity="warning",
                                    message=(
                                        f"Parallel {label} between {left.id} and "
                                        f"{right.id} at {onset}"
                                    ),
                                    voice=left.id,
                                    position=onset,
                                    bar=score.meter.bar_for_position(onset),
                                    detail={
                                        "other_voice": right.id,
                                        "from_onset": str(prior_onset),
                                    },
                                )
                            )
                    if interval in (0, 7):
                        previous = (interval, one.pitch.midi, two.pitch.midi, onset)
                    else:
                        previous = None
    severity_rank = {"warning": 0, "info": 1, "error": 0}
    hints.sort(
        key=lambda item: (
            severity_rank.get(item.severity, 2),
            item.kind,
            str(item.position or ""),
            item.voice or "",
            item.message,
        )
    )
    return tuple(hints[:limit])


def _top_notes(voice: Voice) -> dict[Fraction, Note]:
    result: dict[Fraction, Note] = {}
    for note in voice.notes:
        if note.is_rest or note.pitch is None:
            continue
        current = result.get(note.onset)
        if current is None or (current.pitch and note.pitch.midi > current.pitch.midi):
            result[note.onset] = note
    return result


def candidate_summary(candidate: CompositionCandidate) -> dict:
    return {
        "id": candidate.id,
        "kind": candidate.kind,
        "title": candidate.title,
        "description": candidate.description,
        "source_score_id": candidate.source_score_id,
        "score_id": candidate.score.id,
        "score_digest": score_digest(candidate.score),
        "length": str(candidate.score.length),
        "title_hint": candidate.score.title,
        "hints": [hint.model_dump(mode="json") for hint in candidate.hints],
        "operations": list(candidate.operations),
        "parameters": candidate.parameters,
        "editable": True,
    }


def materialize_candidate(candidate: CompositionCandidate) -> Score:
    """Return the candidate's editable score, preserving strict validation."""
    return Score.model_validate(candidate.score.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Spotting
# ---------------------------------------------------------------------------


def spot_hits(
    clock: MusicalClock,
    cues: tuple[HitCue, ...] | list[HitCue] | list[dict],
    *,
    beat_unit: Rational | None = None,
) -> dict:
    """Spot picture hits to musical positions through the shared clock.

    Each suggestion offers editable snap options (exact target, previous
    downbeat, next downbeat and nearest authored beat) with exact rational
    positions and offsets; no score is mutated.
    """
    suggestions: list[HitSuggestion] = []
    if beat_unit is not None and Fraction(beat_unit) <= 0:
        raise ValueError("Spotting beat unit must be positive")
    for raw in cues:
        cue = raw if isinstance(raw, HitCue) else HitCue.model_validate(raw)
        if cue.position is not None:
            position = Fraction(cue.position)
            seconds = clock.seconds_at(position)
            frame = clock.seconds_to_frame(seconds)
            sample = clock.seconds_to_sample(seconds)
        elif cue.frame is not None:
            seconds = clock.frame_to_seconds(cue.frame)
            frame = cue.frame
            sample = clock.frame_to_sample(cue.frame)
            position = clock.position_at_seconds(seconds)
        else:
            assert cue.seconds is not None
            seconds = Fraction(cue.seconds)
            frame = clock.seconds_to_frame(seconds)
            sample = clock.seconds_to_sample(seconds)
            position = clock.position_at_seconds(seconds)
        bar = clock.meter.bar_for_position(position)
        bar_start = clock.meter.bar_start(bar)
        bar_start_seconds = clock.seconds_at(bar_start)
        next_bar_start = clock.meter.bar_start(bar + 1)
        next_bar_seconds = clock.seconds_at(next_bar_start)
        unit = beat_unit or Fraction(4, clock.meter.bar_length(bar).denominator)
        beat_index = int((position - bar_start) / unit)
        nearest_beat = bar_start + round((position - bar_start) / unit) * unit
        exact_option = {
            "kind": "exact",
            "position": str(position),
            "seconds": str(seconds),
            "frame": frame,
            "sample": sample,
            "offset_seconds": "0",
            "offset_samples": 0,
        }
        previous_option = {
            "kind": "previous_downbeat",
            "position": str(bar_start),
            "seconds": str(bar_start_seconds),
            "frame": clock.seconds_to_frame(bar_start_seconds),
            "sample": clock.seconds_to_sample(bar_start_seconds),
            "offset_seconds": str(bar_start_seconds - seconds),
            "offset_samples": clock.seconds_to_sample(bar_start_seconds) - sample,
        }
        next_option = {
            "kind": "next_downbeat",
            "position": str(next_bar_start),
            "seconds": str(next_bar_seconds),
            "frame": clock.seconds_to_frame(next_bar_seconds),
            "sample": clock.seconds_to_sample(next_bar_seconds),
            "offset_seconds": str(next_bar_seconds - seconds),
            "offset_samples": clock.seconds_to_sample(next_bar_seconds) - sample,
        }
        nearest_seconds = clock.seconds_at(nearest_beat)
        beat_option = {
            "kind": "nearest_beat",
            "position": str(nearest_beat),
            "seconds": str(nearest_seconds),
            "frame": clock.seconds_to_frame(nearest_seconds),
            "sample": clock.seconds_to_sample(nearest_seconds),
            "offset_seconds": str(nearest_seconds - seconds),
            "offset_samples": clock.seconds_to_sample(nearest_seconds) - sample,
            "beat_index": beat_index,
        }
        suggestions.append(
            HitSuggestion(
                cue_id=cue.id,
                label=cue.label,
                target_seconds=seconds,
                target_frame=frame,
                target_sample=sample,
                target_position=position,
                bar=bar,
                bar_start_position=bar_start,
                bar_start_seconds=bar_start_seconds,
                bar_start_frame=clock.seconds_to_frame(bar_start_seconds),
                bar_start_sample=clock.seconds_to_sample(bar_start_seconds),
                offset_to_bar_seconds=bar_start_seconds - seconds,
                options=(exact_option, previous_option, next_option, beat_option),
            )
        )
    return {
        "fps": str(clock.fps),
        "sample_rate": clock.sample_rate,
        "hit_count": len(suggestions),
        "hits": [item.model_dump(mode="json") for item in suggestions],
    }


# ---------------------------------------------------------------------------
# Motif development
# ---------------------------------------------------------------------------

_MOTIF_TRANSFORMS = (
    "transpose",
    "invert",
    "retrograde",
    "augment",
    "diminish",
    "sequence",
    "fragment",
    "retrograde-invert",
)


def capture_motif(
    score: Score,
    voice_id: str,
    start: Rational,
    end: Rational,
    *,
    motif_id: str | None = None,
    name: str = "",
) -> Motif:
    voice = score.voice(voice_id)
    start_f, end_f = Fraction(start), Fraction(end)
    if end_f <= start_f:
        raise ValueError("Motif capture range end must be greater than start")
    existing = {motif.id for motif in score.motifs}
    identifier = motif_id or _fresh_id(f"motif-{voice_id}", set(existing))
    if identifier in existing:
        raise ValueError(f"Motif ID already exists: {identifier}")
    notes = tuple(
        MotifNote(
            onset=note.onset - start_f,
            duration=note.duration,
            pitch=note.pitch,
            is_rest=note.is_rest,
            articulations=note.articulations,
        )
        for note in sorted(voice.notes, key=lambda item: (item.onset, item.id))
        if note.onset >= start_f and note.end <= end_f
    )
    if not notes:
        raise ValueError("Motif capture found no notes inside the range")
    return Motif(id=identifier, name=name, notes=notes)


def add_motif(score: Score, motif: Motif) -> Score:
    if any(item.id == motif.id for item in score.motifs):
        raise ValueError(f"Motif ID already exists: {motif.id}")
    return change_record(score, motifs=(*score.motifs, motif))


def _transposed_midi(midi: int, semitones: int) -> int:
    target = midi + semitones
    if not 0 <= target <= 127:
        raise ValueError("Motif transposition exceeds MIDI range")
    return target


def _transform_motif_notes(
    motif: Motif,
    transform: str,
    *,
    semitones: int,
    start: Fraction,
) -> tuple[list[Note], Fraction]:
    notes = sorted(motif.notes, key=lambda item: (item.onset, item.duration))
    total = motif.length
    produced: list[tuple[Fraction, Fraction, Pitch | None, bool, tuple[str, ...]]] = []
    if transform in ("transpose", "sequence"):
        for item in notes:
            pitch = None
            if not item.is_rest and item.pitch is not None:
                pitch = Pitch.from_midi(_transposed_midi(item.pitch.midi, semitones))
            produced.append((item.onset, item.duration, pitch, item.is_rest, item.articulations))
        if transform == "sequence":
            for item in notes:
                pitch = None
                if not item.is_rest and item.pitch is not None:
                    pitch = Pitch.from_midi(
                        _transposed_midi(item.pitch.midi, semitones + 2)
                    )
                produced.append(
                    (
                        total + item.onset,
                        item.duration,
                        pitch,
                        item.is_rest,
                        item.articulations,
                    )
                )
            total = total * 2
    elif transform in ("invert", "retrograde-invert"):
        pitched = [item.pitch for item in notes if not item.is_rest and item.pitch is not None]
        if not pitched:
            raise ValueError("Inversion requires at least one pitched motif note")
        axis = pitched[0].midi
        base = notes
        if transform == "retrograde-invert":
            base = [
                MotifNote(
                    onset=total - (item.onset + item.duration),
                    duration=item.duration,
                    pitch=item.pitch,
                    is_rest=item.is_rest,
                    articulations=item.articulations,
                )
                for item in notes
            ]
        for item in base:
            pitch = None
            if not item.is_rest and item.pitch is not None:
                midi = _transposed_midi(2 * axis - item.pitch.midi, semitones)
                pitch = Pitch.from_midi(midi)
            produced.append((item.onset, item.duration, pitch, item.is_rest, item.articulations))
    elif transform == "retrograde":
        for item in notes:
            produced.append(
                (
                    total - (item.onset + item.duration),
                    item.duration,
                    item.pitch,
                    item.is_rest,
                    item.articulations,
                )
            )
    elif transform in ("augment", "diminish"):
        factor = Fraction(2) if transform == "augment" else Fraction(1, 2)
        for item in notes:
            pitch = None
            if not item.is_rest and item.pitch is not None:
                pitch = Pitch.from_midi(
                    _transposed_midi(item.pitch.midi, semitones)
                )
            produced.append(
                (
                    item.onset * factor,
                    item.duration * factor,
                    pitch,
                    item.is_rest,
                    item.articulations,
                )
            )
        total = total * factor
    elif transform == "fragment":
        cutoff = total / 2
        for item in notes:
            if item.onset >= cutoff:
                continue
            duration = min(item.duration, cutoff - item.onset)
            pitch = None
            if not item.is_rest and item.pitch is not None:
                pitch = Pitch.from_midi(
                    _transposed_midi(item.pitch.midi, semitones)
                )
            produced.append((item.onset, duration, pitch, item.is_rest, item.articulations))
        total = cutoff
    else:
        raise ValueError(f"Unknown motif transform: {transform}")
    result: list[Note] = []
    for index, (onset, duration, pitch, is_rest, articulations) in enumerate(produced):
        result.append(
            Note(
                id=f"motif-note-{index}",
                onset=start + onset,
                duration=duration,
                pitch=pitch,
                is_rest=is_rest,
                articulations=articulations,
            )
        )
    return result, total


def develop_motif(
    score: Score,
    motif_id: str,
    *,
    start: Rational = Fraction(0),
    transforms: tuple[str, ...] | list[str] | None = None,
    count: int = 3,
    voice_id: str | None = None,
    instrument: str = "osc.piano",
    semitones: int = 3,
) -> tuple[CompositionCandidate, ...]:
    """Generate editable motif-development candidates in a fresh (or named) voice."""
    motif = score.motif(motif_id)
    if count < 1:
        raise ValueError("Candidate count must be positive")
    chosen = list(transforms) if transforms is not None else list(_MOTIF_TRANSFORMS[:count])
    if transforms is not None and count < len(chosen):
        chosen = chosen[:count]
    if len(chosen) < count:
        raise ValueError(
            f"Only {len(chosen)} motif transforms selected for requested count {count}"
        )
    for transform in chosen:
        if transform not in _MOTIF_TRANSFORMS:
            raise ValueError(f"Unknown motif transform: {transform}")
    start_f = Fraction(start)
    if start_f < 0:
        raise ValueError("Motif placement start cannot be negative")
    if voice_id is not None:
        score.voice(voice_id)
    base_voice_id = voice_id or _unique_voice_id(score, f"motif-{motif_id}")
    candidates: list[CompositionCandidate] = []
    for index, transform in enumerate(chosen):
        target_voice_id = (
            base_voice_id
            if voice_id is not None or idx_zero(index)
            else _unique_voice_id(score, f"{base_voice_id}-{transform}")
        )
        raw_notes, generated_length = _transform_motif_notes(
            motif, transform, semitones=semitones, start=start_f
        )
        end = start_f + generated_length
        new_length = score.length if end <= score.length else end
        used = _note_ids(score)
        if voice_id is not None:
            used.update(note.id for note in score.voice(voice_id).notes)
        notes = []
        for note in raw_notes:
            note_id = _fresh_id(
                f"{motif_id}-{transform}-{note.id.rsplit('-', 1)[-1]}", used
            )
            notes.append(note.model_copy(update={"id": note_id}))
        if voice_id is not None:
            existing_voice = score.voice(voice_id)
            combined = tuple(
                sorted(
                    (*existing_voice.notes, *notes),
                    key=lambda item: (item.onset, item.id),
                )
            )
            new_voice = change_record(existing_voice, notes=combined)
            voices = tuple(
                new_voice if voice.id == voice_id else voice for voice in score.voices
            )
        else:
            new_voice = Voice(
                id=target_voice_id,
                name=f"Motif {motif_id} ({transform})",
                instrument=instrument,
                clef="treble",
                notes=tuple(notes),
            )
            voices = (*score.voices, new_voice)
        target_score = change_record(
            score,
            length=new_length,
            voices=voices,
            motifs=score.motifs,
        )
        hints = (
            Hint(
                kind="structure",
                severity="info",
                message=(
                    f"Motif {motif_id} {transform} placed at {start_f} in "
                    f"voice {target_voice_id}"
                ),
                voice=target_voice_id,
                position=start_f,
                detail={
                    "transform": transform,
                    "motif": motif_id,
                    "semitones": semitones,
                },
            ),
            *composition_hints(target_score, voices=(target_voice_id,)),
        )
        candidates.append(
            CompositionCandidate(
                id=f"{score.id}-motif-{motif_id}-{transform}",
                kind="motif",
                title=f"{motif.name or motif_id}: {transform}",
                description=(
                    f"Develop motif {motif_id} using {transform} at position {start_f}."
                ),
                score=target_score,
                hints=hints,
                operations=(
                    {
                        "op": "develop_motif",
                        "motif": motif_id,
                        "transform": transform,
                        "voice": target_voice_id,
                        "start": str(start_f),
                        "semitones": semitones,
                    },
                ),
                parameters={
                    "motif": motif_id,
                    "transform": transform,
                    "voice": target_voice_id,
                    "start": str(start_f),
                    "semitones": semitones,
                    "length": str(new_length),
                },
                source_score_id=score.id,
            )
        )
    return tuple(candidates)


def idx_zero(index: int) -> bool:
    return index == 0


# ---------------------------------------------------------------------------
# Reharmonization
# ---------------------------------------------------------------------------


def _selected_chords(
    score: Score,
    chord_ids: tuple[str, ...] | list[str] | None,
    bars: tuple[int, ...] | list[int] | None,
) -> list[Chord]:
    if chord_ids is not None:
        wanted = list(chord_ids)
        for chord_id in wanted:
            score.chord(chord_id)
        chosen = [chord for chord in score.chords if chord.id in set(wanted)]
    elif bars:
        ordered = sorted(set(bars))
        start = score.meter.bar_start(ordered[0])
        end = score.meter.bar_start(ordered[-1] + 1)
        chosen = [
            chord for chord in score.chords if chord.at < end and chord.end > start
        ]
    else:
        chosen = list(score.chords)
    if not chosen:
        raise ValueError("No chords selected for the operation")
    chosen.sort(key=lambda item: (item.at, item.id))
    return chosen


def _relative_chord(chord: Chord) -> tuple[int, str]:
    major_like = chord.quality in ("maj", "maj7", "6", "add9", "maj9", "aug", "dom7", "9")
    if chord.quality in ("min", "min7", "min6", "min9", "minmaj7"):
        root = (chord.root + 3) % 12
        quality = {
            "min": "maj",
            "min7": "maj7",
            "min6": "6",
            "min9": "maj9",
            "minmaj7": "maj7",
        }[chord.quality]
        return root, quality
    if major_like:
        root = (chord.root + 9) % 12
        quality = {
            "maj": "min",
            "maj7": "min7",
            "maj9": "min9",
            "6": "min6",
            "add9": "min",
            "aug": "min",
            "dom7": "min7",
            "9": "min9",
        }[chord.quality]
        return root, quality
    return (chord.root + 5) % 12, "min"


def _colored_quality(quality: str) -> str:
    return {
        "maj": "maj7",
        "min": "min7",
        "dim": "halfdim7",
        "aug": "maj7",
        "dom7": "9",
        "maj7": "maj9",
        "min7": "min9",
        "dim7": "halfdim7",
        "halfdim7": "min7",
        "sus2": "sus4",
        "sus4": "sus2",
        "minmaj7": "min9",
        "6": "maj7",
        "min6": "min7",
        "9": "maj9",
        "min9": "min7",
        "maj9": "maj7",
        "add9": "maj9",
        "5": "sus2",
    }[quality]


def reharmonize(
    score: Score,
    *,
    chord_ids: tuple[str, ...] | list[str] | None = None,
    bars: tuple[int, ...] | list[int] | None = None,
    count: int = 3,
    strategies: tuple[str, ...] | list[str] | None = None,
) -> tuple[CompositionCandidate, ...]:
    """Generate editable reharmonization candidates for selected chords."""
    if count < 1:
        raise ValueError("Candidate count must be positive")
    available = ["relative", "sus", "colored", "bass"]
    chosen = list(strategies) if strategies is not None else available
    for strategy in chosen:
        if strategy not in available:
            raise ValueError(f"Unknown reharmonization strategy: {strategy}")
    if len(chosen) < count:
        raise ValueError(
            f"Only {len(chosen)} reharmonization strategies selected for count {count}"
        )
    chosen = chosen[:count]
    selected = _selected_chords(score, chord_ids, bars)
    selected_ids = {chord.id for chord in selected}
    candidates: list[CompositionCandidate] = []
    for strategy in chosen:
        replacements: dict[str, Chord] = {}
        for chord in selected:
            fields: dict[str, object] = {}
            if strategy == "relative":
                root, quality = _relative_chord(chord)
                fields["root"] = root
                fields["quality"] = quality
            elif strategy == "sus":
                if chord.quality in ("maj", "min", "maj7", "min7", "dom7", "add9"):
                    fields["quality"] = "sus4" if chord.quality != "sus4" else "sus2"
                else:
                    fields["quality"] = "sus2"
                if chord.quality == "sus4":
                    fields["quality"] = "sus2"
            elif strategy == "colored":
                fields["quality"] = _colored_quality(chord.quality)
            elif strategy == "bass":
                if chord.bass is None:
                    fields["bass"] = (chord.root + 7) % 12
                elif chord.bass == (chord.root + 7) % 12:
                    fields["bass"] = (chord.root + 3) % 12
                else:
                    fields["bass"] = None
            replacements[chord.id] = change_record(chord, **fields)
        chords = tuple(
            replacements.get(chord.id, chord)
            for chord in score.chords
        )
        chords = tuple(sorted(chords, key=lambda item: (item.at, item.id)))
        candidate_score = change_record(score, chords=chords)
        hints: list[Hint] = [
            Hint(
                kind="style",
                severity="info",
                message=f"Reharmonization strategy: {strategy}",
                detail={"strategy": strategy, "chords": sorted(selected_ids)},
            )
        ]
        previous: Chord | None = None
        movement = 0
        for chord in selected:
            new_chord = replacements[chord.id]
            if previous is not None:
                step = abs(new_chord.root - previous.root)
                step = min(step, 12 - step)
                movement += step
                if step > 5:
                    hints.append(
                        Hint(
                            kind="voice-leading",
                            severity="warning",
                            message=(
                                f"Root motion {previous.root}->{new_chord.root} "
                                f"is {step} semitones between {previous.id} and {new_chord.id}"
                            ),
                            position=chord.at,
                            bar=score.meter.bar_for_position(chord.at),
                            value=float(step),
                            detail={"from": previous.id, "to": new_chord.id},
                        )
                    )
            previous = new_chord
        hints.append(
            Hint(
                kind="structure",
                severity="info",
                message=(
                    f"{len(selected)} chord(s) reharmonized with {strategy}; total root "
                    f"movement {movement} semitones"
                ),
                value=float(movement),
            )
        )
        hints.extend(
            composition_hints(
                candidate_score,
                include_voice_leading=False,
                include_breath=False,
                include_bowing=False,
                include_density=False,
            )
        )
        candidates.append(
            CompositionCandidate(
                id=f"{score.id}-reharm-{strategy}",
                kind="reharmonization",
                title=f"Reharmonize: {strategy}",
                description=f"Reharmonize selected chords using the {strategy} strategy.",
                score=candidate_score,
                hints=tuple(hints),
                operations=(
                    {
                        "op": "reharmonize",
                        "strategy": strategy,
                        "chords": sorted(selected_ids),
                    },
                ),
                parameters={
                    "strategy": strategy,
                    "chords": sorted(selected_ids),
                    "movement_semitones": movement,
                },
                source_score_id=score.id,
            )
        )
    return tuple(candidates)


# ---------------------------------------------------------------------------
# Chord voicing
# ---------------------------------------------------------------------------


def _chord_pitch_classes(chord: Chord) -> list[int]:
    pcs = [chord.root]
    for interval in chord.intervals():
        pc = (chord.root + interval) % 12
        if pc not in pcs:
            pcs.append(pc)
    return pcs


def _close_voicing(chord: Chord) -> list[int]:
    root_midi = 48 + ((chord.root - 48) % 12)
    pitches = [root_midi + interval for interval in chord.intervals()]
    if chord.bass is not None and chord.bass != chord.root:
        bass = 36 + ((chord.bass - 36) % 12)
        pitches.insert(0, bass)
    return sorted(set(pitches))


def _open_voicing(chord: Chord) -> list[int]:
    root_midi = 48 + ((chord.root - 48) % 12)
    intervals = list(chord.intervals())
    upper = [interval for interval in intervals if interval not in (0, 7)]
    pitches = [root_midi]
    if 7 in intervals:
        pitches.append(root_midi + 7)
    elif intervals:
        pitches.append(root_midi + intervals[-1])
    for interval in upper:
        pitches.append(root_midi + 12 + interval)
    if chord.bass is not None and chord.bass != chord.root:
        bass = 36 + ((chord.bass - 36) % 12)
        pitches.append(bass)
    return sorted(set(pitches))


def _shell_voicing(chord: Chord) -> list[int]:
    root_midi = 36 + ((chord.root - 36) % 12)
    intervals = list(chord.intervals())
    third = next((interval for interval in intervals if interval in (3, 4, 2, 5)), 4)
    seventh = next(
        (interval for interval in intervals if interval in (9, 10, 11)), None
    )
    pitches = [root_midi, root_midi + 12 + third]
    if seventh is not None:
        pitches.append(root_midi + seventh)
    else:
        fifth = next((interval for interval in intervals if interval in (6, 7, 8)), 7)
        pitches.append(root_midi + 12 + fifth)
    return sorted(set(pitches))


def _drop2_voicing(chord: Chord) -> list[int]:
    close = _close_voicing(chord)
    if len(close) >= 3:
        index = len(close) - 2
        dropped = close[index] - 12
        close = sorted([*close[:index], *close[index + 1 :], dropped])
    return sorted(set(close))


_VOICING_BUILDERS = {
    "close": _close_voicing,
    "open": _open_voicing,
    "shell": _shell_voicing,
    "drop2": _drop2_voicing,
}


def voice_chords(
    score: Score,
    *,
    chord_ids: tuple[str, ...] | list[str] | None = None,
    bars: tuple[int, ...] | list[int] | None = None,
    styles: tuple[str, ...] | list[str] | None = None,
    count: int = 3,
    voice_id: str | None = None,
    instrument: str = "osc.piano",
) -> tuple[CompositionCandidate, ...]:
    """Generate editable voiced-chord candidates as a new score voice."""
    if count < 1:
        raise ValueError("Candidate count must be positive")
    chosen = list(styles) if styles is not None else ["close", "open", "shell", "drop2"]
    for style in chosen:
        if style not in _VOICING_BUILDERS:
            raise ValueError(f"Unknown voicing style: {style}")
    if len(chosen) < count:
        raise ValueError(f"Only {len(chosen)} voicing styles selected for count {count}")
    chosen = chosen[:count]
    selected = _selected_chords(score, chord_ids, bars)
    if voice_id is not None and any(voice.id == voice_id for voice in score.voices):
        raise ValueError(
            f"Voice {voice_id} already exists; choose a new voice ID to preserve edits"
        )
    candidates: list[CompositionCandidate] = []
    used_ids = _note_ids(score)
    for style in chosen:
        builder = _VOICING_BUILDERS[style]
        target_voice_id = voice_id or _unique_voice_id(score, f"voicing-{style}")
        notes: list[Note] = []
        for chord in selected:
            pitches = builder(chord)
            for index, midi in enumerate(pitches):
                if not 0 <= midi <= 127:
                    raise ValueError(f"Voicing for chord {chord.id} exceeds MIDI range")
                note_id = _fresh_id(f"{target_voice_id}-{chord.id}-{index + 1}", used_ids)
                notes.append(
                    Note(
                        id=note_id,
                        onset=chord.at,
                        duration=chord.duration,
                        pitch=Pitch.from_midi(midi),
                    )
                )
        notes.sort(key=lambda item: (item.onset, item.id))
        average_midi = (
            sum(note.pitch.midi for note in notes if note.pitch is not None) / len(notes)
            if notes
            else 60
        )
        clef = "bass" if average_midi < 56 else "treble"
        voice = Voice(
            id=target_voice_id,
            name=f"Chord voicing ({style})",
            instrument=instrument,
            clef=clef,
            notes=tuple(notes),
        )
        candidate_score = change_record(
            score, voices=(*score.voices, voice)
        )
        movement = 0
        previous_pitches: list[int] | None = None
        for chord in selected:
            pitches = builder(chord)
            if previous_pitches is not None:
                count_common = min(len(pitches), len(previous_pitches))
                movement += sum(
                    abs(pitches[index] - previous_pitches[index])
                    for index in range(count_common)
                )
            previous_pitches = pitches
        hints = (
            Hint(
                kind="style",
                severity="info",
                message=(
                    f"{style} voicing of {len(selected)} chord(s) in voice "
                    f"{target_voice_id}"
                ),
                voice=target_voice_id,
                detail={"style": style, "chords": [chord.id for chord in selected]},
            ),
            Hint(
                kind="voice-leading",
                severity="info",
                message=f"Total voicing movement {movement} semitones",
                voice=target_voice_id,
                value=float(movement),
            ),
            *composition_hints(
                candidate_score,
                voices=(target_voice_id,),
                include_voice_leading=False,
                include_breath=False,
                include_bowing=False,
            ),
        )
        candidates.append(
            CompositionCandidate(
                id=f"{score.id}-voicing-{style}",
                kind="voicing",
                title=f"Chord voicing: {style}",
                description=(
                    f"Realize selected chords using a {style} voicing in a new editable "
                    f"voice {target_voice_id}."
                ),
                score=candidate_score,
                hints=hints,
                operations=(
                    {
                        "op": "voice_chords",
                        "style": style,
                        "voice": target_voice_id,
                        "chords": [chord.id for chord in selected],
                    },
                ),
                parameters={
                    "style": style,
                    "voice": target_voice_id,
                    "chords": [chord.id for chord in selected],
                    "movement_semitones": movement,
                },
                source_score_id=score.id,
            )
        )
    return tuple(candidates)


# ---------------------------------------------------------------------------
# Counterline
# ---------------------------------------------------------------------------


def _chord_at(score: Score, position: Fraction) -> Chord | None:
    active = [chord for chord in score.chords if chord.at <= position < chord.end]
    if not active:
        return None
    active.sort(key=lambda item: (item.at, item.id))
    return active[-1]


def _scale_near(score: Score, pitch: Pitch, direction: int, allowed: set[int]) -> int:
    midi = pitch.midi
    for step in range(1, 13):
        candidate = midi + direction * step
        if 0 <= candidate <= 127 and candidate % 12 in allowed:
            return candidate
    return max(0, min(127, midi + direction))


def _counter_pitch(
    score: Score,
    source: Note,
    style: str,
    previous: int | None,
    melody_direction: int,
) -> int:
    assert source.pitch is not None
    chord = _chord_at(score, source.onset)
    allowed = set(chord.pitch_classes()) if chord is not None else set(score.key.scale)
    source_midi = source.pitch.midi
    if style == "bass":
        root_pc = chord.root if chord is not None else score.key.tonic
        candidates = [midi for midi in range(36, 56) if midi % 12 == root_pc]
        if previous is not None:
            candidates.sort(key=lambda midi: (abs(midi - previous), midi))
            return candidates[0]
        return candidates[0] if candidates else max(36, source_midi - 24)
    if style == "thirds":
        candidates = [
            midi
            for midi in range(max(0, source_midi - 24), source_midi)
            if midi % 12 in allowed and (source_midi - midi) % 12 in (3, 4, 8, 9)
        ]
        if not candidates:
            return _scale_near(score, source.pitch, -1, allowed)
        if previous is not None:
            candidates.sort(key=lambda midi: (abs(midi - previous), -midi))
            return candidates[0]
        return candidates[-1]
    if style == "oblique":
        base = previous if previous is not None else source_midi - 5
        candidates = [
            midi
            for midi in (base - 1, base, base + 1)
            if 0 <= midi <= 127 and midi % 12 in allowed
        ]
        if candidates:
            candidates.sort(key=lambda midi: (abs(midi - base), midi))
            return candidates[0]
        return _scale_near(score, source.pitch, -1, allowed)
    # contrary motion default
    direction = -melody_direction if melody_direction else -1
    target = _scale_near(score, source.pitch, direction, allowed)
    if style == "contrary" or style == "free":
        if previous is not None:
            candidates = [
                midi
                for midi in range(max(0, source_midi - 24), min(127, source_midi + 24) + 1)
                if midi % 12 in allowed
            ]
            if candidates:
                candidates.sort(
                    key=lambda midi: (
                        abs(midi - target) + abs(midi - previous) * 0.5,
                        midi,
                    )
                )
                return candidates[0]
        return target
    return target


def write_counterline(
    score: Score,
    *,
    source_voice_id: str,
    target_voice_id: str | None = None,
    styles: tuple[str, ...] | list[str] | None = None,
    count: int = 3,
    instrument: str = "osc.cello",
    start: Rational | None = None,
    end: Rational | None = None,
) -> tuple[CompositionCandidate, ...]:
    """Generate editable counterline candidates against a source voice."""
    if count < 1:
        raise ValueError("Candidate count must be positive")
    source_voice = score.voice(source_voice_id)
    if start is not None and end is not None and Fraction(end) <= Fraction(start):
        raise ValueError("Counterline range end must be greater than start")
    start_f = Fraction(0) if start is None else Fraction(start)
    end_f = score.length if end is None else Fraction(end)
    chosen = list(styles) if styles is not None else ["contrary", "thirds", "bass", "oblique"]
    for style in chosen:
        if style not in ("contrary", "thirds", "bass", "oblique", "free"):
            raise ValueError(f"Unknown counterline style: {style}")
    if len(chosen) < count:
        raise ValueError(f"Only {len(chosen)} counterline styles selected for count {count}")
    chosen = chosen[:count]
    if target_voice_id is not None and any(v.id == target_voice_id for v in score.voices):
        raise ValueError(
            f"Voice {target_voice_id} already exists; choose a new target voice ID"
        )
    source_notes = [
        note
        for note in sorted(source_voice.notes, key=lambda item: (item.onset, item.id))
        if note.onset < end_f and note.end > start_f
    ]
    candidates: list[CompositionCandidate] = []
    used_ids = _note_ids(score)
    for index, style in enumerate(chosen):
        target_id = target_voice_id or _unique_voice_id(
            score, f"counterline-{source_voice_id}" + ("" if index == 0 else f"-{style}")
        )
        if index > 0 and target_voice_id is not None:
            target_id = _unique_voice_id(score, f"{target_voice_id}-{style}")
        notes: list[Note] = []
        previous_pitch: int | None = None
        previous_source_pitch: int | None = None
        for source in source_notes:
            if source.is_rest:
                notes.append(
                    Note(
                        id=_fresh_id(f"{target_id}-{source.id}-rest", used_ids),
                        onset=source.onset,
                        duration=source.duration,
                        is_rest=True,
                    )
                )
                continue
            assert source.pitch is not None
            direction = 0
            if previous_source_pitch is not None:
                if source.pitch.midi > previous_source_pitch:
                    direction = 1
                elif source.pitch.midi < previous_source_pitch:
                    direction = -1
            midi = _counter_pitch(
                score,
                source,
                style,
                previous_pitch,
                direction,
            )
            note_id = _fresh_id(f"{target_id}-{source.id}", used_ids)
            notes.append(
                Note(
                    id=note_id,
                    onset=source.onset,
                    duration=source.duration,
                    pitch=Pitch.from_midi(midi),
                )
            )
            previous_pitch = midi
            previous_source_pitch = source.pitch.midi
        if not notes:
            raise ValueError("Counterline selection contains no source notes")
        voice = Voice(
            id=target_id,
            name=f"Counterline ({style})",
            instrument=instrument,
            clef="bass" if style == "bass" else "treble",
            notes=tuple(notes),
        )
        candidate_score = change_record(score, voices=(*score.voices, voice))
        hints = (
            Hint(
                kind="style",
                severity="info",
                message=(
                    f"{style} counterline against {source_voice_id} in voice {target_id}"
                ),
                voice=target_id,
                detail={"style": style, "source_voice": source_voice_id},
            ),
            *composition_hints(candidate_score, voices=(target_id,)),
        )
        candidates.append(
            CompositionCandidate(
                id=f"{score.id}-counterline-{style}",
                kind="counterline",
                title=f"Counterline: {style}",
                description=(
                    f"Write a {style} counterline against {source_voice_id} in new "
                    f"editable voice {target_id}."
                ),
                score=candidate_score,
                hints=hints,
                operations=(
                    {
                        "op": "write_counterline",
                        "style": style,
                        "source_voice": source_voice_id,
                        "voice": target_id,
                        "start": str(start_f),
                        "end": str(end_f),
                    },
                ),
                parameters={
                    "style": style,
                    "source_voice": source_voice_id,
                    "voice": target_id,
                    "instrument": instrument,
                    "start": str(start_f),
                    "end": str(end_f),
                },
                source_score_id=score.id,
            )
        )
    return tuple(candidates)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

_ORCHESTRATION_STRATEGIES = (
    "string-quartet",
    "woodwind-double",
    "cinematic-double",
    "brass-chorale",
)


def _copy_voice_notes(
    voice: Voice,
    *,
    prefix: str,
    used: set[str],
    semitone_shift: int = 0,
) -> tuple[Note, ...]:
    notes: list[Note] = []
    for note in sorted(voice.notes, key=lambda item: (item.onset, item.id)):
        new_id = _fresh_id(f"{prefix}-{note.id}", used)
        pitch = None
        if note.pitch is not None:
            midi = note.pitch.midi + semitone_shift
            if not 0 <= midi <= 127:
                raise ValueError("Orchestration doubling exceeds MIDI range")
            pitch = Pitch.from_midi(midi)
        notes.append(note.model_copy(update={"id": new_id, "pitch": pitch}))
    return tuple(notes)


def orchestrate(
    score: Score,
    *,
    strategies: tuple[str, ...] | list[str] | None = None,
    count: int = 3,
    voices: tuple[str, ...] | list[str] | None = None,
) -> tuple[CompositionCandidate, ...]:
    """Generate editable orchestration candidates with ensemble assignments."""
    if count < 1:
        raise ValueError("Candidate count must be positive")
    chosen = list(strategies) if strategies is not None else list(_ORCHESTRATION_STRATEGIES)
    for strategy in chosen:
        if strategy not in _ORCHESTRATION_STRATEGIES:
            raise ValueError(f"Unknown orchestration strategy: {strategy}")
    if len(chosen) < count:
        raise ValueError(
            f"Only {len(chosen)} orchestration strategies selected for count {count}"
        )
    chosen = chosen[:count]
    selected = _selected_voices(score, voices)
    used_ids = _note_ids(score)
    candidates: list[CompositionCandidate] = []
    for strategy in chosen:
        assignments: dict[str, str] = {}
        added_voices: list[Voice] = []
        operations: list[dict[str, JsonValue]] = []
        if strategy == "string-quartet":
            palette = ["osc.violin", "osc.viola", "osc.cello", "osc.contrabass"]
            index = 0
            for voice in selected:
                if voice.percussion or voice.instrument in _PERCUSSION_INSTRUMENTS:
                    continue
                assignments[voice.id] = palette[index % len(palette)]
                index += 1
        elif strategy == "brass-chorale":
            palette = ["osc.horn", "osc.trumpet", "osc.trombone", "osc.tuba"]
            index = 0
            for voice in selected:
                if voice.percussion or voice.instrument in _PERCUSSION_INSTRUMENTS:
                    continue
                assignments[voice.id] = palette[index % len(palette)]
                index += 1
        elif strategy == "woodwind-double":
            melody = next(
                (
                    voice
                    for voice in selected
                    if not voice.percussion
                    and voice.instrument not in _PERCUSSION_INSTRUMENTS
                ),
                None,
            )
            if melody is not None:
                for instrument, shift, suffix in (
                    ("osc.flute", 12, "flute"),
                    ("osc.clarinet", 0, "clarinet"),
                ):
                    double_id = _unique_voice_id_name(
                        score, [*added_voices], f"{melody.id}-{suffix}"
                    )
                    notes = _copy_voice_notes(
                        melody,
                        prefix=double_id,
                        used=used_ids,
                        semitone_shift=shift,
                    )
                    added_voices.append(
                        Voice(
                            id=double_id,
                            name=f"{melody.name or melody.id} doubled ({suffix})",
                            instrument=instrument,
                            clef="treble",
                            notes=notes,
                        )
                    )
                    operations.append(
                        {
                            "op": "add_doubling",
                            "source_voice": melody.id,
                            "voice": double_id,
                            "instrument": instrument,
                            "semitone_shift": shift,
                        }
                    )
        elif strategy == "cinematic-double":
            for voice in selected:
                if voice.percussion or voice.instrument in _PERCUSSION_INSTRUMENTS:
                    continue
                assignments[voice.id] = "osc.strings"
            melody = next(
                (
                    voice
                    for voice in selected
                    if not voice.percussion
                    and voice.instrument not in _PERCUSSION_INSTRUMENTS
                ),
                None,
            )
            if melody is not None:
                double_id = _unique_voice_id_name(
                    score, added_voices, f"{melody.id}-horn"
                )
                notes = _copy_voice_notes(
                    melody,
                    prefix=double_id,
                    used=used_ids,
                    semitone_shift=-12,
                )
                added_voices.append(
                    Voice(
                        id=double_id,
                        name=f"{melody.name or melody.id} low horn",
                        instrument="osc.horn",
                        clef="bass",
                        notes=notes,
                    )
                )
                operations.append(
                    {
                        "op": "add_doubling",
                        "source_voice": melody.id,
                        "voice": double_id,
                        "instrument": "osc.horn",
                        "semitone_shift": -12,
                    }
                )
        voices_list: list[Voice] = []
        for voice in score.voices:
            if voice.id in assignments:
                voices_list.append(
                    change_record(voice, instrument=assignments[voice.id])
                )
            else:
                voices_list.append(voice)
        voices_list.extend(added_voices)
        candidate_score = change_record(score, voices=tuple(voices_list))
        for voice_id, instrument in sorted(assignments.items()):
            operations.append(
                {
                    "op": "assign_instrument",
                    "voice": voice_id,
                    "instrument": instrument,
                }
            )
        orchestration_voice_ids = tuple(
            sorted(
                set(assignments) | {voice.id for voice in added_voices}
            )
        )
        hints = (
            Hint(
                kind="structure",
                severity="info",
                message=(
                    f"Orchestration strategy {strategy}: "
                    f"{len(assignments)} reassigned, {len(added_voices)} added"
                ),
                detail={
                    "strategy": strategy,
                    "assigned": dict(sorted(assignments.items())),
                    "added": [voice.id for voice in added_voices],
                },
            ),
            *composition_hints(candidate_score, voices=orchestration_voice_ids),
        )
        candidates.append(
            CompositionCandidate(
                id=f"{score.id}-orchestration-{strategy}",
                kind="orchestration",
                title=f"Orchestration: {strategy}",
                description=f"Apply the {strategy} orchestration strategy to selected voices.",
                score=candidate_score,
                hints=hints,
                operations=tuple(operations),
                parameters={
                    "strategy": strategy,
                    "assigned": dict(sorted(assignments.items())),
                    "added": [voice.id for voice in added_voices],
                },
                source_score_id=score.id,
            )
        )
    return tuple(candidates)


def _unique_voice_id_name(score: Score, added: list[Voice], base: str) -> str:
    used = {voice.id for voice in score.voices} | {voice.id for voice in added}
    return _fresh_id(base, used)


# ---------------------------------------------------------------------------
# Ending fit
# ---------------------------------------------------------------------------


def _trim_score(score: Score, end_position: Fraction) -> Score:
    end = Fraction(end_position)
    if end <= 0:
        raise ValueError("Ending fit target position must be positive")
    voices: list[Voice] = []
    for voice in score.voices:
        notes: list[Note] = []
        for note in voice.notes:
            if note.onset >= end:
                continue
            clipped = min(note.end, end) - note.onset
            if clipped <= 0:
                continue
            if clipped != note.duration:
                notes.append(
                    change_record(
                        note,
                        duration=clipped,
                        tie="none" if note.tie != "none" else note.tie,
                    )
                )
            else:
                notes.append(note)
        voices.append(change_record(voice, notes=tuple(notes)))
    chords = []
    for chord in score.chords:
        if chord.at >= end:
            continue
        duration = min(chord.end, end) - chord.at
        if duration > 0:
            chords.append(
                chord if duration == chord.duration else change_record(chord, duration=duration)
            )
    chords.sort(key=lambda item: (item.at, item.id))
    dynamics = []
    for dynamic in score.dynamics:
        if dynamic.at > end:
            continue
        if dynamic.end is not None and dynamic.end > end:
            dynamics.append(change_record(dynamic, end=end))
        else:
            dynamics.append(dynamic)
    bars = score.meter.bars_until(end)
    last_bar = bars[-1].number if bars else None
    sections = []
    for section in score.sections:
        if last_bar is None or section.start_bar > last_bar:
            continue
        end_bar = min(section.end_bar, last_bar + 1)
        if end_bar > section.start_bar:
            sections.append(
                section if end_bar == section.end_bar else change_record(section, end_bar=end_bar)
            )
    repeats = tuple(repeat for repeat in score.repeats if repeat.end <= end)
    tempo_events = tuple(
        event
        for event in score.tempo.events
        if event.at < end
    )
    meter_changes = tuple(
        change for change in score.meter.changes if change.at < end
    )
    from .clock import MeterMap, TempoMap

    meter = MeterMap(changes=meter_changes or (meter_changes[:1] or score.meter.changes[:1]), pickup=score.meter.pickup)
    if not meter_changes:
        meter = change_record(score.meter)
    if not tempo_events:
        tempo_events = score.tempo.events[:1]
    tempo = TempoMap(events=tempo_events)
    return change_record(
        score,
        length=end,
        voices=tuple(voices),
        chords=tuple(chords),
        dynamics=tuple(dynamics),
        sections=tuple(sections),
        repeats=repeats,
        meter=meter,
        tempo=tempo,
        source=score.source.model_copy(update={"kind": "edited"}),
    )


def _cadence_score(trimmed: Score, key_tonic: int, key_mode: str) -> tuple[Score, dict]:
    end = trimmed.length
    bars = trimmed.meter.bars_until(end)
    last_bar = bars[-1]
    final_start = last_bar.start
    final_duration = end - final_start
    if final_duration <= 0:
        raise ValueError("Ending fit left no room for a cadence")
    used_notes = _note_ids(trimmed)
    used_chords = {chord.id for chord in trimmed.chords}
    quality = "maj" if key_mode == "major" else "min"
    chord_id = _fresh_id("cadence-chord", used_chords)
    chord = Chord(
        id=chord_id,
        at=final_start,
        duration=final_duration,
        root=key_tonic,
        quality=quality,
    )
    chords = tuple(
        sorted((*trimmed.chords, chord), key=lambda item: (item.at, item.id))
    )
    # Sustain a tonic triad in the first non-percussion voice over the final bar.
    voices: list[Voice] = []
    cadence_voice: str | None = None
    for voice in trimmed.voices:
        if (
            cadence_voice is None
            and not voice.percussion
            and voice.instrument not in _PERCUSSION_INSTRUMENTS
        ):
            cadence_voice = voice.id
            kept = [
                note
                for note in voice.notes
                if note.onset < final_start or note.onset >= end
            ]
            triad = [0, 4 if quality == "maj" else 3, 7]
            base_midi = 60 + ((key_tonic - 60) % 12)
            added = []
            for index, interval in enumerate(triad):
                midi = base_midi + interval
                if midi > 127:
                    midi -= 12
                note_id = _fresh_id(f"cadence-{index + 1}", used_notes)
                added.append(
                    Note(
                        id=note_id,
                        onset=final_start,
                        duration=final_duration,
                        pitch=Pitch.from_midi(midi),
                    )
                )
            voices.append(
                change_record(
                    voice,
                    notes=tuple(
                        sorted((*kept, *added), key=lambda item: (item.onset, item.id))
                    ),
                )
            )
        else:
            voices.append(voice)
    score = change_record(trimmed, chords=chords, voices=tuple(voices))
    detail = {
        "chord_id": chord_id,
        "final_bar": last_bar.number,
        "final_start": str(final_start),
        "final_duration": str(final_duration),
        "cadence_voice": cadence_voice,
    }
    return score, detail


def fit_ending(
    score: Score,
    *,
    target_position: Rational | None = None,
    target_seconds: Rational | None = None,
    target_frame: int | None = None,
    clock: MusicalClock | None = None,
    modes: tuple[str, ...] | list[str] | None = None,
) -> tuple[CompositionCandidate, ...]:
    """Fit an ending to a picture time or musical position with several candidates."""
    if target_frame is not None and clock is None:
        raise ValueError("target_frame requires a MusicalClock")
    if clock is None:
        clock_for_time = MusicalClock(meter=score.meter, tempo=score.tempo)
    else:
        clock_for_time = clock
    original_seconds = clock_for_time.seconds_at(score.length)
    if target_seconds is None and target_frame is not None and clock is not None:
        target_seconds_resolved = clock.frame_to_seconds(target_frame)
    elif target_seconds is not None:
        target_seconds_resolved = Fraction(target_seconds)
    elif target_position is not None:
        target_seconds_resolved = clock_for_time.seconds_at(Fraction(target_position))
    else:
        target_seconds_resolved = original_seconds
    if target_seconds_resolved <= 0:
        raise ValueError("Ending fit target seconds must be positive")
    if target_position is not None:
        target_position_resolved = Fraction(target_position)
    elif target_seconds is not None or target_frame is not None:
        target_position_resolved = clock_for_time.position_at_seconds(
            target_seconds_resolved
        )
    else:
        target_position_resolved = score.length
    if target_position_resolved <= 0:
        raise ValueError("Ending fit target position must be positive")
    chosen = (
        list(modes)
        if modes is not None
        else ["trim", "cadence", "time-fit"]
    )
    for mode in chosen:
        if mode not in ("trim", "cadence", "time-fit", "tempo-rall"):
            raise ValueError(f"Unknown ending-fit mode: {mode}")
    candidates: list[CompositionCandidate] = []
    for mode in chosen:
        if mode in ("trim", "cadence"):
            trimmed = _trim_score(score, target_position_resolved)
            if mode == "cadence":
                candidate_score, detail = _cadence_score(
                    trimmed, score.key.tonic, score.key.mode
                )
                operation = {
                    "op": "fit_ending",
                    "mode": mode,
                    "target_position": str(target_position_resolved),
                    **detail,
                }
                hints: list[Hint] = [
                    Hint(
                        kind="cadence",
                        severity="info",
                        message=(
                            f"Final bar {detail['final_bar']} resolves to tonic "
                            f"{score.key.name}"
                        ),
                        position=Fraction(detail["final_start"]),
                        bar=int(detail["final_bar"]),
                        detail={"chord": detail["chord_id"]},
                    )
                ]
            else:
                candidate_score = trimmed
                operation = {
                    "op": "fit_ending",
                    "mode": mode,
                    "target_position": str(target_position_resolved),
                }
                hints = [
                    Hint(
                        kind="structure",
                        severity="info",
                        message=(
                            f"Score trimmed to {target_position_resolved} "
                            f"({float(target_seconds_resolved):.3f}s target)"
                        ),
                        value=float(target_seconds_resolved),
                    )
                ]
            hints.append(
                Hint(
                    kind="tempo",
                    severity="info",
                    message=(
                        f"Candidate ends at {candidate_score.tempo.seconds_at(candidate_score.length)}s "
                        f"in the source tempo map"
                    ),
                    value=float(candidate_score.tempo.seconds_at(candidate_score.length)),
                )
            )
            hints.extend(
                composition_hints(
                    candidate_score,
                    include_voice_leading=False,
                    include_breath=False,
                    include_bowing=False,
                    include_density=False,
                )
            )
            candidates.append(
                CompositionCandidate(
                    id=f"{score.id}-ending-{mode}",
                    kind="ending",
                    title=f"Ending fit: {mode}",
                    description=(
                        f"Fit the ending to position {target_position_resolved} "
                        f"using {mode}."
                    ),
                    score=candidate_score,
                    hints=tuple(hints),
                    operations=(operation,),
                    parameters={
                        "mode": mode,
                        "target_position": str(target_position_resolved),
                        "target_seconds": str(target_seconds_resolved),
                        "source_seconds": str(original_seconds),
                    },
                    source_score_id=score.id,
                )
            )
        elif mode == "time-fit":
            factor = original_seconds / target_seconds_resolved
            from .clock import TempoEvent, TempoMap

            events = []
            for event in score.tempo.events:
                ramp = None
                if event.ramp is not None:
                    ramp = change_record(
                        event.ramp,
                        end_bpm=event.ramp.end_bpm * factor,
                    )
                events.append(
                    change_record(
                        event,
                        bpm=event.bpm * factor,
                        ramp=ramp,
                    )
                )
            tempo = TempoMap(events=tuple(events))
            candidate_score = change_record(score, tempo=tempo)
            new_seconds = score.tempo.seconds_at(score.length) / factor
            hints = [
                Hint(
                    kind="tempo",
                    severity="info",
                    message=(
                        f"Tempo scaled by {float(factor):.6f} to finish at "
                        f"{float(target_seconds_resolved):.3f}s without cutting notes"
                    ),
                    value=float(factor),
                    detail={
                        "factor": str(factor),
                        "new_seconds": str(new_seconds),
                    },
                ),
                Hint(
                    kind="structure",
                    severity="info",
                    message=(
                        "Full score content retained; tempo map retimed to the picture ending"
                    ),
                ),
            ]
            candidates.append(
                CompositionCandidate(
                    id=f"{score.id}-ending-{mode}",
                    kind="ending",
                    title="Ending fit: time-fit",
                    description=(
                        f"Retime the full score with a tempo scale so it ends at "
                        f"{target_seconds_resolved}s."
                    ),
                    score=candidate_score,
                    hints=tuple(hints),
                    operations=(
                        {
                            "op": "fit_ending",
                            "mode": mode,
                            "target_seconds": str(target_seconds_resolved),
                            "tempo_factor": str(factor),
                        },
                    ),
                    parameters={
                        "mode": mode,
                        "target_seconds": str(target_seconds_resolved),
                        "tempo_factor": str(factor),
                        "source_seconds": str(original_seconds),
                    },
                    source_score_id=score.id,
                )
            )
        else:  # tempo-rall
            factor = original_seconds / target_seconds_resolved
            # Keep the opening tempo and place a final-bar ramp toward the
            # scaled finish tempo so the cue lands on the target.
            from .clock import TempoEvent, TempoMap

            events_list = list(score.tempo.events)
            if events_list[-1].ramp is not None:
                events_list[-1] = change_record(events_list[-1], ramp=None)
            last_event = events_list[-1]
            events_list[-1] = change_record(
                last_event, bpm=last_event.bpm
            )
            bars = score.meter.bars_until(score.length)
            final_start = bars[-1].start if bars else Fraction(0)
            tempo_before = score.tempo.bpm_at(final_start)
            # Find bpm at final bar under the original map; then choose end bpm
            # so the final bar duration scales by 1/factor.
            original_final_start_seconds = score.tempo.seconds_at(final_start)
            final_seconds = original_seconds - original_final_start_seconds
            target_final_seconds = final_seconds / factor
            if final_start >= score.length or final_seconds <= 0:
                candidate_score = change_record(
                    score,
                    tempo=TempoMap(events=tuple(events_list)),
                )
                rall_factor = factor
            else:
                # Linear spq ramp average spq over final bar:
                # seconds = L * (spq_start + spq_end) / 2
                length_q = score.length - final_start
                spq_start = Fraction(60) / tempo_before
                target_avg = target_final_seconds / length_q
                spq_end = target_avg * 2 - spq_start
                if spq_end <= 0:
                    spq_end = spq_start
                end_bpm = Fraction(60) / spq_end
                if final_start == 0 or events_list[-1].at >= final_start:
                    if events_list[-1].at == final_start:
                        events_list[-1] = TempoEvent(
                            at=final_start,
                            bpm=tempo_before,
                            ramp=change_record(
                                last_event.ramp,
                                end_at=score.length,
                                end_bpm=end_bpm,
                            )
                            if last_event.ramp is not None
                            else _make_ramp(score.length, end_bpm),
                        )
                    else:
                        events_list.append(
                            TempoEvent(
                                at=final_start,
                                bpm=tempo_before,
                                ramp=_make_ramp(score.length, end_bpm),
                            )
                        )
                else:
                    events_list.append(
                        TempoEvent(
                            at=final_start,
                            bpm=tempo_before,
                            ramp=_make_ramp(score.length, end_bpm),
                        )
                    )
                # Recompute actual seconds with the ramp to verify target.
                candidate_tempo = TempoMap(events=tuple(events_list))
                verify = candidate_tempo.seconds_at(score.length)
                if verify != target_seconds_resolved:
                    # Correct the end bpm algebraically for exact linear-spq
                    # integration: final_seconds = L * (spq_start + spq_end)/2.
                    spq_end = spq_start + 2 * (
                        target_final_seconds - length_q * spq_start
                    ) / length_q
                    if spq_end <= 0:
                        spq_end = spq_start
                    end_bpm = Fraction(60) / spq_end
                    rall_factor = float(
                        Fraction(60) / end_bpm / (Fraction(60) / tempo_before)
                    )
                    events_list[-1] = TempoEvent(
                        at=final_start,
                        bpm=tempo_before,
                        ramp=_make_ramp(score.length, end_bpm),
                    )
                else:
                    rall_factor = float(
                        Fraction(60) / end_bpm / (Fraction(60) / tempo_before)
                    )
                candidate_score = change_record(
                    score,
                    tempo=TempoMap(events=tuple(events_list)),
                )
            final_seconds_calc = candidate_score.tempo.seconds_at(
                candidate_score.length
            )
            hints = [
                Hint(
                    kind="tempo",
                    severity="info",
                    message=(
                        f"Final-bar tempo ramp retimes the ending to "
                        f"{float(final_seconds_calc):.3f}s (target "
                        f"{float(target_seconds_resolved):.3f}s)"
                    ),
                    value=float(final_seconds_calc),
                    detail={
                        "target_seconds": str(target_seconds_resolved),
                        "final_start": str(final_start),
                        "rall_factor": float(rall_factor),
                    },
                ),
                Hint(
                    kind="structure",
                    severity="info",
                    message="Earlier bars retain their original tempo and content",
                ),
            ]
            candidates.append(
                CompositionCandidate(
                    id=f"{score.id}-ending-{mode}",
                    kind="ending",
                    title="Ending fit: tempo-rall",
                    description=(
                        "Keep earlier bars at tempo and ramp the final bar to land on "
                        "the target ending time."
                    ),
                    score=candidate_score,
                    hints=tuple(hints),
                    operations=(
                        {
                            "op": "fit_ending",
                            "mode": mode,
                            "target_seconds": str(target_seconds_resolved),
                            "ramp_start": str(final_start),
                            "ramp_end": str(score.length),
                        },
                    ),
                    parameters={
                        "mode": mode,
                        "target_seconds": str(target_seconds_resolved),
                        "source_seconds": str(original_seconds),
                        "computed_seconds": str(final_seconds_calc),
                    },
                    source_score_id=score.id,
                )
            )
    return tuple(candidates)


def _make_ramp(end_at: Fraction, end_bpm: Fraction):
    from .clock import TempoRamp

    return TempoRamp(end_at=end_at, end_bpm=end_bpm)
