"""Edit-to-picture projections and linked score revision controls.

All lanes share one musical clock and expose exact rational musical positions,
derived picture frames and audio samples.  Editing helpers mutate ordinary
``ScoreDocument`` records so undo/redo, JSON round-tripping and the single
edit engine remain intact.  Score, performance, instrument resolution and
stem/bus records are linked and verified by digest before projection.
"""

from __future__ import annotations

from collections.abc import Sequence
from fractions import Fraction
from typing import Any, Literal

from pydantic import Field, JsonValue, model_validator

from ..model import Id
from ..timing import Rational, Record
from .clock import MusicalClock, TempoEvent, TempoMap
from .compose import HitCue, HitSuggestion, spot_hits
from .instruments import (
    InstrumentEnvironment,
    InstrumentIndex,
    build_default_index,
    map_instruction,
)
from .models import (
    ControllerEvent,
    Diagnostic,
    Note,
    NotePerformance,
    PedalEvent,
    Performance,
    Pitch,
    RenderPlan,
    Score,
    Tuplet,
    Voice,
    performance_digest,
    score_digest,
)
from .performance import dynamic_level_at, effective_velocity
from .reflow import Conflict, Lock, LockAnalysis, resolve_locks
from .render import build_render_plan
from .session import (
    ScoreDocument,
    apply_to_document,
    change_record,
    regenerate_performance,
    transpose_notes,
)

__all__ = [
    "BarRevisionResult",
    "EditToPictureView",
    "ExpressionPoint",
    "HandPlayedPreservation",
    "HitRefitChoice",
    "HitRefitPlan",
    "LockChoiceApplication",
    "LockConflictChoice",
    "MeterLaneEntry",
    "NotationEntry",
    "PianoRollEntry",
    "ScorePerformanceStemLink",
    "SustainPoint",
    "TempoLaneEntry",
    "VelocityPoint",
    "apply_hit_refit_choice",
    "apply_lock_resolution",
    "build_edit_view",
    "refit_hit_plan",
    "revise_bars_preserving_hand_played",
    "score_performance_stem_link",
    "set_articulation",
    "set_expression_point",
    "set_sustain_point",
    "set_sustain_span",
    "set_velocity",
]

_ARROW_DURATIONS = (
    ("whole", Fraction(4)),
    ("half", Fraction(2)),
    ("quarter", Fraction(1)),
    ("eighth", Fraction(1, 2)),
    ("16th", Fraction(1, 4)),
    ("32nd", Fraction(1, 8)),
    ("64th", Fraction(1, 16)),
)


class PianoRollEntry(Record):
    note_id: Id
    voice: Id
    midi: int | None = Field(default=None, ge=0, le=127)
    pitch: str | None = None
    onset: Rational
    duration: Rational = Field(gt=0)
    end: Rational
    start_seconds: Rational = Field(ge=0)
    end_seconds: Rational = Field(ge=0)
    start_frame: int = Field(ge=0)
    end_frame: int = Field(ge=0)
    start_sample: int = Field(ge=0)
    end_sample: int = Field(ge=0)
    velocity: int | None = Field(default=None, ge=1, le=127)
    effective_velocity: int = Field(ge=1, le=127)
    is_rest: bool = False
    articulations: tuple[str, ...] = ()
    resolved_articulation: str | None = None
    hand_played: bool = False
    manual: bool = False
    manual_velocity: bool = False
    manual_articulation: bool = False
    timing_offset: Rational = Fraction(0)
    duration_ratio: float = Field(default=1.0, gt=0.05, le=4)


class MeterLaneEntry(Record):
    bar: int = Field(ge=0)
    start: Rational = Field(ge=0)
    end: Rational = Field(gt=0)
    length: Rational = Field(gt=0)
    numerator: int = Field(ge=1)
    denominator: int = Field(ge=1)
    pickup: bool = False
    start_seconds: Rational = Field(ge=0)
    end_seconds: Rational = Field(ge=0)
    start_frame: int = Field(ge=0)
    end_frame: int = Field(ge=0)
    start_sample: int = Field(ge=0)
    end_sample: int = Field(ge=0)


class TempoLaneEntry(Record):
    at: Rational = Field(ge=0)
    bpm: Rational = Field(gt=0)
    ramp: dict[str, JsonValue] | None = None
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    sample: int = Field(ge=0)
    bar: int = Field(ge=0)


class NotationEntry(Record):
    note_id: Id
    voice: Id
    bar: int = Field(ge=0)
    beat: int = Field(ge=1)
    beat_offset: Rational = Field(ge=0)
    onset: Rational = Field(ge=0)
    duration: Rational = Field(gt=0)
    is_rest: bool
    step: str | None = None
    alter: int | None = None
    octave: int | None = None
    midi: int | None = Field(default=None, ge=0, le=127)
    written_midi: int | None = None
    display_pitch: str | None = None
    duration_name: str
    duration_dots: int = Field(default=0, ge=0, le=3)
    tie: str = "none"
    tuplet: Tuplet | None = None
    beam_group: str | None = None
    staff: int = Field(ge=1, le=4)
    clef: str


class VelocityPoint(Record):
    note_id: Id
    voice: Id
    at: Rational = Field(ge=0)
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    velocity: int = Field(ge=1, le=127)
    manual: bool = False
    source: Literal["performance", "note", "dynamic-default"]


class SustainPoint(Record):
    event_id: Id | None = None
    voice: Id | None = None
    at: Rational = Field(ge=0)
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    sample: int = Field(ge=0)
    down: bool
    manual: bool = False


class ArticulationPoint(Record):
    note_id: Id
    voice: Id
    requested: str
    resolved: str
    available: tuple[str, ...] = ()
    substituted: bool = False
    manual: bool = False
    at: Rational = Field(ge=0)
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)


class ExpressionPoint(Record):
    id: str
    voice: Id | None = None
    at: Rational = Field(ge=0)
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    value: float = Field(ge=0, le=127)
    controller: int = Field(default=11, ge=0, le=127)
    source: Literal["controller", "dynamic"]
    manual: bool = False
    label: str = ""


class VoiceStemLink(Record):
    voice: Id
    instrument: Id
    engine: str
    source: str
    resolution_checksum: str
    bus: Id
    stem_ids: tuple[Id, ...] = ()
    frozen_reference: str | None = None
    note_count: int = Field(ge=0)
    performance_note_count: int = Field(ge=0)
    performance_controller_count: int = Field(ge=0)
    performance_pedal_count: int = Field(ge=0)


class ScorePerformanceStemLink(Record):
    format: Literal["openscissors.scoring.links/1"] = (
        "openscissors.scoring.links/1"
    )
    score_id: Id
    performance_id: Id
    plan_id: Id
    score_digest: str
    performance_digest: str
    voices: tuple[VoiceStemLink, ...] = ()
    master_stem_id: Id | None = None
    dry_stem_id: Id | None = None
    wet_stem_id: Id | None = None


