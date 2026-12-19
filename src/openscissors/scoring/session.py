"""Shared workstation data layer: selection, transport, undo and score edits.

A single :class:`ScoreDocument` backs arrangement, piano-roll, drum-sequencer,
staff, chord-lane and controller-lane operations.  No GUI code lives here: each
view resolves the same selection and transport records, and any edit made from
any view produces one undoable revision.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Literal, Self, TypeVar

from pydantic import Field, model_validator

from ..model import Id
from ..timing import Rational, Record
from .clock import MeterChange, MeterMap, TempoMap, TempoRamp
from .models import (
    Chord,
    Note,
    Performance,
    PerformancePhrase,
    Pitch,
    Score,
    Tuplet,
    Voice,
)
from .reflow import rewrite_pickup

ViewName = Literal[
    "arrangement",
    "piano_roll",
    "drum_sequencer",
    "staff",
    "chord_lane",
    "controller_lane",
]
HISTORY_LIMIT = 32
T = TypeVar("T", bound=Record)


def change_record(record: T, **fields: object) -> T:
    values = {name: getattr(record, name) for name in type(record).model_fields}
    return type(record).model_validate({**values, **fields})


class WorkstationSelection(Record):
    view: ViewName = "arrangement"
    range_start: Rational = Field(default=Fraction(0), ge=0)
    range_end: Rational | None = Field(default=None, gt=0)
    bars: tuple[int, ...] = ()
    voices: tuple[Id, ...] = ()
    notes: tuple[Id, ...] = ()
    chords: tuple[Id, ...] = ()
    controllers: tuple[Id, ...] = ()
    cursor: Rational = Field(default=Fraction(0), ge=0)
    concert_pitch: bool = True

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        if self.range_end is not None and self.range_end <= self.range_start:
            raise ValueError("Selection range end must be greater than start")
        for name in ("bars", "voices", "notes", "chords", "controllers"):
            values = getattr(self, name)
            if len(set(values)) != len(values):
                raise ValueError(f"Selection {name} entries must be unique")
        for bar in self.bars:
            if bar < 0:
                raise ValueError("Selection bar numbers cannot be negative")
        for note in self.notes:
            if not isinstance(note, str) or not note:
                raise ValueError("Selection note IDs must be non-empty strings")
        return self


class TransportState(Record):
    playing: bool = False
    playhead: Rational = Field(default=Fraction(0), ge=0)
    loop_start: Rational | None = Field(default=None, ge=0)
    loop_end: Rational | None = Field(default=None, gt=0)
    metronome: bool = True
    count_in_bars: int = Field(default=0, ge=0, le=8)
    record_armed: bool = False
    click_division: Rational = Field(default=Fraction(1), gt=0)
    loop: bool = True

    @model_validator(mode="after")
    def check_loop(self) -> Self:
        if (self.loop_start is None) != (self.loop_end is None):
            raise ValueError("Loop start and end must both be set or both be omitted")
        if self.loop_start is not None and self.loop_end is not None:
            if self.loop_end <= self.loop_start:
                raise ValueError("Loop end must be greater than loop start")
        return self


class DocumentState(Record):
    revision: int = Field(default=0, ge=0)
    score: Score
    performance: Performance
    selection: WorkstationSelection = WorkstationSelection()
    transport: TransportState = TransportState()


class ScoreDocument(Record):
    format: Literal["openscissors.scoring.document/1"] = "openscissors.scoring.document/1"
    revision: int = Field(default=0, ge=0)
    score: Score
    performance: Performance
    selection: WorkstationSelection = WorkstationSelection()
    transport: TransportState = TransportState()
    undo_stack: tuple[DocumentState, ...] = ()
    redo_stack: tuple[DocumentState, ...] = ()


def create_document(
    score: Score,
    performance: Performance | None = None,
    *,
    selection: WorkstationSelection | None = None,
    transport: TransportState | None = None,
) -> ScoreDocument:
    if performance is None:
        performance = Performance(id=f"perf-{score.id}", score_id=score.id)
    if performance.score_id != score.id:
        raise ValueError("Performance score_id must match the score ID")
    return ScoreDocument(
        score=score,
        performance=performance,
        selection=selection or WorkstationSelection(),
        transport=transport or TransportState(),
    )


def _state(doc: ScoreDocument) -> DocumentState:
    return DocumentState(
        revision=doc.revision,
        score=doc.score,
        performance=doc.performance,
        selection=doc.selection,
        transport=doc.transport,
    )


def _commit(
    doc: ScoreDocument,
    *,
    score: Score | None = None,
    performance: Performance | None = None,
    selection: WorkstationSelection | None = None,
    transport: TransportState | None = None,
) -> ScoreDocument:
    next_score = doc.score if score is None else score
    next_perf = doc.performance if performance is None else performance
    next_selection = doc.selection if selection is None else selection
    next_transport = doc.transport if transport is None else transport
    changed = (
        next_score != doc.score
        or next_perf != doc.performance
        or next_selection != doc.selection
        or next_transport != doc.transport
    )
    if not changed:
        return doc
    if next_score == doc.score and next_perf == doc.performance:
        # Pure selection/transport moves do not create undo entries.
        return doc.model_copy(
            update={
                "selection": next_selection,
                "transport": next_transport,
            }
        )
    undo = (*doc.undo_stack, _state(doc))[-HISTORY_LIMIT:]
    return ScoreDocument(
        revision=doc.revision + 1,
        score=next_score,
        performance=next_perf,
        selection=next_selection,
        transport=next_transport,
        undo_stack=undo,
        redo_stack=(),
    )


def _replace_score(doc: ScoreDocument, score: Score, **kwargs) -> ScoreDocument:
    return _commit(doc, score=score, **kwargs)


def _replace_performance(doc: ScoreDocument, performance: Performance, **kwargs) -> ScoreDocument:
    return _commit(doc, performance=performance, **kwargs)


def undo(doc: ScoreDocument) -> ScoreDocument:
    if not doc.undo_stack:
        raise ValueError("Nothing to undo")
    previous = doc.undo_stack[-1]
    redo = (*doc.redo_stack, _state(doc))[-HISTORY_LIMIT:]
    return ScoreDocument(
        revision=doc.revision + 1,
        score=previous.score,
        performance=previous.performance,
        selection=previous.selection,
        transport=previous.transport,
        undo_stack=doc.undo_stack[:-1],
        redo_stack=redo,
    )


def redo(doc: ScoreDocument) -> ScoreDocument:
    if not doc.redo_stack:
        raise ValueError("Nothing to redo")
    following = doc.redo_stack[-1]
    undo_stack = (*doc.undo_stack, _state(doc))[-HISTORY_LIMIT:]
    return ScoreDocument(
        revision=doc.revision + 1,
        score=following.score,
        performance=following.performance,
        selection=following.selection,
        transport=following.transport,
        undo_stack=undo_stack,
        redo_stack=doc.redo_stack[:-1],
    )


def set_view(doc: ScoreDocument, view: ViewName) -> ScoreDocument:
    if view not in (
        "arrangement",
        "piano_roll",
        "drum_sequencer",
        "staff",
        "chord_lane",
        "controller_lane",
    ):
        raise ValueError(f"Unknown workstation view: {view}")
    selection = change_record(doc.selection, view=view)
    return doc.model_copy(update={"selection": selection})


def set_selection(
    doc: ScoreDocument,
    *,
    view: ViewName | None = None,
    range_start: Rational | None = None,
    range_end: Rational | None = None,
    bars: tuple[int, ...] | None = None,
    voices: tuple[Id, ...] | None = None,
    notes: tuple[Id, ...] | None = None,
    chords: tuple[Id, ...] | None = None,
    controllers: tuple[Id, ...] | None = None,
    cursor: Rational | None = None,
    concert_pitch: bool | None = None,
) -> ScoreDocument:
    updates: dict[str, object] = {}
    if view is not None:
        updates["view"] = view
    if range_start is not None:
        updates["range_start"] = Fraction(range_start)
    if range_end is not None:
        updates["range_end"] = Fraction(range_end)
    if bars is not None:
        updates["bars"] = tuple(sorted(bars))
    if voices is not None:
        updates["voices"] = tuple(voices)
    if notes is not None:
        updates["notes"] = tuple(notes)
    if chords is not None:
        updates["chords"] = tuple(chords)
    if controllers is not None:
        updates["controllers"] = tuple(controllers)
    if cursor is not None:
        updates["cursor"] = Fraction(cursor)
    if concert_pitch is not None:
        updates["concert_pitch"] = concert_pitch
    selection = change_record(doc.selection, **updates)
    return _commit(doc, selection=selection)


def set_transport(doc: ScoreDocument, **updates) -> ScoreDocument:
    allowed = set(TransportState.model_fields)
    unknown = set(updates) - allowed
    if unknown:
        raise ValueError(f"Unknown transport fields: {sorted(unknown)}")
    transport = change_record(doc.transport, **updates)
    selection = doc.selection
    if "playhead" in updates:
        selection = change_record(selection, cursor=Fraction(transport.playhead))
    return _commit(doc, selection=selection, transport=transport)


def start_playback(doc: ScoreDocument, *, at: Rational | None = None) -> ScoreDocument:
    updates: dict[str, object] = {"playing": True}
    if at is not None:
        updates["playhead"] = Fraction(at)
    return set_transport(doc, **updates)


def stop_playback(doc: ScoreDocument, *, return_to: Rational | None = None) -> ScoreDocument:
    updates: dict[str, object] = {"playing": False}
    if return_to is not None:
        updates["playhead"] = Fraction(return_to)
    return set_transport(doc, **updates)


def set_loop(doc: ScoreDocument, start: Rational | None, end: Rational | None) -> ScoreDocument:
    return set_transport(doc, loop_start=start, loop_end=end)


def _selected_window(doc: ScoreDocument) -> tuple[Fraction, Fraction, tuple[int, ...]]:
    selection = doc.selection
    if selection.bars:
        ordered = sorted(selection.bars)
        start = doc.score.meter.bar_start(ordered[0])
        end = doc.score.meter.bar_start(ordered[-1] + 1)
        return start, end, tuple(ordered)
    start = Fraction(selection.range_start)
    if selection.range_end is not None:
        return start, Fraction(selection.range_end), ()
    return start, doc.score.length, ()


def _range_bars(score: Score, start: Fraction, end: Fraction) -> tuple[int, ...]:
    if end <= start:
        return ()
    first = score.meter.bar_for_position(start)
    last = score.meter.bar_for_position(max(start, end - Fraction(1, 10**9)))
    return tuple(range(first, last + 1))


def _selected_voices(doc: ScoreDocument) -> set[str]:
    if not doc.selection.voices:
        return {voice.id for voice in doc.score.voices}
    return set(doc.selection.voices)


def _selected_notes(doc: ScoreDocument) -> list[tuple[Voice, Note]]:
    start, end, _ = _selected_window(doc)
    voice_filter = _selected_voices(doc)
    explicit = set(doc.selection.notes)
    rows: list[tuple[Voice, Note]] = []
    for voice in doc.score.voices:
        if voice.id not in voice_filter:
            continue
        for note in voice.notes:
            if note.id in explicit or (note.onset < end and note.end > start):
                rows.append((voice, note))
    return rows


def _written_pitch(voice: Voice, midi: int) -> Pitch:
    written_midi = voice.transposition.written_midi(midi)
    if not 0 <= written_midi <= 127:
        raise ValueError(f"Written pitch for voice {voice.id} lies outside MIDI range")
    return Pitch.from_midi(written_midi)


def selection_for_view(doc: ScoreDocument, view: ViewName | None = None) -> dict:
    """Resolve the shared selection for any workstation view."""
    active_view = view or doc.selection.view
    start, end, bars = _selected_window(doc)
    if not bars:
        bars = _range_bars(doc.score, start, end)
    voice_filter = _selected_voices(doc)
    notes = _selected_notes(doc)
    rows = []
    for voice, note in sorted(notes, key=lambda pair: (pair[1].onset, pair[0].id, pair[1].id)):
        entry = {
            "id": note.id,
            "voice": voice.id,
            "onset": str(note.onset),
            "duration": str(note.duration),
            "is_rest": note.is_rest,
            "tie": note.tie,
            "articulations": list(note.articulations),
            "dissonance": note.dissonance,
            "velocity": note.velocity,
            "tuplet": note.tuplet.model_dump(mode="json") if note.tuplet else None,
        }
        if note.is_rest:
            entry["pitch"] = None
            entry["midi"] = None
            entry["written_midi"] = None
        else:
            assert note.pitch is not None
            written_midi = voice.transposition.written_midi(note.pitch.midi)
            entry["pitch"] = note.pitch.model_dump(mode="json")
            entry["midi"] = note.pitch.midi
            entry["written_midi"] = written_midi
            if doc.selection.concert_pitch:
                entry["display_pitch"] = str(note.pitch)
                entry["display_midi"] = note.pitch.midi
            else:
                display = Pitch.from_midi(written_midi)
                entry["display_pitch"] = str(display)
                entry["display_midi"] = written_midi
        rows.append(entry)
    chord_rows = []
    explicit_chords = set(doc.selection.chords)
    for chord in sorted(doc.score.chords, key=lambda item: (item.at, item.id)):
        if chord.id in explicit_chords or (chord.at < end and chord.end > start):
            chord_rows.append(chord.model_dump(mode="json"))
    controller_rows = []
    explicit_controllers = set(doc.selection.controllers)
    for event in sorted(doc.performance.controllers, key=lambda item: (item.at, item.id)):
        if event.voice is not None and event.voice not in voice_filter:
            continue
        if (
            event.id in explicit_controllers
            or event.id in doc.selection.controllers
            or (start <= event.at < end)
        ):
            controller_rows.append(
                {"kind": "controller", **event.model_dump(mode="json")}
            )
    for event in sorted(doc.performance.pedal, key=lambda item: (item.at, item.id)):
        if event.voice is not None and event.voice not in voice_filter:
            continue
        if start <= event.at < end:
            controller_rows.append({"kind": "pedal", **event.model_dump(mode="json")})
    for event in sorted(doc.performance.bends, key=lambda item: (item.at, item.id)):
        if event.voice is not None and event.voice not in voice_filter:
            continue
        if start <= event.at < end:
            controller_rows.append({"kind": "bend", **event.model_dump(mode="json")})
    for item in doc.performance.notes:
        if item.note_id not in {note.id for _, note in notes}:
            continue
        if item.velocity is None and item.timing_offset == 0 and item.vibrato is None:
            continue
        controller_rows.append(
            {
                "kind": "note_performance",
                "note_id": item.note_id,
                "timing_offset": str(item.timing_offset),
                "velocity": item.velocity,
                "vibrato": item.vibrato.model_dump(mode="json") if item.vibrato else None,
            }
        )
    result = {
        "view": active_view,
        "selection": doc.selection.model_dump(mode="json"),
        "range": {"start": str(start), "end": str(end)},
        "bars": list(bars),
        "voices": sorted(voice_filter),
        "notes": rows,
        "chords": chord_rows,
        "controllers": controller_rows,
        "transport": doc.transport.model_dump(mode="json"),
        "revision": doc.revision,
    }
    if active_view == "drum_sequencer":
        steps = []
        for bar_number in bars:
            span_start, span_end = doc.score.meter.bar_span(bar_number)
            step_unit = Fraction(1, 4)
            count = int((span_end - span_start) / step_unit)
            if count * step_unit < span_end - span_start:
                count += 1
            for index in range(count):
                position = span_start + index * step_unit
                if position >= span_end:
                    break
                hits = [
                    {
                        "id": note.id,
                        "voice": voice.id,
                        "midi": note.midi,
                        "velocity": note.velocity,
                        "articulations": list(note.articulations),
                    }
                    for voice, note in notes
                    if not note.is_rest and note.onset == position
                ]
                steps.append(
                    {
                        "bar": bar_number,
                        "step": index + 1,
                        "position": str(position),
                        "hits": hits,
                    }
                )
        result["drum_steps"] = steps
    return result


# ---------------------------------------------------------------------------
# Score editing primitives
# ---------------------------------------------------------------------------


def _all_note_ids(score: Score) -> set[str]:
    return {note.id for voice in score.voices for note in voice.notes}


def _fresh_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}.{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def insert_note(doc: ScoreDocument, voice_id: str, note: Note) -> ScoreDocument:
    if any(note.id == item.id for voice in doc.score.voices for item in voice.notes):
        raise ValueError(f"Note ID already exists: {note.id}")
    voices = []
    found = False
    for voice in doc.score.voices:
        if voice.id == voice_id:
            found = True
            notes = tuple(sorted((*voice.notes, note), key=lambda item: (item.onset, item.id)))
            voices.append(change_record(voice, notes=notes))
        else:
            voices.append(voice)
    if not found:
        raise ValueError(f"Unknown voice: {voice_id}")
    score = change_record(doc.score, voices=tuple(voices))
    selection = change_record(
        doc.selection,
        notes=tuple(sorted({*doc.selection.notes, note.id})),
        cursor=note.onset,
    )
    return _replace_score(
        doc,
        score,
        selection=selection,
        transport=change_record(doc.transport, playhead=note.onset),
    )


def update_note(doc: ScoreDocument, note_id: str, **fields: object) -> ScoreDocument:
    allowed = set(Note.model_fields) - {"id"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"Unknown note fields: {sorted(unknown)}")
    voices = []
    found = False
    for voice in doc.score.voices:
        notes = []
        for note in voice.notes:
            if note.id == note_id:
                found = True
                notes.append(change_record(note, **fields))
            else:
                notes.append(note)
        voices.append(change_record(voice, notes=tuple(notes)))
    if not found:
        raise ValueError(f"Unknown note: {note_id}")
    score = change_record(doc.score, voices=tuple(voices))
    return _replace_score(doc, score)


def delete_notes(doc: ScoreDocument, note_ids: list[str] | tuple[str, ...]) -> ScoreDocument:
    targets = set(note_ids)
    if not targets:
        return doc
    known = _all_note_ids(doc.score)
    missing = sorted(targets - known)
    if missing:
        raise ValueError(f"Unknown note: {missing[0]}")
    voices = tuple(
        change_record(
            voice,
            notes=tuple(note for note in voice.notes if note.id not in targets),
        )
        for voice in doc.score.voices
    )
    score = change_record(doc.score, voices=voices)
    performance = change_record(
        doc.performance,
        notes=tuple(item for item in doc.performance.notes if item.note_id not in targets),
        bends=tuple(
            item
            for item in doc.performance.bends
            if item.note_id is None or item.note_id not in targets
        ),
    )
    selection = change_record(
        doc.selection, notes=tuple(n for n in doc.selection.notes if n not in targets)
    )
    return _replace_score(
        doc, score, performance=performance, selection=selection
    )


def add_rest(
    doc: ScoreDocument,
    voice_id: str,
    *,
    rest_id: str,
    onset: Rational,
    duration: Rational,
) -> ScoreDocument:
    note = Note(id=rest_id, onset=onset, duration=duration, is_rest=True)
    return insert_note(doc, voice_id, note)


def convert_to_rest(
    doc: ScoreDocument,
    note_id: str,
    *,
    rest_id: str | None = None,
    onset: Rational | None = None,
    duration: Rational | None = None,
) -> ScoreDocument:
    score = doc.score
    voice, note = score.note(note_id)
    target_id = rest_id or note_id
    if target_id != note_id and target_id in _all_note_ids(score):
        raise ValueError(f"Note ID already exists: {target_id}")
    rest = Note(
        id=target_id,
        onset=note.onset if onset is None else Fraction(onset),
        duration=note.duration if duration is None else Fraction(duration),
        is_rest=True,
    )
    if target_id == note_id:
        return update_note(
            doc,
            note_id,
            onset=rest.onset,
            duration=rest.duration,
            pitch=None,
            is_rest=True,
            tie="none",
            articulations=(),
            dissonance=False,
        )
    doc_without = _replace_score(
        doc,
        change_record(
            score,
            voices=tuple(
                change_record(
                    v,
                    notes=tuple(item for item in v.notes if item.id != note_id),
                )
                if v.id == voice.id
                else v
                for v in score.voices
            ),
        ),
    )
    return insert_note(doc_without, voice.id, rest)


def edit_rest(
    doc: ScoreDocument,
    rest_id: str,
    *,
    onset: Rational | None = None,
    duration: Rational | None = None,
) -> ScoreDocument:
    _, note = doc.score.note(rest_id)
    if not note.is_rest:
        raise ValueError(f"Note {rest_id} is not a rest")
    updates: dict[str, object] = {}
    if onset is not None:
        updates["onset"] = Fraction(onset)
    if duration is not None:
        updates["duration"] = Fraction(duration)
    return update_note(doc, rest_id, **updates)


def remove_rest(doc: ScoreDocument, rest_id: str) -> ScoreDocument:
    _, note = doc.score.note(rest_id)
    if not note.is_rest:
        raise ValueError(f"Note {rest_id} is not a rest")
    return delete_notes(doc, [rest_id])


def mark_dissonance(
    doc: ScoreDocument,
    note_ids: list[str] | tuple[str, ...],
    *,
    dissonance: bool = True,
) -> ScoreDocument:
    voices = []
    targets = set(note_ids)
    for note_id in targets:
        if note_id not in _all_note_ids(doc.score):
            raise ValueError(f"Unknown note: {note_id}")
    for voice in doc.score.voices:
        notes = tuple(
            change_record(note, dissonance=dissonance) if note.id in targets else note
            for note in voice.notes
        )
        voices.append(change_record(voice, notes=notes))
    return _replace_score(doc, change_record(doc.score, voices=tuple(voices)))


def transpose_notes(
    score: Score,
    note_ids: set[str] | list[str] | tuple[str, ...],
    semitones: int,
    *,
    diatonic_scale: tuple[int, ...] | None = None,
) -> Score:
    """Transpose selected pitched notes; rests and nonselected notes are untouched."""
    targets = set(note_ids)
    voices = []
    for voice in score.voices:
        notes = []
        for note in voice.notes:
            if note.id not in targets or note.is_rest or note.pitch is None:
                notes.append(note)
                continue
            if diatonic_scale is None:
                new_midi = note.pitch.midi + semitones
            else:
                steps = abs(semitones)
                direction = 1 if semitones >= 0 else -1
                new_midi = note.pitch.midi
                for _ in range(steps):
                    new_midi += direction
                    while new_midi % 12 not in diatonic_scale:
                        new_midi += direction
            if not 0 <= new_midi <= 127:
                raise ValueError(f"Transposing note {note.id} exceeds MIDI range")
            notes.append(
                change_record(note, pitch=Pitch.from_midi(new_midi))
            )
        voices.append(change_record(voice, notes=tuple(notes)))
    return change_record(score, voices=tuple(voices))


def transpose_selection(doc: ScoreDocument, semitones: int, *, diatonic: bool = False) -> ScoreDocument:
    rows = _selected_notes(doc)
    note_ids = [
        note.id for _, note in rows if note.id in set(doc.selection.notes) or not note.is_rest
    ]
    scale = doc.score.key.scale if diatonic else None
    score = transpose_notes(doc.score, note_ids, semitones, diatonic_scale=scale)
    return _replace_score(doc, score)


def add_chord(doc: ScoreDocument, chord: Chord) -> ScoreDocument:
    if any(item.id == chord.id for item in doc.score.chords):
        raise ValueError(f"Chord ID already exists: {chord.id}")
    chords = tuple(sorted((*doc.score.chords, chord), key=lambda item: (item.at, item.id)))
    return _replace_score(doc, change_record(doc.score, chords=chords))


def update_chord(doc: ScoreDocument, chord_id: str, **fields: object) -> ScoreDocument:
    allowed = set(Chord.model_fields) - {"id"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"Unknown chord fields: {sorted(unknown)}")
    if fields.get("section") is not None:
        section_ids = {section.id for section in doc.score.sections}
        if fields["section"] not in section_ids:
            raise ValueError(f"Unknown chord section: {fields['section']}")
    chords = []
    found = False
    for chord in doc.score.chords:
        if chord.id == chord_id:
            found = True
            chords.append(change_record(chord, **fields))
        else:
            chords.append(chord)
    if not found:
        raise ValueError(f"Unknown chord: {chord_id}")
    chords.sort(key=lambda item: (item.at, item.id))
    return _replace_score(doc, change_record(doc.score, chords=tuple(chords)))


def set_tempo(
    doc: ScoreDocument,
    at: Rational,
    bpm: Rational,
    *,
    ramp_end_at: Rational | None = None,
    ramp_end_bpm: Rational | None = None,
) -> ScoreDocument:
    position = Fraction(at)
    if position < 0:
        raise ValueError("Tempo position cannot be negative")
    if (ramp_end_at is None) != (ramp_end_bpm is None):
        raise ValueError("Provide both ramp_end_at and ramp_end_bpm or neither")
    ramp = (
        None
        if ramp_end_at is None
        else TempoRamp(end_at=ramp_end_at, end_bpm=ramp_end_bpm)
    )
    events = [
        event for event in doc.score.tempo.events if event.at != position
    ]
    from .clock import TempoEvent

    events.append(TempoEvent(at=position, bpm=bpm, ramp=ramp))
    events.sort(key=lambda item: item.at)
    tempo = TempoMap(events=tuple(events))
    score = change_record(doc.score, tempo=tempo)
    return _replace_score(doc, score)


def set_meter(
    doc: ScoreDocument, at: Rational, numerator: int, denominator: int
) -> ScoreDocument:
    position = Fraction(at)
    if position < 0:
        raise ValueError("Meter position cannot be negative")
    changes = [change for change in doc.score.meter.changes if change.at != position]
    changes.append(MeterChange(at=position, numerator=numerator, denominator=denominator))
    changes.sort(key=lambda item: item.at)
    meter: MeterMap = MeterMap(changes=tuple(changes), pickup=doc.score.meter.pickup)
    score = change_record(doc.score, meter=meter)
    return _replace_score(doc, score)


def set_pickup(doc: ScoreDocument, pickup: Rational, *, rewrite: bool = True) -> ScoreDocument:
    if rewrite:
        score = rewrite_pickup(doc.score, pickup)
    else:
        score = change_record(
            doc.score,
            meter=score_meter_with_pickup(doc.score, pickup),
        )
    return _replace_score(doc, score)


def score_meter_with_pickup(score: Score, pickup: Rational) -> MeterMap:
    return MeterMap(changes=score.meter.changes, pickup=pickup)


def tuplet_positions(
    start: Rational,
    base_duration: Rational,
    actual: int,
    normal: int,
    count: int | None = None,
) -> tuple[tuple[Fraction, Fraction], ...]:
    if actual < 2 or normal < 1:
        raise ValueError("Tuplet ratios require actual >= 2 and normal >= 1")
    notes = actual if count is None else count
    if notes < 1:
        raise ValueError("Tuplet note count must be positive")
    duration = Fraction(base_duration) * Fraction(normal, actual)
    outset = Fraction(start)
    return tuple((outset + index * duration, duration) for index in range(notes))


def insert_tuplet(
    doc: ScoreDocument,
    voice_id: str,
    *,
    start: Rational,
    base_duration: Rational,
    actual: int,
    normal: int,
    pitches: list[Pitch | None] | tuple[Pitch | None, ...],
    id_prefix: str | None = None,
) -> ScoreDocument:
    if len(pitches) != actual:
        if len(pitches) > actual:
            raise ValueError("Tuplet pitch count cannot exceed the tuplet actual count")
    positions = tuplet_positions(start, base_duration, actual, normal, len(pitches))
    group = f"tup-{voice_id}-{start}"
    used = _all_note_ids(doc.score)
    prefix = id_prefix or f"tup-{voice_id}-{str(start).replace('/', '_')}"
    updated = doc
    for index, ((onset, duration), pitch) in enumerate(zip(positions, pitches, strict=True)):
        note_id = _fresh_id(f"{prefix}-{index + 1}", used)
        note = Note(
            id=note_id,
            onset=onset,
            duration=duration,
            pitch=pitch,
            is_rest=pitch is None,
            tuplet=Tuplet(actual=actual, normal=normal, group=group),
        )
        updated = insert_note(updated, voice_id, note)
    return updated


def add_tempo_change(doc: ScoreDocument, at: Rational, bpm: Rational) -> ScoreDocument:
    return set_tempo(doc, at, bpm)


def pitch_concert_written(voice: Voice, pitch: Pitch, *, concert: bool = True) -> dict:
    concert_midi = pitch.midi
    written_midi = voice.transposition.written_midi(concert_midi)
    if concert:
        display = pitch
        display_midi = concert_midi
    else:
        if 0 <= written_midi <= 127:
            display = Pitch.from_midi(written_midi)
        else:
            display = Pitch(
                step=pitch.step,
                alter=pitch.alter,
                octave=pitch.octave + voice.transposition.octave,
                cents=pitch.cents,
            )
        display_midi = written_midi
    return {
        "concert_midi": concert_midi,
        "written_midi": written_midi,
        "display_midi": display_midi,
        "display_pitch": str(display),
    }


# ---------------------------------------------------------------------------
# Selection-aware regeneration and performance edit wrappers
# ---------------------------------------------------------------------------


def _merge_manual_performance(
    existing: dict[str, object],
    generated: dict[str, object],
) -> dict[str, object]:
    merged = dict(generated)
    if existing:
        if existing.get("manual_timing") or existing.get("manual_duration"):
            merged["timing_offset"] = existing["timing_offset"]
            merged["duration_ratio"] = existing["duration_ratio"]
            merged["manual_timing"] = existing["manual_timing"]
            merged["manual_duration"] = existing["manual_duration"]
        if existing.get("manual_velocity"):
            merged["velocity"] = existing["velocity"]
            merged["manual_velocity"] = existing["manual_velocity"]
        if existing.get("manual_articulation"):
            merged["articulations"] = existing["articulations"]
            merged["manual_articulation"] = existing["manual_articulation"]
        if existing.get("manual_vibrato") or existing.get("vibrato") is not None:
            merged["vibrato"] = existing["vibrato"]
            merged["manual_vibrato"] = existing["manual_vibrato"]
        # Preserve any explicit manual flags not regenerated here.
        for key in (
            "manual_timing",
            "manual_duration",
            "manual_velocity",
            "manual_articulation",
            "manual_vibrato",
        ):
            if existing.get(key):
                merged[key] = True
    return merged


def regenerate_performance(
    score: Score,
    performance: Performance,
    *,
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
    seed: int = 0,
    timing: float = 0.02,
    velocity: float = 0.06,
    articulation: float = 0.0,
    duration: float = 0.0,
    hand_played: bool = True,
) -> Performance:
    """Regenerate only selected bars/voices, preserving manual and hand-played state.

    Unselected notes keep their exact performance records.  Hand-played phrases
    (when ``hand_played`` is true), manual timing/duration/velocity/articulation
    and manual vibrato overrides are preserved.  Rests and intentional
    dissonances in the score are never rewritten; selected pitched notes receive
    deterministic seeded variation derived from ``seed`` and note IDs.
    """
    from .performance import humanized_note_performance

    if bars is None:
        start, end = Fraction(0), score.length
    else:
        ordered = sorted(set(bars))
        if not ordered:
            raise ValueError("Regeneration requires at least one bar")
        start = score.meter.bar_start(ordered[0])
        end = score.meter.bar_start(ordered[-1] + 1)
    voice_filter = None if voices is None else set(voices)
    existing_map = {item.note_id: item for item in performance.notes}
    selected_note_ids: set[str] = set()
    generated_notes = []
    preserved_notes = []
    for voice in score.voices:
        for note in voice.notes:
            in_region = (
                (voice_filter is None or voice.id in voice_filter)
                and note.onset < end
                and note.end > start
            )
            if not in_region or note.is_rest or note.dissonance:
                continue
            selected_note_ids.add(note.id)
            # Preserve the existing record of a hand-played phrase untouched.
            phrase = performance.phrase_for(voice.id, note.onset)
            if hand_played and phrase is not None and phrase.hand_played:
                existing = existing_map.get(note.id)
                if existing is not None:
                    preserved_notes.append(existing)
                continue
            existing = existing_map.get(note.id)
            if existing is not None and existing.is_manual():
                kept = existing
                if kept.manual_timing or kept.manual_velocity or kept.manual_vibrato:
                    preserved_notes.append(kept)
                    continue
            generated = humanized_note_performance(
                note,
                seed=seed,
                timing=timing,
                velocity=velocity,
                articulation=articulation,
                duration=duration,
            )
            if existing is not None:
                merged = _merge_manual_performance(
                    existing.model_dump(mode="json"),
                    generated.model_dump(mode="json"),
                )
                generated = type(generated).model_validate(merged)
            generated_notes.append(generated)
    # Preserve manual records in selected region; replace unselected manually unmodified?
    # Outside notes are always kept byte-identical.
    outside_ids = {
        note.id
        for voice in score.voices
        for note in voice.notes
        if not (
            (voice_filter is None or voice.id in voice_filter)
            and note.onset < end
            and note.end > start
        )
    }
    final_by_id: dict[str, object] = {}
    for item in performance.notes:
        if item.note_id in outside_ids or item.note_id not in selected_note_ids:
            final_by_id[item.note_id] = item
    for item in preserved_notes:
        final_by_id[item.note_id] = item
    for item in generated_notes:
        if item.note_id in final_by_id:
            continue
        final_by_id[item.note_id] = item
    ordered_notes = tuple(
        sorted(final_by_id.values(), key=lambda item: item.note_id)
    )
    return change_record(performance, notes=ordered_notes)


def add_hand_played_phrase(
    performance: Performance,
    *,
    phrase_id: str,
    voice: str | None = None,
    start: Rational,
    end: Rational,
    label: str = "",
) -> Performance:
    if any(item.id == phrase_id for item in performance.phrases):
        raise ValueError(f"Phrase ID already exists: {phrase_id}")
    phrase = PerformancePhrase(
        id=phrase_id,
        voice=voice,
        start=start,
        end=end,
        hand_played=True,
        label=label,
    )
    return change_record(performance, phrases=(*performance.phrases, phrase))


def apply_to_document(doc: ScoreDocument, transform) -> ScoreDocument:
    """Apply a pure ``(Score, Performance) -> (Score, Performance)`` operation."""
    score, performance = transform(doc.score, doc.performance)
    return _commit(doc, score=score, performance=performance)