class EditToPictureView(Record):
    format: Literal["openscissors.scoring.edit_view/1"] = (
        "openscissors.scoring.edit_view/1"
    )
    score_id: Id
    performance_id: Id
    plan_id: Id
    fps: Rational = Field(gt=0)
    sample_rate: int = Field(gt=0)
    range_start: Rational = Field(ge=0)
    range_end: Rational = Field(gt=0)
    bars: tuple[int, ...] = ()
    piano_roll: tuple[PianoRollEntry, ...] = ()
    meter_lane: tuple[MeterLaneEntry, ...] = ()
    tempo_lane: tuple[TempoLaneEntry, ...] = ()
    notation: tuple[NotationEntry, ...] = ()
    velocity_lane: tuple[VelocityPoint, ...] = ()
    sustain_lane: tuple[SustainPoint, ...] = ()
    articulation_lane: tuple[ArticulationPoint, ...] = ()
    expression_lane: tuple[ExpressionPoint, ...] = ()
    links: ScorePerformanceStemLink
    diagnostics: tuple[Diagnostic, ...] = ()

    @model_validator(mode="after")
    def check_ranges(self) -> EditToPictureView:
        if self.range_end <= self.range_start:
            raise ValueError("Edit view range end must be greater than start")
        return self


class HandPlayedPreservation(Record):
    phrase_id: Id
    voice: Id | None = None
    start: Rational = Field(ge=0)
    end: Rational = Field(gt=0)
    label: str = ""
    note_ids: tuple[Id, ...] = ()
    performance_records: tuple[NotePerformance, ...] = ()
    score_notes: tuple[Note, ...] = ()
    performance_unchanged: bool = True
    score_unchanged: bool = True


class BarRevisionResult(Record):
    format: Literal["openscissors.scoring.bar_revision/1"] = (
        "openscissors.scoring.bar_revision/1"
    )
    bars: tuple[int, ...] = ()
    range_start: Rational = Field(ge=0)
    range_end: Rational = Field(gt=0)
    transposed_note_ids: tuple[Id, ...] = ()
    added_note_ids: tuple[Id, ...] = ()
    regenerated_note_ids: tuple[Id, ...] = ()
    preserved_phrases: tuple[HandPlayedPreservation, ...] = ()
    links: ScorePerformanceStemLink
    document: ScoreDocument
    diagnostics: tuple[Diagnostic, ...] = ()


class LockConflictChoice(Record):
    object: str
    kind: Literal["link_mismatch", "dual_anchor"]
    resolution: Literal["follow_picture", "follow_musical", "unresolved"]
    lock_ids: tuple[Id, ...] = ()
    description: str
    proposed_frame: int | None = Field(default=None, ge=0)
    proposed_position: Rational | None = Field(default=None, ge=0)
    proposed_seconds: Rational = Field(ge=0)
    picture_seconds: Rational | None = None
    musical_seconds: Rational | None = None
    changes_ending: bool = False
    ending_preserved: bool = True


class LockChoiceApplication(Record):
    format: Literal["openscissors.scoring.lock_choice/1"] = (
        "openscissors.scoring.lock_choice/1"
    )
    object: str
    resolution: Literal["follow_picture", "follow_musical", "unresolved"]
    locks: tuple[Lock, ...] = ()
    analysis_before: LockAnalysis
    analysis_after: LockAnalysis
    ending_unchanged: bool = True


class HitRefitChoice(Record):
    id: Id
    kind: Literal[
        "snap_exact",
        "snap_previous_downbeat",
        "snap_next_downbeat",
        "snap_nearest_beat",
        "tempo_refit",
    ]
    label: str
    description: str
    target_position: Rational | None = Field(default=None, ge=0)
    target_seconds: Rational | None = Field(default=None, ge=0)
    target_frame: int | None = Field(default=None, ge=0)
    hit_error_samples: int = 0
    ending_seconds: Rational = Field(ge=0)
    ending_frame: int = Field(ge=0)
    ending_preserved: bool = True
    requires_conflict_resolution: bool = False
    conflict_resolutions: tuple[LockConflictChoice, ...] = ()
    candidate_score: Score | None = None
    operations: tuple[dict[str, JsonValue], ...] = ()


class HitRefitPlan(Record):
    format: Literal["openscissors.scoring.hit_refit/1"] = (
        "openscissors.scoring.hit_refit/1"
    )
    score_id: Id
    hit_frame: int = Field(ge=0)
    hit_seconds: Rational = Field(ge=0)
    hit_position: Rational | None = Field(default=None, ge=0)
    note_id: Id | None = None
    current_ending_seconds: Rational = Field(ge=0)
    current_ending_frame: int = Field(ge=0)
    ending_frame: int = Field(ge=0)
    ending_preserved: bool = True
    suggestion: HitSuggestion
    conflicts: tuple[Conflict, ...] = ()
    lock_choices: tuple[LockConflictChoice, ...] = ()
    choices: tuple[HitRefitChoice, ...] = ()
    recommended: Id | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


# ---------------------------------------------------------------------------
# Linked score / performance / stem records
# ---------------------------------------------------------------------------


def score_performance_stem_link(
    score: Score, performance: Performance, plan: RenderPlan
) -> ScorePerformanceStemLink:
    """Verify score/performance digests against a plan and link voices to stems."""
    if performance.score_id != score.id:
        raise ValueError("Performance score_id does not match the score")
    if plan.score_id != score.id or plan.performance_id != performance.id:
        raise ValueError(
            "Render plan is not linked to this score/performance; rebuild the plan"
        )
    if plan.score_digest != score_digest(score):
        raise ValueError("Render plan score digest is stale; rebuild the plan")
    if plan.performance_digest != performance_digest(performance):
        raise ValueError("Render plan performance digest is stale; rebuild the plan")
    performance_note_ids = {item.note_id for item in performance.notes}
    voice_links: list[VoiceStemLink] = []
    for voice in score.voices:
        resolution = next(
            (item for item in plan.instruments if item.voice == voice.id), None
        )
        if resolution is None:
            raise ValueError(f"Render plan has no instrument resolution for voice {voice.id}")
        bus = next(
            (
                item
                for item in plan.session.buses
                if item.kind == "track" and item.voice == voice.id
            ),
            None,
        )
        bus_id = bus.id if bus is not None else f"track-{voice.id}"
        stem_ids = tuple(
            stem.id
            for stem in plan.stems
            if stem.bus == bus_id or stem.kind in ("master", "dry", "wet")
        )
        note_ids = {note.id for note in voice.notes}
        voice_links.append(
            VoiceStemLink(
                voice=voice.id,
                instrument=resolution.instrument,
                engine=resolution.engine,
                source=resolution.source,
                resolution_checksum=resolution.checksum,
                bus=bus_id,
                stem_ids=stem_ids,
                frozen_reference=resolution.frozen_reference,
                note_count=len(voice.notes),
                performance_note_count=len(note_ids & performance_note_ids),
                performance_controller_count=sum(
                    1
                    for item in performance.controllers
                    if item.voice in (None, voice.id)
                ),
                performance_pedal_count=sum(
                    1 for item in performance.pedal if item.voice in (None, voice.id)
                ),
            )
        )
    return ScorePerformanceStemLink(
        score_id=score.id,
        performance_id=performance.id,
        plan_id=plan.id,
        score_digest=plan.score_digest,
        performance_digest=plan.performance_digest,
        voices=tuple(voice_links),
        master_stem_id=next(
            (stem.id for stem in plan.stems if stem.kind == "master"), None
        ),
        dry_stem_id=next(
            (stem.id for stem in plan.stems if stem.kind == "dry"), None
        ),
        wet_stem_id=next(
            (stem.id for stem in plan.stems if stem.kind == "wet"), None
        ),
    )


# ---------------------------------------------------------------------------
# Projection: synchronized lanes and simple notation
# ---------------------------------------------------------------------------


def _duration_name(duration: Fraction) -> tuple[str, int]:
    for name, base in _ARROW_DURATIONS:
        for dots, ratio in (
            (0, Fraction(1)),
            (1, Fraction(3, 2)),
            (2, Fraction(7, 4)),
            (3, Fraction(15, 8)),
        ):
            if duration == base * ratio:
                return name, dots
    return "irregular", 0


def _move_note_onset(score: Score, note_id: str, onset: Fraction) -> Score:
    voices: list[Voice] = []
    found = False
    for voice in score.voices:
        notes: list[Note] = []
        for note in voice.notes:
            if note.id == note_id:
                found = True
                if note.is_rest:
                    raise ValueError(f"Note {note_id} is a rest and has no pitch hit")
                notes.append(change_record(note, onset=onset))
            else:
                notes.append(note)
        voices.append(change_record(voice, notes=tuple(notes)))
    if not found:
        raise ValueError(f"Unknown note: {note_id}")
    return change_record(score, voices=tuple(voices))


def _flush_beam_group(
    groups: dict[str, str],
    voice_id: str,
    bucket: list[Note],
    bucket_key: tuple[int, int] | None,
) -> None:
    if len(bucket) >= 2 and bucket_key is not None:
        label = f"{voice_id}:{bucket_key[0]}:{bucket_key[1]}"
        for item in bucket:
            groups[item.id] = label


def _beam_groups(
    clock: MusicalClock,
    score: Score,
    selected_entries: list[tuple[Voice, Note]],
) -> dict[str, str]:
    groups: dict[str, str] = {}
    for voice in score.voices:
        voice_id = voice.id
        ordered = sorted(
            (note for v, note in selected_entries if v.id == voice.id),
            key=lambda item: (item.onset, item.id),
        )
        bucket: list[Note] = []
        bucket_key: tuple[int, int] | None = None
        for note in ordered:
            if note.is_rest or note.duration > Fraction(1, 2) or note.duration <= 0:
                _flush_beam_group(groups, voice_id, bucket, bucket_key)
                bucket = []
                bucket_key = None
                continue
            bar = clock.meter.bar_for_position(note.onset)
            bar_start = clock.meter.bar_start(bar)
            beat_index = int((note.onset - bar_start) // Fraction(1))
            key = (bar, beat_index)
            if bucket_key is not None and key != bucket_key:
                _flush_beam_group(groups, voice_id, bucket, bucket_key)
                bucket = []
                bucket_key = None
            bucket.append(note)
            bucket_key = key
        _flush_beam_group(groups, voice_id, bucket, bucket_key)
    return groups


def build_edit_view(
    score: Score,
    performance: Performance | None = None,
    *,
    plan: RenderPlan | None = None,
    bars: Sequence[int] | None = None,
    start: Rational | None = None,
    end: Rational | None = None,
    voices: Sequence[str] | None = None,
    fps: Fraction | int | None = None,
    sample_rate: int | None = None,
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
) -> EditToPictureView:
    """Build synchronized piano-roll, meter, tempo, notation and controller lanes."""
    if performance is None:
        performance = Performance(id=f"perf-{score.id}", score_id=score.id)
    if performance.score_id != score.id:
        raise ValueError("Performance score_id must match the score ID")
    idx = index or build_default_index()
    plan_id = plan.id if plan is not None else f"plan-{score.id}"
    if plan is None:
        plan = build_render_plan(
            score,
            performance,
            plan_id=plan_id,
            fps=fps,
            sample_rate=sample_rate,
            index=idx,
            environment=environment,
            include_worker=False,
        )
    links = score_performance_stem_link(score, performance, plan)
    clock = MusicalClock(
        meter=plan.meter,
        tempo=plan.tempo,
        fps=plan.fps,
        sample_rate=plan.sample_rate,
    )
    valid_bars = {span.number for span in clock.meter.bars_until(score.length)}
    first_bar = min(valid_bars)
    last_bar = max(valid_bars)
    if bars is not None:
        chosen_bars = tuple(sorted(set(int(bar) for bar in bars)))
        if not chosen_bars:
            raise ValueError("At least one bar is required")
        for bar in chosen_bars:
            if bar not in valid_bars:
                raise ValueError(f"Bar {bar} lies outside the score")
        if chosen_bars[0] == 0 and clock.meter.pickup > 0:
            range_start = Fraction(0)
        else:
            range_start = clock.meter.bar_start(chosen_bars[0])
        range_end = clock.meter.bar_start(chosen_bars[-1] + 1)
    else:
        range_start = Fraction(start) if start is not None else Fraction(0)
        range_end = Fraction(end) if end is not None else Fraction(score.length)
        if range_start < 0:
            raise ValueError("Edit view start must not be negative")
        if range_end > score.length:
            raise ValueError("Edit view end must not exceed score length")
        if range_end <= range_start:
            raise ValueError("Edit view end must be greater than start")
        first = clock.meter.bar_for_position(range_start)
        last = clock.meter.bar_for_position(
            max(range_start, range_end - Fraction(1, 10**9))
        )
        chosen_bars = tuple(
            bar for bar in range(max(first, first_bar), min(last, last_bar) + 1)
            if bar in valid_bars
        )
    if voices is None:
        voice_filter = {voice.id for voice in score.voices}
    else:
        voice_filter = set(voices)
        unknown = voice_filter - {voice.id for voice in score.voices}
        if unknown:
            raise ValueError(f"Unknown voices: {sorted(unknown)}")
    selected: list[tuple[Voice, Note]] = [
        (voice, note)
        for voice in score.voices
        if voice.id in voice_filter
        for note in voice.notes
        if note.onset < range_end and note.end > range_start
    ]
    selected.sort(key=lambda pair: (pair[1].onset, pair[0].id, pair[1].id))
    perf_map = performance.note_map()
    beam_groups = _beam_groups(clock, score, selected)
    entry_by_instrument: dict[str, Any] = {}
    piano_roll: list[PianoRollEntry] = []
    notation: list[NotationEntry] = []
    velocity_lane: list[VelocityPoint] = []
    articulation_lane: list[ArticulationPoint] = []
    for voice, note in selected:
        perf = perf_map.get(note.id)
        entry = entry_by_instrument.get(voice.instrument)
        if entry is None:
            entry = idx.find(voice.instrument) or idx.entry("osc.piano")
            entry_by_instrument[voice.instrument] = entry
        requested_articulation = (
            perf.articulations[-1]
            if perf is not None and perf.articulations
            else (note.articulations[-1] if note.articulations else "sustain")
        )
        mapped = map_instruction(entry, requested_articulation)
        resolved = str(mapped.get("resolved_articulation") or "sustain")
        substituted = bool(mapped.get("substituted", False))
        velocity = effective_velocity(note, score, voice.id, performance)
        start_seconds = clock.seconds_at(note.onset)
        end_seconds = clock.seconds_at(note.end)
        hand_played = performance.is_hand_played(voice.id, note.onset)
        manual = bool(note.manual or (perf is not None and perf.is_manual()) or hand_played)
        piano_roll.append(
            PianoRollEntry(
                note_id=note.id,
                voice=voice.id,
                midi=note.midi,
                pitch=str(note.pitch) if note.pitch is not None else None,
                onset=note.onset,
                duration=note.duration,
                end=note.end,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                start_frame=clock.seconds_to_frame(start_seconds),
                end_frame=clock.seconds_to_frame(end_seconds),
                start_sample=clock.seconds_to_sample(start_seconds),
                end_sample=clock.seconds_to_sample(end_seconds),
                velocity=note.velocity,
                effective_velocity=velocity,
                is_rest=note.is_rest,
                articulations=note.articulations,
                resolved_articulation=resolved if not note.is_rest else None,
                hand_played=hand_played,
                manual=manual,
                manual_velocity=bool(perf.manual_velocity) if perf else False,
                manual_articulation=bool(perf.manual_articulation) if perf else False,
                timing_offset=perf.timing_offset if perf else Fraction(0),
                duration_ratio=perf.duration_ratio if perf else 1.0,
            )
        )
        bar = clock.meter.bar_for_position(note.onset)
        bar_start = clock.meter.bar_start(bar)
        beat_offset = note.onset - bar_start
        duration_name, dots = _duration_name(note.duration)
        if note.is_rest:
            step = alter = octave = written_midi = display_pitch = None
        else:
            assert note.pitch is not None
            written_midi = voice.transposition.written_midi(note.pitch.midi)
            if 0 <= written_midi <= 127:
                written = Pitch.from_midi(written_midi)
                step, alter, octave = written.step, written.alter, written.octave
                display_pitch = str(written)
            else:
                step, alter, octave = note.pitch.step, note.pitch.alter, note.pitch.octave
                display_pitch = str(note.pitch)
        notation.append(
            NotationEntry(
                note_id=note.id,
                voice=voice.id,
                bar=bar,
                beat=int(beat_offset) + 1,
                beat_offset=beat_offset,
                onset=note.onset,
                duration=note.duration,
                is_rest=note.is_rest,
                step=step,
                alter=alter,
                octave=octave,
                midi=note.midi,
                written_midi=written_midi,
                display_pitch=display_pitch,
                duration_name=duration_name,
                duration_dots=dots,
                tie=note.tie,
                tuplet=note.tuplet,
                beam_group=beam_groups.get(note.id),
                staff=voice.staff,
                clef=voice.clef,
            )
        )
        if note.is_rest:
            continue
        if perf is not None and perf.velocity is not None:
            velocity_source: Literal["performance", "note", "dynamic-default"] = "performance"
            velocity_manual = perf.manual_velocity
        elif note.velocity is not None:
            velocity_source = "note"
            velocity_manual = False
        else:
            velocity_source = "dynamic-default"
            velocity_manual = False
        velocity_lane.append(
            VelocityPoint(
                note_id=note.id,
                voice=voice.id,
                at=note.onset,
                seconds=start_seconds,
                frame=clock.seconds_to_frame(start_seconds),
                velocity=velocity,
                manual=velocity_manual,
                source=velocity_source,
            )
        )
        articulation_lane.append(
            ArticulationPoint(
                note_id=note.id,
                voice=voice.id,
                requested=requested_articulation,
                resolved=resolved,
                available=tuple(item.name for item in entry.articulations),
                substituted=substituted,
                manual=bool(perf.manual_articulation) if perf else False,
                at=note.onset,
                seconds=start_seconds,
                frame=clock.seconds_to_frame(start_seconds),
            )
        )
    meter_lane: list[MeterLaneEntry] = []
    for bar in chosen_bars:
        point = clock.bar_time_point(bar)
        meter_lane.append(
            MeterLaneEntry(
                bar=point.bar,
                start=point.start_position,
                end=point.end_position,
                length=point.end_position - point.start_position,
                numerator=point.numerator,
                denominator=point.denominator,
                pickup=point.pickup,
                start_seconds=point.start_seconds,
                end_seconds=point.end_seconds,
                start_frame=point.start_frame,
                end_frame=point.end_frame,
                start_sample=point.start_sample,
                end_sample=point.end_sample,
            )
        )
    tempo_lane: list[TempoLaneEntry] = []
    for event in score.tempo.events:
        if event.at > range_end:
            continue
        point = clock.position_time_point(event.at)
        tempo_lane.append(
            TempoLaneEntry(
                at=event.at,
                bpm=event.bpm,
                ramp=event.ramp.model_dump(mode="json") if event.ramp else None,
                seconds=point.seconds,
                frame=point.frame,
                sample=point.sample,
                bar=clock.meter.bar_for_position(event.at),
            )
        )
    sustain_lane: list[SustainPoint] = []
    for event in performance.pedal:
        if event.voice is not None and event.voice not in voice_filter:
            continue
        if not (range_start <= event.at <= range_end):
            continue
        seconds = clock.seconds_at(event.at)
        sustain_lane.append(
            SustainPoint(
                event_id=event.id,
                voice=event.voice,
                at=event.at,
                seconds=seconds,
                frame=clock.seconds_to_frame(seconds),
                sample=clock.seconds_to_sample(seconds),
                down=event.down,
                manual=event.manual,
            )
        )
    expression_lane: list[ExpressionPoint] = []
    for event in performance.controllers:
        if event.controller != 11:
            continue
        if event.voice is not None and event.voice not in voice_filter:
            continue
        if not (range_start <= event.at <= range_end):
            continue
        seconds = clock.seconds_at(event.at)
        expression_lane.append(
            ExpressionPoint(
                id=event.id,
                voice=event.voice,
                at=event.at,
                seconds=seconds,
                frame=clock.seconds_to_frame(seconds),
                value=event.value,
                controller=event.controller,
                source="controller",
                manual=event.manual,
                label=event.label,
            )
        )
    for dynamic in score.dynamics:
        if dynamic.voice is not None and dynamic.voice not in voice_filter:
            continue
        if not (range_start <= dynamic.at <= range_end):
            continue
        seconds = clock.seconds_at(dynamic.at)
        expression_lane.append(
            ExpressionPoint(
                id=f"dynamic:{dynamic.id}",
                voice=dynamic.voice,
                at=dynamic.at,
                seconds=seconds,
                frame=clock.seconds_to_frame(seconds),
                value=round(dynamic_level_at(score, dynamic.voice, dynamic.at) * 127, 3),
                controller=11,
                source="dynamic",
                manual=False,
                label=f"dynamic:{dynamic.marking}",
            )
        )
    expression_lane.sort(key=lambda item: (item.at, item.source, item.id))
    return EditToPictureView(
        score_id=score.id,
        performance_id=performance.id,
        plan_id=plan.id,
        fps=plan.fps,
        sample_rate=plan.sample_rate,
        range_start=range_start,
        range_end=range_end,
        bars=chosen_bars,
        piano_roll=tuple(piano_roll),
        meter_lane=tuple(meter_lane),
        tempo_lane=tuple(sorted(tempo_lane, key=lambda item: (item.at, item.bpm))),
        notation=tuple(notation),
        velocity_lane=tuple(velocity_lane),
        sustain_lane=tuple(sorted(sustain_lane, key=lambda item: (item.at, item.event_id or ""))),
        articulation_lane=tuple(articulation_lane),
        expression_lane=tuple(expression_lane),
        links=links,
        diagnostics=plan.diagnostics,
    )


# ---------------------------------------------------------------------------
# Linked score edit controls
# ---------------------------------------------------------------------------


def _upsert_note_performance(performance: Performance, record: NotePerformance) -> Performance:
    items = [item for item in performance.notes if item.note_id != record.note_id]
    items.append(record)
    items.sort(key=lambda item: item.note_id)
    return change_record(performance, notes=tuple(items))


def _perform_score_edit(doc: ScoreDocument, transform) -> ScoreDocument:
    return apply_to_document(doc, transform)


def set_velocity(
    doc: ScoreDocument, note_id: str, velocity: int, *, manual: bool = True
) -> ScoreDocument:
    """Set the performance velocity override linked to a score note."""
    _voice, note = doc.score.note(note_id)
    if note.is_rest:
        raise ValueError(f"Rest {note_id} has no velocity control")
    if isinstance(velocity, bool) or not 1 <= int(velocity) <= 127:
        raise ValueError("Velocity must lie in 1..127")
    existing = doc.performance.note_map().get(note_id) or NotePerformance(note_id=note_id)
    record = change_record(
        existing, velocity=int(velocity), manual_velocity=bool(manual)
    )
    updated = _upsert_note_performance(doc.performance, record)
    return _perform_score_edit(doc, lambda score, _perf: (score, updated))


def set_articulation(
    doc: ScoreDocument, note_id: str, articulation: str | None, *, manual: bool = True
) -> ScoreDocument:
    """Set or clear the linked performance articulation override for a note."""
    _voice, note = doc.score.note(note_id)
    if note.is_rest:
        raise ValueError(f"Rest {note_id} has no articulation control")
    existing = doc.performance.note_map().get(note_id) or NotePerformance(note_id=note_id)
    if articulation is None:
        record = change_record(
            existing, articulations=(), manual_articulation=False
        )
    else:
        if not isinstance(articulation, str) or not articulation.strip():
            raise ValueError("Articulation must be a non-empty name or None")
        record = change_record(
            existing,
            articulations=(articulation.strip(),),
            manual_articulation=bool(manual),
        )
    updated = _upsert_note_performance(doc.performance, record)
    return _perform_score_edit(doc, lambda score, _perf: (score, updated))


def set_expression_point(
    doc: ScoreDocument,
    *,
    at: Rational,
    value: float,
    voice: Id | None = None,
    controller: int = 11,
    manual: bool = True,
    event_id: str | None = None,
) -> ScoreDocument:
    """Add or update a manual expression/controller point at an exact position."""
    position = Fraction(at)
    if position < 0:
        raise ValueError("Expression position cannot be negative")
    if not 0 <= int(controller) <= 127:
        raise ValueError("Controller number must lie in 0..127")
    numeric = float(value)
    if not 0.0 <= numeric <= 127.0:
        raise ValueError("Expression value must lie in 0..127")
    if voice is not None and voice not in {item.id for item in doc.score.voices}:
        raise ValueError(f"Unknown voice: {voice}")
    events = list(doc.performance.controllers)
    existing = None
    if event_id is not None:
        existing = next((item for item in events if item.id == event_id), None)
    else:
        existing = next(
            (
                item
                for item in events
                if item.controller == int(controller)
                and item.voice == voice
                and item.at == position
            ),
            None,
        )
    if existing is not None:
        updated_event = change_record(existing, value=numeric, manual=bool(manual))
        events = [
            updated_event if item.id == existing.id else item for item in events
        ]
    else:
        used = {item.id for item in events}
        if event_id is not None:
            if event_id in used:
                raise ValueError(f"Controller event ID already exists: {event_id}")
            new_id = event_id
        else:
            index = len(events) + 1
            new_id = f"expr-{voice or 'all'}-{index}"
            while new_id in used:
                index += 1
                new_id = f"expr-{voice or 'all'}-{index}"
        events.append(
            ControllerEvent(
                id=new_id,
                at=position,
                controller=int(controller),
                value=numeric,
                voice=voice,
                manual=bool(manual),
                label="expression",
            )
        )
    events.sort(key=lambda item: (item.at, item.id))
    updated = change_record(doc.performance, controllers=tuple(events))
    return _perform_score_edit(doc, lambda score, _perf: (score, updated))


def set_sustain_point(
    doc: ScoreDocument,
    *,
    at: Rational,
    down: bool,
    voice: Id | None = None,
    manual: bool = True,
    event_id: str | None = None,
) -> ScoreDocument:
    """Add or update a sustain pedal event at an exact musical position."""
    position = Fraction(at)
    if position < 0:
        raise ValueError("Sustain position cannot be negative")
    events = list(doc.performance.pedal)
    existing = None
    if event_id is not None:
        existing = next((item for item in events if item.id == event_id), None)
    else:
        existing = next(
            (item for item in events if item.voice == voice and item.at == position),
            None,
        )
    if existing is not None:
        updated_event = change_record(
            existing, down=bool(down), manual=bool(manual)
        )
        events = [
            updated_event if item.id == existing.id else item for item in events
        ]
    else:
        used = {item.id for item in events}
        if event_id is not None:
            if event_id in used:
                raise ValueError(f"Pedal event ID already exists: {event_id}")
            new_id = event_id
        else:
            index = len(events) + 1
            new_id = f"pedal-{voice or 'all'}-{index}"
            while new_id in used:
                index += 1
                new_id = f"pedal-{voice or 'all'}-{index}"
        events.append(
            PedalEvent(
                id=new_id,
                at=position,
                down=bool(down),
                voice=voice,
                manual=bool(manual),
            )
        )
    events.sort(key=lambda item: (item.at, item.id))
    updated = change_record(doc.performance, pedal=tuple(events))
    return _perform_score_edit(doc, lambda score, _perf: (score, updated))


def set_sustain_span(
    doc: ScoreDocument,
    *,
    voice: Id | None,
    start: Rational,
    end: Rational,
    down_id: str | None = None,
    up_id: str | None = None,
) -> ScoreDocument:
    """Replace pedal events inside ``[start, end]`` with a manual down/up pair."""
    begin = Fraction(start)
    finish = Fraction(end)
    if begin < 0 or finish <= begin:
        raise ValueError("Sustain span requires 0 <= start < end")
    existing = [
        item
        for item in doc.performance.pedal
        if item.voice == voice and begin <= item.at <= finish
    ]
    if existing:
        used = {item.id for item in doc.performance.pedal}
        down_identifier = down_id or existing[0].id
        up_identifier = up_id or (
            f"{down_identifier}-up" if f"{down_identifier}-up" not in used else None
        )
    else:
        used = {item.id for item in doc.performance.pedal}
        down_identifier = down_id or f"pedal-{voice or 'all'}-{begin}"
        up_identifier = up_id
    if down_identifier in used and down_id is not None and not any(
        item.id == down_id for item in existing
    ):
        raise ValueError(f"Pedal event ID already exists: {down_identifier}")
    if up_identifier is None or (up_identifier in used and up_id is not None and not any(
        item.id == up_id for item in existing
    )):
        index = len(used) + 1
        candidate = f"pedal-{voice or 'all'}-up-{index}"
        while candidate in used:
            index += 1
            candidate = f"pedal-{voice or 'all'}-up-{index}"
        up_identifier = candidate
    if up_identifier == down_identifier:
        raise ValueError("Sustain down and up events require distinct IDs")
    kept = [
        item
        for item in doc.performance.pedal
        if not (item.voice == voice and begin <= item.at <= finish)
    ]
    kept.append(
        PedalEvent(
            id=down_identifier, at=begin, down=True, voice=voice, manual=True
        )
    )
    kept.append(
        PedalEvent(id=up_identifier, at=finish, down=False, voice=voice, manual=True)
    )
    kept.sort(key=lambda item: (item.at, item.id))
    updated = change_record(doc.performance, pedal=tuple(kept))
    return _perform_score_edit(doc, lambda score, _perf: (score, updated))


def revise_bars_preserving_hand_played(
    doc: ScoreDocument,
    *,
    bars: Sequence[int],
    transpose_semitones: int = 0,
    added_notes: Sequence[Note] = (),
    seed: int = 1,
    timing: float = 0.02,
    velocity: float = 0.06,
    duration: float = 0.02,
    articulation: float = 0.0,
    regenerate: bool = True,
    plan_id: str | None = None,
    fps: Fraction | int = 30,
    sample_rate: int = 48000,
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
) -> BarRevisionResult:
    """Revise selected bars while preserving hand-played phrase material."""
    ordered_bars = tuple(sorted({int(bar) for bar in bars}))
    if not ordered_bars:
        raise ValueError("At least one bar is required")
    valid_bars = {span.number for span in doc.score.meter.bars_until(doc.score.length)}
    for bar in ordered_bars:
        if bar not in valid_bars:
            raise ValueError(f"Bar {bar} lies outside the score")
    range_start = doc.score.meter.bar_start(ordered_bars[0])
    range_end = doc.score.meter.bar_start(ordered_bars[-1] + 1)
    perf_map_before = doc.performance.note_map()
    phrases = [
        phrase
        for phrase in doc.performance.phrases
        if phrase.hand_played
        and phrase.start < range_end
        and phrase.end > range_start
    ]
    phrase_note_ids: set[str] = set()
    phrase_snapshots: list[dict[str, Any]] = []
    for phrase in phrases:
        notes_snapshot: list[Note] = []
        records_snapshot: list[NotePerformance] = []
        ids: list[str] = []
        for voice in doc.score.voices:
            if phrase.voice is not None and phrase.voice != voice.id:
                continue
            for note in voice.notes:
                if phrase.start <= note.onset < phrase.end:
                    ids.append(note.id)
                    phrase_note_ids.add(note.id)
                    notes_snapshot.append(note)
                    record = perf_map_before.get(note.id)
                    if record is not None:
                        records_snapshot.append(record)
        phrase_snapshots.append(
            {
                "phrase": phrase,
                "ids": tuple(sorted(ids)),
                "notes": tuple(notes_snapshot),
                "records": tuple(records_snapshot),
            }
        )
    selected_notes = [
        (voice, note)
        for voice in doc.score.voices
        for note in voice.notes
        if note.onset < range_end and note.end > range_start
    ]
    eligible_transpose = sorted(
        note.id
        for _voice, note in selected_notes
        if not note.is_rest and note.id not in phrase_note_ids
    )
    diagnostics: list[Diagnostic] = []
    transposed: list[str] = []
    if transpose_semitones:
        if not eligible_transpose:
            raise ValueError("No editable pitched notes lie in the selected bars")
        if any(note_id not in {
            item.id for _voice, item in selected_notes
        } for note_id in eligible_transpose):
            raise ValueError("Selected note vanished during revision")
        new_score = transpose_notes(doc.score, eligible_transpose, int(transpose_semitones))
        doc = _perform_score_edit(doc, lambda _score, _perf: (new_score, _perf))
        transposed = eligible_transpose
    added_ids: list[str] = []
    for note in added_notes:
        if not (range_start <= note.onset < range_end):
            raise ValueError(
                f"Added note {note.id} onset {note.onset} lies outside selected bars"
            )
        existing_ids = {item.id for voice in doc.score.voices for item in voice.notes}
        if note.id in existing_ids:
            raise ValueError(f"Note ID already exists: {note.id}")
        if not doc.score.voices:
            raise ValueError("Score has no voices")
        from .session import insert_note

        doc = insert_note(doc, doc.score.voices[0].id, note)
        added_ids.append(note.id)
    regenerated_ids: list[str] = []
    if regenerate:
        regenerated_performance = regenerate_performance(
            doc.score,
            doc.performance,
            bars=ordered_bars,
            seed=int(seed),
            timing=timing,
            velocity=velocity,
            articulation=articulation,
            duration=duration,
            hand_played=True,
        )
        perf_map_after = regenerated_performance.note_map()
        regenerated_ids = sorted(
            note_id
            for note_id in (
                note.id
                for _voice, note in selected_notes
                if not note.is_rest and note.id not in phrase_note_ids
            )
            if perf_map_before.get(note_id) != perf_map_after.get(note_id)
        )
        doc = _perform_score_edit(
            doc, lambda _score, _perf: (_score, regenerated_performance)
        )
    current_perf = doc.performance.note_map()
    current_notes = {
        note.id: note
        for voice in doc.score.voices
        for note in voice.notes
    }
    preserved: list[HandPlayedPreservation] = []
    for snapshot in phrase_snapshots:
        phrase = snapshot["phrase"]
        records = snapshot["records"]
        notes_snapshot = snapshot["notes"]
        performance_unchanged = all(
            current_perf.get(record.note_id) == record for record in records
        )
        score_unchanged = all(
            current_notes.get(note.id) == note for note in notes_snapshot
        )
        if not performance_unchanged or not score_unchanged:
            diagnostics.append(
                Diagnostic(
                    level="error",
                    code="edit.hand-played-phrase-changed",
                    message=f"Hand-played phrase {phrase.id} changed during bar revision",
                    object=phrase.id,
                    voice=phrase.voice,
                )
            )
        preserved.append(
            HandPlayedPreservation(
                phrase_id=phrase.id,
                voice=phrase.voice,
                start=phrase.start,
                end=phrase.end,
                label=phrase.label,
                note_ids=snapshot["ids"],
                performance_records=records,
                score_notes=notes_snapshot,
                performance_unchanged=performance_unchanged,
                score_unchanged=score_unchanged,
            )
        )
    idx = index or build_default_index()
    plan = build_render_plan(
        doc.score,
        doc.performance,
        plan_id=plan_id or f"plan-{doc.score.id}-r{doc.revision}",
        fps=Fraction(fps),
        sample_rate=int(sample_rate),
        index=idx,
        environment=environment,
        include_worker=False,
    )
    links = score_performance_stem_link(doc.score, doc.performance, plan)
    return BarRevisionResult(
        bars=ordered_bars,
        range_start=range_start,
        range_end=range_end,
        transposed_note_ids=tuple(transposed),
        added_note_ids=tuple(added_ids),
        regenerated_note_ids=tuple(regenerated_ids),
        preserved_phrases=tuple(preserved),
        links=links,
        document=doc,
        diagnostics=tuple(diagnostics),
    )


# ---------------------------------------------------------------------------
# Hit refit and lock-conflict choices
# ---------------------------------------------------------------------------


def _copy_lock(lock: Lock, **updates: object) -> Lock:
    payload = {name: getattr(lock, name) for name in Lock.model_fields}
    payload.update(updates)
    return Lock.model_validate(payload)


def _anchor_by_kind(conflict: Conflict, kind: str):
    return next((item for item in conflict.anchors if item.anchor == kind), None)


def _conflict_choices(
    analysis: LockAnalysis,
    clock: MusicalClock,
    ending_seconds: Fraction,
) -> list[LockConflictChoice]:
    choices: list[LockConflictChoice] = []
    for conflict in analysis.conflicts:
        picture = _anchor_by_kind(conflict, "picture")
        musical = _anchor_by_kind(conflict, "musical")
        for resolution in ("follow_picture", "follow_musical", "unresolved"):
            if resolution == "follow_picture" and picture is not None:
                target = picture
            elif resolution == "follow_musical" and musical is not None:
                target = musical
            elif conflict.proposed is not None:
                target = conflict.proposed
            else:
                target = musical or picture
            if target is None:
                continue
            proposed_seconds = target.seconds
            changes_ending = (
                "ending" in conflict.object.lower()
                and proposed_seconds != ending_seconds
            )
            if resolution == "follow_picture":
                description = (
                    f"Follow picture: move {conflict.object} to picture frame "
                    f"{target.frame} at {target.seconds}s"
                )
            elif resolution == "follow_musical":
                position_label = (
                    str(target.position)
                    if target.position is not None
                    else f"frame {target.frame}"
                )
                description = (
                    f"Follow music: keep {conflict.object} at musical position "
                    f"{position_label} ({target.seconds}s)"
                )
            else:
                description = (
                    f"Leave {conflict.object} unresolved and mark its locks "
                    "unresolved without choosing an anchor"
                )
            choices.append(
                LockConflictChoice(
                    object=conflict.object,
                    kind=conflict.kind,
                    resolution=resolution,
                    lock_ids=conflict.locks,
                    description=description,
                    proposed_frame=target.frame,
                    proposed_position=target.position,
                    proposed_seconds=proposed_seconds,
                    picture_seconds=picture.seconds if picture is not None else None,
                    musical_seconds=musical.seconds if musical is not None else None,
                    changes_ending=changes_ending,
                    ending_preserved=not changes_ending,
                )
            )
    return choices


def _ending_signature(analysis: LockAnalysis) -> tuple[tuple[str, int, Fraction], ...]:
    items = []
    for item in analysis.resolutions:
        if "ending" in item.object.lower() or "ending" in item.lock.lower():
            items.append((item.lock, item.anchor.frame, item.anchor.seconds))
    return tuple(sorted(items))


def apply_lock_resolution(
    locks: Sequence[Lock],
    clock: MusicalClock,
    *,
    object_name: str,
    resolution: Literal["follow_picture", "follow_musical", "unresolved"],
) -> LockChoiceApplication:
    """Apply one conflict resolution choice and report the resulting analysis."""
    if resolution not in ("follow_picture", "follow_musical", "unresolved"):
        raise ValueError(f"Unknown lock resolution: {resolution}")
    lock_list = list(locks)
    analysis_before = resolve_locks(lock_list, clock)
    matching = [
        conflict for conflict in analysis_before.conflicts if conflict.object == object_name
    ]
    if not matching:
        raise ValueError(f"No lock conflict exists for object {object_name}")
    by_id = {lock.id: lock for lock in lock_list}
    updates: dict[str, Lock] = {}
    for conflict in matching:
        picture = _anchor_by_kind(conflict, "picture")
        musical = _anchor_by_kind(conflict, "musical")
        for lock_id in conflict.locks:
            lock = updates.get(lock_id) or by_id[lock_id]
            if resolution == "unresolved":
                updates[lock_id] = _copy_lock(lock, unresolved=True)
                continue
            if lock.kind == "link":
                if resolution == "follow_picture":
                    if picture is None:
                        raise ValueError("Conflict has no picture anchor to follow")
                    new_position = clock.position_at_seconds(
                        picture.seconds + lock.offset_seconds
                    )
                    updates[lock_id] = _copy_lock(
                        lock, position=new_position, follow="picture"
                    )
                else:
                    if musical is None:
                        raise ValueError("Conflict has no musical anchor to follow")
                    target_seconds = musical.seconds - lock.offset_seconds
                    if target_seconds < 0:
                        raise ValueError("Following music would place picture before zero")
                    new_frame = clock.seconds_to_frame(target_seconds)
                    updates[lock_id] = _copy_lock(
                        lock,
                        frame=new_frame,
                        picture_lock=None,
                        follow="musical",
                    )
            elif lock.kind == "picture_time":
                if resolution == "follow_musical":
                    if musical is None:
                        raise ValueError("Conflict has no musical anchor to follow")
                    new_frame = clock.seconds_to_frame(musical.seconds)
                    updates[lock_id] = _copy_lock(lock, frame=new_frame)
            elif lock.kind == "musical_position":
                if resolution == "follow_picture":
                    if picture is None:
                        raise ValueError("Conflict has no picture anchor to follow")
                    new_position = clock.position_at_seconds(picture.seconds)
                    updates[lock_id] = _copy_lock(lock, position=new_position)
    updated_locks = tuple(updates.get(lock.id, lock) for lock in lock_list)
    analysis_after = resolve_locks(updated_locks, clock)
    ending_unchanged = _ending_signature(analysis_before) == _ending_signature(analysis_after)
    return LockChoiceApplication(
        object=object_name,
        resolution=resolution,
        locks=updated_locks,
        analysis_before=analysis_before,
        analysis_after=analysis_after,
        ending_unchanged=ending_unchanged,
    )


def refit_hit_plan(
    score: Score,
    performance: Performance | None = None,
    *,
    hit_frame: int,
    ending_frame: int | None = None,
    hit_position: Rational | None = None,
    note_id: str | None = None,
    locks: Sequence[Lock] = (),
    fps: Fraction | int = 30,
    sample_rate: int = 48000,
    beat_unit: Rational | None = None,
) -> HitRefitPlan:
    """Plan hit refit choices that align a picture hit without moving the ending."""
    if performance is not None and performance.score_id != score.id:
        raise ValueError("Performance score_id must match the score ID")
    if int(hit_frame) < 0:
        raise ValueError("Hit frame cannot be negative")
    clock = MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=Fraction(fps),
        sample_rate=int(sample_rate),
    )
    current_ending_seconds = clock.seconds_at(score.length)
    current_ending_frame = clock.seconds_to_frame(current_ending_seconds)
    if ending_frame is not None and int(ending_frame) != current_ending_frame:
        raise ValueError(
            f"Requested ending_frame {ending_frame} differs from the current score "
            f"ending frame {current_ending_frame}; refit_hit_plan never moves the ending"
        )
    hit_seconds = clock.frame_to_seconds(int(hit_frame))
    resolved_hit_position: Fraction | None = None
    if note_id is not None:
        _voice, note = score.note(note_id)
        if note.is_rest:
            raise ValueError(f"Note {note_id} is a rest and cannot be a hit")
        resolved_hit_position = note.onset
        if hit_position is not None and Fraction(hit_position) != note.onset:
            raise ValueError(
                f"hit_position {hit_position} does not match note {note_id} onset {note.onset}"
            )
    elif hit_position is not None:
        resolved_hit_position = Fraction(hit_position)
        if resolved_hit_position < 0:
            raise ValueError("Hit position cannot be negative")
    suggestion_payload = spot_hits(
        clock,
        [HitCue(id="hit-refit", frame=int(hit_frame), label="Picture hit")],
        beat_unit=beat_unit,
    )
    suggestion = HitSuggestion.model_validate(suggestion_payload["hits"][0])
    analysis = resolve_locks(tuple(locks), clock) if locks else LockAnalysis()
    lock_choices = _conflict_choices(analysis, clock, current_ending_seconds)
    requires_resolution = bool(analysis.conflicts)
    diagnostics: list[Diagnostic] = []
    choices: list[HitRefitChoice] = []
    kind_map = {
        "exact": "snap_exact",
        "previous_downbeat": "snap_previous_downbeat",
        "next_downbeat": "snap_next_downbeat",
        "nearest_beat": "snap_nearest_beat",
    }
    labels = {
        "snap_exact": "Snap hit exactly to picture frame",
        "snap_previous_downbeat": "Snap hit to previous downbeat",
        "snap_next_downbeat": "Snap hit to next downbeat",
        "snap_nearest_beat": "Snap hit to nearest authored beat",
    }
    for option in suggestion.options:
        option_kind = str(option.get("kind"))
        kind = kind_map.get(option_kind)
        if kind is None:
            continue
        target_position = Fraction(str(option["position"]))
        target_seconds = Fraction(str(option["seconds"]))
        target_frame = int(option["frame"])
        error_samples = int(option["offset_samples"])
        candidate_score: Score | None = None
        operations: list[dict[str, JsonValue]] = []
        if note_id is not None:
            _voice, note = score.note(note_id)
            if target_position + note.duration > score.length:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="hitrefit.snap-out-of-range",
                        message=(
                            f"Snap option {kind} would place note {note_id} beyond "
                            "the fixed score ending; option skipped"
                        ),
                        object=note_id,
                    )
                )
                continue
            candidate_score = _move_note_onset(score, note_id, target_position)
            operations.append(
                {
                    "op": "move_note",
                    "note_id": note_id,
                    "onset": str(target_position),
                }
            )
        else:
            operations.append(
                {
                    "op": "place_hit",
                    "position": str(target_position),
                    "frame": target_frame,
                }
            )
        choices.append(
            HitRefitChoice(
                id=kind,
                kind=kind,  # type: ignore[arg-type]
                label=labels[kind],
                description=(
                    f"Keep the score tempo and ending; place the hit at "
                    f"{target_position} ({target_seconds}s, frame {target_frame}) "
                    f"with residual {error_samples} samples against the picture hit."
                ),
                target_position=target_position,
                target_seconds=target_seconds,
                target_frame=target_frame,
                hit_error_samples=error_samples,
                ending_seconds=current_ending_seconds,
                ending_frame=current_ending_frame,
                ending_preserved=True,
                requires_conflict_resolution=requires_resolution,
                conflict_resolutions=tuple(lock_choices),
                candidate_score=candidate_score,
                operations=tuple(operations),
            )
        )
    if resolved_hit_position is None:
        diagnostics.append(
            Diagnostic(
                level="info",
                code="hitrefit.no-musical-anchor",
                message=(
                    "No note_id or hit_position was supplied; tempo refit is not "
                    "available, only snap placements are listed."
                ),
            )
        )
    elif (
        0 < resolved_hit_position < score.length
        and 0 < hit_seconds < current_ending_seconds
    ):
        prefix_bpm = resolved_hit_position * 60 / hit_seconds
        suffix_bpm = (score.length - resolved_hit_position) * 60 / (
            current_ending_seconds - hit_seconds
        )
        events = [TempoEvent(at=Fraction(0), bpm=prefix_bpm)]
        if resolved_hit_position > 0:
            events.append(TempoEvent(at=resolved_hit_position, bpm=suffix_bpm))
        refit_tempo = TempoMap(events=tuple(events))
        candidate_score = change_record(score, tempo=refit_tempo)
        refit_clock = MusicalClock(
            meter=score.meter,
            tempo=refit_tempo,
            fps=clock.fps,
            sample_rate=clock.sample_rate,
        )
        new_ending_seconds = refit_clock.seconds_at(score.length)
        new_ending_frame = refit_clock.seconds_to_frame(new_ending_seconds)
        preserving = (
            new_ending_seconds == current_ending_seconds
            and new_ending_frame == current_ending_frame
        )
        error_samples = refit_clock.seconds_to_sample(hit_seconds) - (
            refit_clock.position_sample(resolved_hit_position)
        )
        choices.append(
            HitRefitChoice(
                id="tempo_refit",
                kind="tempo_refit",
                label="Refit tempo around the hit, keeping the ending fixed",
                description=(
                    f"Use constant tempo {prefix_bpm} BPM before {resolved_hit_position} "
                    f"and {suffix_bpm} BPM after it so the musical hit lands on "
                    f"frame {int(hit_frame)} while the ending stays at "
                    f"{current_ending_frame} ({current_ending_seconds}s)."
                ),
                target_position=resolved_hit_position,
                target_seconds=hit_seconds,
                target_frame=int(hit_frame),
                hit_error_samples=error_samples,
                ending_seconds=new_ending_seconds,
                ending_frame=new_ending_frame,
                ending_preserved=preserving,
                requires_conflict_resolution=requires_resolution,
                conflict_resolutions=tuple(lock_choices),
                candidate_score=candidate_score,
                operations=(
                    {
                        "op": "replace_tempo_map",
                        "hit_position": str(resolved_hit_position),
                        "hit_seconds": str(hit_seconds),
                        "prefix_bpm": str(prefix_bpm),
                        "suffix_bpm": str(suffix_bpm),
                    },
                ),
            )
        )
    elif resolved_hit_position is not None:
        diagnostics.append(
            Diagnostic(
                level="warning",
                code="hitrefit.tempo-refit-unavailable",
                message=(
                    f"Hit position {resolved_hit_position} or hit time {hit_seconds}s "
                    "lies outside the fixed ending; tempo refit skipped"
                ),
            )
        )
    recommended: str | None = None
    for candidate_id in ("tempo_refit", "snap_exact"):
        if any(item.id == candidate_id for item in choices):
            recommended = candidate_id
            break
    if recommended is None and choices:
        recommended = choices[0].id
    return HitRefitPlan(
        score_id=score.id,
        hit_frame=int(hit_frame),
        hit_seconds=hit_seconds,
        hit_position=resolved_hit_position,
        note_id=note_id,
        current_ending_seconds=current_ending_seconds,
        current_ending_frame=current_ending_frame,
        ending_frame=current_ending_frame,
        ending_preserved=all(item.ending_preserved for item in choices) if choices else True,
        suggestion=suggestion,
        conflicts=analysis.conflicts,
        lock_choices=tuple(lock_choices),
        choices=tuple(choices),
        recommended=recommended,
        diagnostics=tuple(diagnostics),
    )


def apply_hit_refit_choice(
    doc: ScoreDocument, plan: HitRefitPlan, choice_id: str
) -> ScoreDocument:
    """Apply one candidate score from a hit-refit plan to a document."""
    if doc.score.id != plan.score_id:
        raise ValueError("Hit-refit plan does not belong to this score document")
    choice = next((item for item in plan.choices if item.id == choice_id), None)
    if choice is None:
        raise ValueError(f"Unknown hit-refit choice: {choice_id}")
    if choice.candidate_score is None:
        raise ValueError(
            f"Hit-refit choice {choice_id} has no score edit to apply; supply a note_id "
            "or choose tempo_refit"
        )
    candidate_score = choice.candidate_score
    return apply_to_document(doc, lambda _score, _perf: (candidate_score, _perf))
