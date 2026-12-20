"""Strict linked representations: score, performance, mix session and render plan.

All records inherit the repository's frozen ``Record`` configuration: extra
fields are rejected, values are finite and JSON round-trips are exact.  Stable
IDs connect score notes to performance overrides, render events, chords,
sections, motifs and mixer buses.
"""

from __future__ import annotations

import hashlib
import json
import re
from fractions import Fraction
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from ..model import Id
from ..sound import GainKey
from ..timing import Rational, Record
from .clock import MeterMap, TempoMap

_NOTE_STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_STEP_BY_SEMITONE = ("C", "C", "D", "D", "E", "F", "F", "G", "G", "A", "A", "B")
_ACCIDENTAL_BY_SEMITONE = (0, 1, 0, 1, 0, 0, 1, 0, 1, 0, 1, 0)
_FLAT_STEPS = ("C", "D", "D", "E", "E", "F", "G", "G", "A", "A", "B", "B")
_FLAT_ALTER = (0, -1, 0, -1, 0, 0, -1, 0, -1, 0, -1, 0)
_ARTICULATION = re.compile(r"^[a-z][a-z0-9_-]*$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_PACKAGE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


def validate_package_name(value: str, *, label: str = "Package base name") -> str:
    """Require a single filename component safe to join under a package directory."""
    if not isinstance(value, str) or not _SAFE_PACKAGE_NAME.fullmatch(value):
        raise ValueError(f"{label} must be a single safe filename component: {value!r}")
    return value


def validate_package_relative_path(
    value: str, *, label: str = "Frozen reference path"
) -> str:
    """Require a POSIX-style relative path without traversal or absolute forms."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty relative path")
    if any(ord(character) < 32 or character == "\x7f" for character in value):
        raise ValueError(f"{label} contains control characters: {value!r}")
    if "\\" in value:
        raise ValueError(f"{label} must use '/' separators: {value!r}")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError(f"{label} must be relative: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{label} contains an unsafe path segment: {value!r}")
    return value

CHORD_INTERVALS: dict[str, tuple[int, ...]] = {
    "maj": (0, 4, 7),
    "min": (0, 3, 7),
    "dim": (0, 3, 6),
    "aug": (0, 4, 8),
    "dom7": (0, 4, 7, 10),
    "maj7": (0, 4, 7, 11),
    "min7": (0, 3, 7, 10),
    "dim7": (0, 3, 6, 9),
    "halfdim7": (0, 3, 6, 10),
    "sus2": (0, 2, 7),
    "sus4": (0, 5, 7),
    "minmaj7": (0, 3, 7, 11),
    "6": (0, 4, 7, 9),
    "min6": (0, 3, 7, 9),
    "9": (0, 4, 7, 10, 14),
    "min9": (0, 3, 7, 10, 14),
    "maj9": (0, 4, 7, 11, 14),
    "add9": (0, 4, 7, 14),
    "5": (0, 7),
}
_QUALITY_LABELS = {
    "maj": "",
    "min": "m",
    "dim": "dim",
    "aug": "aug",
    "dom7": "7",
    "maj7": "maj7",
    "min7": "m7",
    "dim7": "dim7",
    "halfdim7": "m7b5",
    "sus2": "sus2",
    "sus4": "sus4",
    "minmaj7": "m(maj7)",
    "6": "6",
    "min6": "m6",
    "9": "9",
    "min9": "m9",
    "maj9": "maj9",
    "add9": "add9",
    "5": "5",
}
_PITCH_CLASS_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
DYNAMIC_LEVELS = {
    "ppp": 0.10,
    "pp": 0.20,
    "p": 0.32,
    "mp": 0.45,
    "mf": 0.58,
    "f": 0.72,
    "ff": 0.86,
    "fff": 1.00,
    "sf": 0.80,
    "sfz": 0.92,
    "fp": 0.70,
}


def _unique(values, label: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"Duplicate {label} ID: {value}")
        seen.add(value)


def _check_articulations(values: tuple[str, ...]) -> None:
    for value in values:
        if not _ARTICULATION.fullmatch(value):
            raise ValueError(f"Invalid articulation name: {value}")


class Pitch(Record):
    """Spelled diatonic pitch with optional microtonal cents."""

    step: Literal["C", "D", "E", "F", "G", "A", "B"]
    alter: int = Field(default=0, ge=-2, le=2)
    octave: int = Field(ge=-1, le=9)
    cents: float = Field(default=0, ge=-100, le=100)

    @model_validator(mode="after")
    def check_midi(self) -> Self:
        midi = self.midi
        if not 0 <= midi <= 127:
            raise ValueError(f"Pitch {self} is outside MIDI range 0..127")
        return self

    @property
    def midi(self) -> int:
        return 12 * (self.octave + 1) + _NOTE_STEPS[self.step] + self.alter

    @property
    def pitch_class(self) -> int:
        return self.midi % 12

    def to_midi(self) -> int:
        return self.midi

    @classmethod
    def from_midi(cls, midi: int, *, prefer_flats: bool = False, cents: float = 0) -> Pitch:
        if not 0 <= midi <= 127:
            raise ValueError("MIDI pitch must lie in 0..127")
        pc = midi % 12
        if prefer_flats:
            step = _FLAT_STEPS[pc]
            alter = _FLAT_ALTER[pc]
        else:
            step = _STEP_BY_SEMITONE[pc]
            alter = _ACCIDENTAL_BY_SEMITONE[pc]
        octave = midi // 12 - 1
        return cls(step=step, alter=alter, octave=octave, cents=cents)

    @classmethod
    def parse(cls, text: str) -> Pitch:
        match = re.fullmatch(r"([A-G])(#|b|##|bb)?(-?\d+)", text.strip())
        if not match:
            raise ValueError(f"Invalid pitch spelling: {text}")
        step, accidental, octave = match.groups()
        alter = {None: 0, "#": 1, "b": -1, "##": 2, "bb": -2}[accidental]
        return cls(step=step, alter=alter, octave=int(octave))

    def __str__(self) -> str:
        accidental = {0: "", 1: "#", -1: "b", 2: "##", -2: "bb"}[self.alter]
        return f"{self.step}{accidental}{self.octave}"


class Transposition(Record):
    """Written pitch = concert pitch + ``semitones + 12 * octave``."""

    semitones: int = Field(default=0, ge=-36, le=36)
    octave: int = Field(default=0, ge=-3, le=3)

    @property
    def total(self) -> int:
        return self.semitones + 12 * self.octave

    def written_midi(self, concert_midi: int) -> int:
        return concert_midi + self.total

    def concert_midi(self, written_midi: int) -> int:
        return written_midi - self.total


class KeySignature(Record):
    tonic: int = Field(default=0, ge=0, le=11)
    mode: Literal["major", "minor"] = "major"

    @property
    def scale(self) -> tuple[int, ...]:
        intervals = (0, 2, 4, 5, 7, 9, 11) if self.mode == "major" else (0, 2, 3, 5, 7, 8, 10)
        return tuple((self.tonic + step) % 12 for step in intervals)

    @property
    def name(self) -> str:
        return f"{_PITCH_CLASS_NAMES[self.tonic]} {self.mode}"


class Tuplet(Record):
    actual: int = Field(ge=2, le=32)
    normal: int = Field(ge=1, le=32)
    group: str = ""

    @property
    def ratio(self) -> Fraction:
        return Fraction(self.normal, self.actual)


class Note(Record):
    id: Id
    onset: Rational = Field(ge=0)
    duration: Rational = Field(gt=0)
    pitch: Pitch | None = None
    is_rest: bool = False
    tie: Literal["none", "start", "stop", "continue"] = "none"
    articulations: tuple[str, ...] = ()
    velocity: int | None = Field(default=None, ge=1, le=127)
    dissonance: bool = False
    manual: bool = False
    tuplet: Tuplet | None = None
    source_tick: int | None = Field(default=None, ge=0)
    source_duration_ticks: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_note(self) -> Self:
        if self.is_rest:
            if self.pitch is not None:
                raise ValueError("A rest cannot carry a pitch")
            if self.tie != "none":
                raise ValueError("A rest cannot carry a tie")
            if self.articulations:
                raise ValueError("A rest cannot carry articulations")
        elif self.pitch is None:
            raise ValueError("A note requires a pitch or is_rest=True")
        _check_articulations(self.articulations)
        return self

    @property
    def end(self) -> Fraction:
        return self.onset + self.duration

    @property
    def midi(self) -> int | None:
        return None if self.pitch is None else self.pitch.midi


class Voice(Record):
    id: Id
    name: str = ""
    instrument: Id = "osc.piano"
    staff: int = Field(default=1, ge=1, le=4)
    clef: Literal["treble", "bass", "alto", "tenor", "percussion", "grand"] = "treble"
    transposition: Transposition = Transposition()
    percussion: bool = False
    drum_kit: str | None = None
    notes: tuple[Note, ...] = ()

    @model_validator(mode="after")
    def check_voice(self) -> Self:
        _unique((note.id for note in self.notes), f"note on voice {self.id}")
        return self

    def concert_midi(self, pitch: Pitch) -> int:
        return pitch.midi

    def written_midi(self, concert_midi: int) -> int:
        return self.transposition.written_midi(concert_midi)


class MotifNote(Record):
    onset: Rational = Field(ge=0)
    duration: Rational = Field(gt=0)
    pitch: Pitch | None = None
    is_rest: bool = False
    articulations: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_motif_note(self) -> Self:
        if self.is_rest and self.pitch is not None:
            raise ValueError("A motif rest cannot carry a pitch")
        if not self.is_rest and self.pitch is None:
            raise ValueError("A motif note requires a pitch or is_rest=True")
        _check_articulations(self.articulations)
        return self


class Motif(Record):
    id: Id
    name: str = ""
    notes: tuple[MotifNote, ...] = Field(min_length=1)
    optional: bool = False
    label: str = ""

    @property
    def length(self) -> Fraction:
        return max(note.onset + note.duration for note in self.notes)


class Section(Record):
    id: Id
    name: str = ""
    start_bar: int = Field(ge=0)
    end_bar: int = Field(ge=1)
    motif: Id | None = None
    description: str = ""

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.end_bar <= self.start_bar:
            raise ValueError("Section end_bar must be greater than start_bar")
        return self

    @property
    def bars(self) -> int:
        return self.end_bar - self.start_bar


class Chord(Record):
    id: Id
    at: Rational = Field(ge=0)
    duration: Rational = Field(gt=0)
    root: int = Field(ge=0, le=11)
    quality: Literal[
        "maj", "min", "dim", "aug", "dom7", "maj7", "min7", "dim7", "halfdim7",
        "sus2", "sus4", "minmaj7", "6", "min6", "9", "min9", "maj9", "add9", "5",
    ] = "maj"
    bass: int | None = Field(default=None, ge=0, le=11)
    section: Id | None = None

    @property
    def end(self) -> Fraction:
        return self.at + self.duration

    @property
    def symbol(self) -> str:
        root = _PITCH_CLASS_NAMES[self.root]
        label = _QUALITY_LABELS[self.quality]
        if self.bass is not None and self.bass != self.root:
            return f"{root}{label}/{_PITCH_CLASS_NAMES[self.bass]}"
        return f"{root}{label}"

    def intervals(self) -> tuple[int, ...]:
        return CHORD_INTERVALS[self.quality]

    def pitch_classes(self) -> tuple[int, ...]:
        result = [self.root]
        for interval in self.intervals():
            pc = (self.root + interval) % 12
            if pc not in result:
                result.append(pc)
        return tuple(result)

    def bass_pitch_class(self) -> int:
        return self.root if self.bass is None else self.bass


class Dynamic(Record):
    id: Id
    at: Rational = Field(ge=0)
    marking: str = Field(default="mf", min_length=1, max_length=8, pattern=r"^[a-z]+$")
    voice: Id | None = None
    shape: Literal["mark", "crescendo", "diminuendo"] = "mark"
    end: Rational | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        if self.end is not None and self.end <= self.at:
            raise ValueError("Dynamic end must be greater than its start")
        if self.shape == "mark" and self.end is not None:
            raise ValueError("A dynamic mark cannot have an end")
        if self.shape != "mark" and self.end is None:
            raise ValueError("A hairpin requires an end")
        return self

    @property
    def level(self) -> float:
        return DYNAMIC_LEVELS.get(self.marking, 0.55)


class Repeat(Record):
    id: Id
    start: Rational = Field(ge=0)
    end: Rational = Field(gt=0)
    times: int = Field(default=2, ge=2, le=16)

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if self.end <= self.start:
            raise ValueError("Repeat end must be greater than start")
        return self


class ScoreSource(Record):
    kind: Literal["original", "midi", "musicxml", "generated", "edited"] = "original"
    ticks_per_quarter: int = Field(default=480, ge=1, le=100000)
    divisions: int | None = Field(default=None, ge=1, le=1000000)
    reference: str = ""
    preserve_ticks: bool = True


class Score(Record):
    format: Literal["openscissors.score/1"] = "openscissors.score/1"
    id: Id
    title: str = ""
    composer: str = ""
    key: KeySignature = KeySignature()
    meter: MeterMap = MeterMap()
    tempo: TempoMap = TempoMap()
    length: Rational = Field(default=Fraction(4), gt=0)
    source: ScoreSource = ScoreSource()
    sections: tuple[Section, ...] = ()
    motifs: tuple[Motif, ...] = ()
    chords: tuple[Chord, ...] = ()
    voices: tuple[Voice, ...] = ()
    dynamics: tuple[Dynamic, ...] = ()
    repeats: tuple[Repeat, ...] = ()

    @model_validator(mode="after")
    def check_score(self) -> Self:
        _unique((v.id for v in self.voices), "voice")
        _unique((n.id for v in self.voices for n in v.notes), "note")
        _unique((s.id for s in self.sections), "section")
        _unique((m.id for m in self.motifs), "motif")
        _unique((c.id for c in self.chords), "chord")
        _unique((d.id for d in self.dynamics), "dynamic")
        _unique((r.id for r in self.repeats), "repeat")
        voice_ids = {v.id for v in self.voices}
        motif_ids = {m.id for m in self.motifs}
        section_ids = {s.id for s in self.sections}
        for section in self.sections:
            if section.motif is not None and section.motif not in motif_ids:
                raise ValueError(f"Unknown section motif: {section.motif}")
            if section.start_bar < (0 if self.meter.pickup > 0 else 1):
                raise ValueError("Section starts before the first score bar")
        bars = self.meter.bars_until(self.length)
        if not bars:
            raise ValueError("Score length must cover at least one bar")
        last_bar = bars[-1].number
        for section in self.sections:
            if section.start_bar > last_bar or section.end_bar > last_bar + 1:
                raise ValueError(f"Section {section.id} extends beyond the score")
        for voice in self.voices:
            for note in voice.notes:
                if note.end > self.length:
                    raise ValueError(f"Note {note.id} exceeds score length")
        for chord in self.chords:
            if chord.at >= self.length or chord.end > self.length:
                raise ValueError(f"Chord {chord.id} exceeds score length")
            if chord.section is not None and chord.section not in section_ids:
                raise ValueError(f"Unknown chord section: {chord.section}")
        for dynamic in self.dynamics:
            if dynamic.at > self.length:
                raise ValueError(f"Dynamic {dynamic.id} starts after score length")
            if dynamic.end is not None and dynamic.end > self.length:
                raise ValueError(f"Dynamic {dynamic.id} ends after score length")
            if dynamic.voice is not None and dynamic.voice not in voice_ids:
                raise ValueError(f"Unknown dynamic voice: {dynamic.voice}")
        ordered = sorted(self.repeats, key=lambda item: (item.start, item.end))
        for repeat in ordered:
            if repeat.end > self.length:
                raise ValueError(f"Repeat {repeat.id} exceeds score length")
        for left, right in zip(ordered, ordered[1:], strict=False):
            if right.start < left.end:
                raise ValueError("Repeats cannot overlap or nest")
        for repeat in ordered:
            for voice in self.voices:
                for note in voice.notes:
                    overlaps = note.onset < repeat.end and note.end > repeat.start
                    inside = note.onset >= repeat.start and note.end <= repeat.end
                    if overlaps and not inside:
                        raise ValueError(
                            f"Note {note.id} crosses repeat {repeat.id} boundary"
                        )
        return self

    def voice(self, voice_id: str) -> Voice:
        for voice in self.voices:
            if voice.id == voice_id:
                return voice
        raise ValueError(f"Unknown voice: {voice_id}")

    def note(self, note_id: str) -> tuple[Voice, Note]:
        for voice in self.voices:
            for note in voice.notes:
                if note.id == note_id:
                    return voice, note
        raise ValueError(f"Unknown note: {note_id}")

    def chord(self, chord_id: str) -> Chord:
        for chord in self.chords:
            if chord.id == chord_id:
                return chord
        raise ValueError(f"Unknown chord: {chord_id}")

    def section(self, section_id: str) -> Section:
        for section in self.sections:
            if section.id == section_id:
                return section
        raise ValueError(f"Unknown section: {section_id}")

    def motif(self, motif_id: str) -> Motif:
        for motif in self.motifs:
            if motif.id == motif_id:
                return motif
        raise ValueError(f"Unknown motif: {motif_id}")

    def bar_notes(
        self, bar: int, voices: tuple[str, ...] | list[str] | None = None
    ) -> list[tuple[Voice, Note]]:
        start, end = self.meter.bar_span(bar)
        selected = None if voices is None else set(voices)
        rows: list[tuple[Voice, Note]] = []
        for voice in self.voices:
            if selected is not None and voice.id not in selected:
                continue
            for note in voice.notes:
                if note.onset < end and note.end > start:
                    rows.append((voice, note))
        return rows

    def bar_of(self, position: Fraction) -> int:
        return self.meter.bar_for_position(position)

    def total_bars(self) -> int:
        return self.meter.bar_count(self.length)

    def clock_summary(self, fps: Fraction = Fraction(30), sample_rate: int = 48000) -> dict:
        from .clock import MusicalClock

        clock = MusicalClock(
            meter=self.meter, tempo=self.tempo, fps=fps, sample_rate=sample_rate
        )
        first = clock.bar_time_point(1)
        last_bar = self.meter.bars_until(self.length)[-1].number
        last = clock.bar_time_point(last_bar)
        return {
            "bars": self.total_bars(),
            "first_bar": first.model_dump(mode="json"),
            "last_bar": last.model_dump(mode="json"),
            "length_position": str(self.length),
            "length_seconds": str(self.tempo.seconds_at(self.length)),
            "length_samples": clock.position_sample(self.length),
        }


def _digest(payload: dict) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf8")).hexdigest()


def score_digest(score: Score) -> str:
    return _digest(score.model_dump(mode="json"))


def performance_digest(performance: Performance) -> str:
    return _digest(performance.model_dump(mode="json"))


class ExpandedNote(Record):
    id: Id
    source_note_id: Id
    voice: Id
    occurrence: int = Field(default=0, ge=0)
    onset: Rational = Field(ge=0)
    duration: Rational = Field(gt=0)
    pitch: Pitch | None = None
    is_rest: bool = False
    tie: Literal["none", "start", "stop", "continue"] = "none"
    articulations: tuple[str, ...] = ()
    velocity: int | None = Field(default=None, ge=1, le=127)
    dissonance: bool = False
    manual: bool = False
    tuplet: Tuplet | None = None
    source_tick: int | None = None
    source_duration_ticks: int | None = None

    @property
    def end(self) -> Fraction:
        return self.onset + self.duration


class Expansion(Record):
    source_score_id: Id
    length: Rational = Field(gt=0)
    notes: tuple[ExpandedNote, ...] = ()
    repeats: tuple[Repeat, ...] = ()


def expand_repeats(score: Score) -> Expansion:
    """Expand repeats into a linear performance timeline with stable occurrence IDs."""
    repeats = sorted(score.repeats, key=lambda item: item.start)
    extras: dict[str, Fraction] = {}
    for repeat in repeats:
        extras[repeat.id] = (repeat.times - 1) * (repeat.end - repeat.start)
    expanded: list[ExpandedNote] = []
    for voice in score.voices:
        for note in voice.notes:
            containing = next(
                (
                    repeat
                    for repeat in repeats
                    if note.onset >= repeat.start and note.end <= repeat.end
                ),
                None,
            )
            if containing is not None:
                base_shift = sum(
                    (extras[repeat.id] for repeat in repeats if repeat.end <= containing.start),
                    Fraction(0),
                )
                for pass_index in range(containing.times):
                    local = note.onset - containing.start
                    onset = base_shift + pass_index * (
                        containing.end - containing.start
                    ) + local
                    occurrence_id = (
                        note.id if pass_index == 0 else f"{note.id}.r{pass_index + 1}"
                    )
                    expanded.append(
                        ExpandedNote(
                            id=occurrence_id,
                            source_note_id=note.id,
                            voice=voice.id,
                            occurrence=pass_index,
                            onset=onset,
                            duration=note.duration,
                            pitch=note.pitch,
                            is_rest=note.is_rest,
                            tie=note.tie,
                            articulations=note.articulations,
                            velocity=note.velocity,
                            dissonance=note.dissonance,
                            manual=note.manual,
                            tuplet=note.tuplet,
                            source_tick=note.source_tick,
                            source_duration_ticks=note.source_duration_ticks,
                        )
                    )
            else:
                shift = sum(
                    (extras[repeat.id] for repeat in repeats if repeat.end <= note.onset),
                    Fraction(0),
                )
                expanded.append(
                    ExpandedNote(
                        id=note.id,
                        source_note_id=note.id,
                        voice=voice.id,
                        occurrence=0,
                        onset=note.onset + shift,
                        duration=note.duration,
                        pitch=note.pitch,
                        is_rest=note.is_rest,
                        tie=note.tie,
                        articulations=note.articulations,
                        velocity=note.velocity,
                        dissonance=note.dissonance,
                        manual=note.manual,
                        tuplet=note.tuplet,
                        source_tick=note.source_tick,
                        source_duration_ticks=note.source_duration_ticks,
                    )
                )
    expanded.sort(key=lambda item: (item.onset, item.voice, item.id))
    _unique((note.id for note in expanded), "expanded note")
    total_length = score.length + sum(extras.values(), Fraction(0))
    return Expansion(
        source_score_id=score.id,
        length=total_length,
        notes=tuple(expanded),
        repeats=tuple(repeats),
    )


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------


class Vibrato(Record):
    rate_hz: float = Field(default=5.5, gt=0, le=20)
    depth_cents: float = Field(default=15, ge=0, le=200)
    delay: Rational = Field(default=Fraction(0), ge=0)
    manual: bool = False


class NotePerformance(Record):
    note_id: Id
    timing_offset: Rational = Field(default=Fraction(0), ge=-16, le=16)
    duration_ratio: float = Field(default=1.0, gt=0.05, le=4)
    velocity: int | None = Field(default=None, ge=1, le=127)
    articulations: tuple[str, ...] = ()
    vibrato: Vibrato | None = None
    manual_timing: bool = False
    manual_duration: bool = False
    manual_velocity: bool = False
    manual_articulation: bool = False
    manual_vibrato: bool = False

    @model_validator(mode="after")
    def check_note(self) -> Self:
        _check_articulations(self.articulations)
        return self

    def is_manual(self) -> bool:
        return any(
            (
                self.manual_timing,
                self.manual_duration,
                self.manual_velocity,
                self.manual_articulation,
                self.manual_vibrato,
                bool(self.vibrato and self.vibrato.manual),
            )
        )


class ControllerEvent(Record):
    id: Id
    at: Rational = Field(ge=0)
    controller: int = Field(ge=0, le=127)
    value: float = Field(ge=0, le=127)
    voice: Id | None = None
    manual: bool = False
    label: str = ""


class PedalEvent(Record):
    id: Id
    at: Rational = Field(ge=0)
    down: bool
    voice: Id | None = None
    manual: bool = False


class Tuning(Record):
    id: Id
    voice: Id | None = None
    a4_hz: float = Field(default=440.0, ge=400, le=480)
    temperament: Literal["12tet", "just", "mean_tone", "pythagorean", "custom"] = "12tet"
    cents_offsets: tuple[float, ...] = ()
    reference_cents: float = Field(default=0, ge=-100, le=100)
    manual: bool = False

    @model_validator(mode="after")
    def check_offsets(self) -> Self:
        if self.cents_offsets and len(self.cents_offsets) != 12:
            raise ValueError("Tuning cents_offsets must contain 12 pitch-class offsets")
        for offset in self.cents_offsets:
            if not -100 <= offset <= 100:
                raise ValueError("Tuning offsets must lie in -100..100 cents")
        return self


class Bend(Record):
    id: Id
    at: Rational = Field(ge=0)
    duration: Rational = Field(gt=0)
    semitones: float = Field(ge=-24, le=24)
    voice: Id | None = None
    note_id: Id | None = None
    manual: bool = False


class Variation(Record):
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    timing: float = Field(default=0, ge=0, le=1)
    velocity: float = Field(default=0, ge=0, le=1)
    articulation: float = Field(default=0, ge=0, le=1)
    duration: float = Field(default=0, ge=0, le=1)


class PerformancePhrase(Record):
    id: Id
    voice: Id | None = None
    start: Rational = Field(ge=0)
    end: Rational = Field(gt=0)
    hand_played: bool = False
    label: str = ""

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.end <= self.start:
            raise ValueError("Performance phrase end must be greater than start")
        return self


class Performance(Record):
    format: Literal["openscissors.performance/1"] = "openscissors.performance/1"
    id: Id
    score_id: Id
    notes: tuple[NotePerformance, ...] = ()
    phrases: tuple[PerformancePhrase, ...] = ()
    controllers: tuple[ControllerEvent, ...] = ()
    pedal: tuple[PedalEvent, ...] = ()
    tunings: tuple[Tuning, ...] = ()
    bends: tuple[Bend, ...] = ()
    variation: Variation | None = None

    @model_validator(mode="after")
    def check_performance(self) -> Self:
        _unique((item.note_id for item in self.notes), "note performance")
        _unique((item.id for item in self.phrases), "phrase")
        _unique((item.id for item in self.controllers), "controller event")
        _unique((item.id for item in self.pedal), "pedal event")
        _unique((item.id for item in self.tunings), "tuning")
        _unique((item.id for item in self.bends), "bend")
        return self

    def note_map(self) -> dict[str, NotePerformance]:
        return {item.note_id: item for item in self.notes}

    def phrase_for(self, voice_id: str | None, position: Fraction) -> PerformancePhrase | None:
        for phrase in self.phrases:
            if phrase.voice is not None and voice_id is not None and phrase.voice != voice_id:
                continue
            if phrase.start <= position < phrase.end:
                return phrase
        return None

    def is_hand_played(self, voice_id: str | None, position: Fraction) -> bool:
        phrase = self.phrase_for(voice_id, position)
        return bool(phrase and phrase.hand_played)


# ---------------------------------------------------------------------------
# Mixer, instruments and render plan
# ---------------------------------------------------------------------------


class MidiRange(Record):
    low: int = Field(ge=0, le=127)
    high: int = Field(ge=0, le=127)

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.low > self.high:
            raise ValueError("MIDI range low must not exceed high")
        return self

    def contains(self, midi: int) -> bool:
        return self.low <= midi <= self.high


class ResourceBudget(Record):
    polyphony: int = Field(ge=1, le=4096)
    voices_per_note: int = Field(default=1, ge=1, le=64)
    estimated_memory_bytes: int = Field(default=0, ge=0)
    load_time_ms: float = Field(default=0.0, ge=0)


class Permissions(Record):
    engine: str = "cleared"
    sample: str = "not_applicable"
    preset: str = "cleared"
    demo: str = "cleared"
    rendered_output: str = "cleared"
    notes: str = ""

    _CLEARED = frozenset(
        {"cleared", "original", "not_applicable", "public_domain", "cc0"}
    )

    def is_cleared(self, use: str = "engine") -> bool:
        value = getattr(self, use, None)
        if value is None:
            raise ValueError(f"Unknown permission use: {use}")
        return value in self._CLEARED

    def blocked_uses(self) -> tuple[str, ...]:
        return tuple(
            use
            for use in ("engine", "sample", "preset", "demo", "rendered_output")
            if not self.is_cleared(use)
        )


class FrozenReference(Record):
    kind: Literal["master", "stem", "instrument"]
    path: str = Field(min_length=1)
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    sample_rate: int = Field(ge=1)
    channels: int = Field(default=2, ge=1, le=8)
    format: str = Field(default="wav", min_length=1)
    instrument: Id | None = None
    bus: Id | None = None
    note: str = ""


class Substitution(Record):
    voice: Id
    requested: str
    substitute: str
    source: Literal["instrument", "builtin-fallback", "frozen"] = "instrument"
    available: bool = True
    note: str = ""


class InstrumentResolution(Record):
    voice: Id
    instrument: Id
    version: str = Field(min_length=1)
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    family: str = ""
    engine: str = Field(min_length=1)
    program: int | None = Field(default=None, ge=0, le=127)
    bank: int = Field(default=0, ge=0, le=16383)
    drum_kit: str | None = None
    range: MidiRange = MidiRange(low=0, high=127)
    transposition: Transposition = Transposition()
    tuning: Tuning | None = None
    instruction_map: tuple[dict[str, JsonValue], ...] = ()
    unavailable_articulations: tuple[str, ...] = ()
    dependencies_ok: bool = True
    resource_budget: ResourceBudget = ResourceBudget(polyphony=64)
    permissions: Permissions = Permissions()
    available: bool = True
    source: Literal["engine", "fallback", "frozen"] = "engine"
    fallback_of: Id | None = None
    frozen_reference: Id | None = None


class Insert(Record):
    id: Id
    kind: Literal["eq", "compressor", "limiter", "gain", "delay", "reverb"]
    enabled: bool = True
    gain_db: float = Field(default=0, ge=-100, le=48)
    low_db: float = Field(default=0, ge=-24, le=24)
    mid_db: float = Field(default=0, ge=-24, le=24)
    high_db: float = Field(default=0, ge=-24, le=24)
    mid_hz: float = Field(default=1000, ge=20, le=20000)
    threshold_db: float = Field(default=-18, ge=-60, le=0)
    ratio: float = Field(default=3, ge=1, le=20)
    attack_ms: float = Field(default=10, ge=0, le=2000)
    release_ms: float = Field(default=150, ge=0, le=5000)
    lookahead_ms: float = Field(default=5, ge=0, le=100)
    ceiling_db: float = Field(default=-0.5, ge=-20, le=0)
    delay_ms: float = Field(default=250, ge=0, le=10000)
    feedback: float = Field(default=0.35, ge=0, le=0.95)
    mix: float = Field(default=1.0, ge=0, le=1)
    rt60_s: float = Field(default=1.2, ge=0.05, le=10)
    pre_delay_ms: float = Field(default=20, ge=0, le=200)
    seed: int = Field(default=1, ge=0, le=2**31 - 1)
    latency_samples: int = Field(default=0, ge=0, le=96000)
    plugin: str = ""
    nondeterministic: bool = False

    def latency(self) -> int:
        return self.latency_samples if self.enabled else 0


class Send(Record):
    id: Id
    to: Id
    gain_db: float = Field(default=0, ge=-100, le=48)
    pre_fader: bool = False
    enabled: bool = True


class Sidechain(Record):
    id: Id
    source: Id
    threshold_db: float = Field(default=-24, ge=-60, le=0)
    ratio: float = Field(default=4, ge=1, le=20)
    attack_ms: float = Field(default=10, ge=0, le=2000)
    release_ms: float = Field(default=120, ge=0, le=5000)
    enabled: bool = True


class ExternalSource(Record):
    kind: Literal["project_track", "stem"] = "stem"
    track_id: Id | None = None
    sequence: Id | None = None
    path: str | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if self.kind == "project_track" and self.track_id is None:
            raise ValueError("A project_track external source requires track_id")
        return self


class BusSpec(Record):
    id: Id
    name: str = ""
    kind: Literal["track", "return", "subgroup", "master"] = "track"
    parent: Id | None = None
    voice: Id | None = None
    external: ExternalSource | None = None
    gain_db: float = Field(default=0, ge=-100, le=48)
    pan: float = Field(default=0, ge=-1, le=1)
    mute: bool = False
    solo: bool = False
    inserts: tuple[Insert, ...] = ()
    sends: tuple[Send, ...] = ()
    sidechains: tuple[Sidechain, ...] = ()
    gain_keys: tuple[GainKey, ...] = ()

    @model_validator(mode="after")
    def check_bus(self) -> Self:
        _unique((item.id for item in self.inserts), f"insert on bus {self.id}")
        _unique((item.id for item in self.sends), f"send on bus {self.id}")
        _unique((item.id for item in self.sidechains), f"sidechain on bus {self.id}")
        if self.voice is not None and self.external is not None:
            raise ValueError("A bus cannot carry both a score voice and an external source")
        if self.voice is not None and self.kind != "track":
            raise ValueError("Only track buses can carry a score voice")
        if self.external is not None and self.kind != "track":
            raise ValueError("Only track buses can carry an external source")
        for left, right in zip(self.gain_keys, self.gain_keys[1:], strict=False):
            if left.at >= right.at:
                raise ValueError("Gain keys must have strictly increasing timeline times")
        if self.kind == "master":
            if self.parent is not None:
                raise ValueError("The master bus cannot have a parent")
            if self.voice or self.external or self.sends or self.sidechains:
                raise ValueError("The master bus cannot carry sources, sends or sidechains")
        elif self.parent is None:
            raise ValueError(f"Bus {self.id} requires a parent")
        if self.kind == "subgroup" and self.inserts:
            raise ValueError(
                "Subgroup buses do not carry inserts; route processing on tracks, returns "
                "or master so stem reconstruction stays exact"
            )
        if self.kind in ("return", "subgroup") and (self.voice or self.external):
            raise ValueError("Return and subgroup buses cannot carry sources")
        if self.kind == "subgroup" and (self.sends or self.sidechains):
            raise ValueError("Subgroups route children; use track sends or sidechains")
        return self

    def latency_samples(self) -> int:
        return sum(insert.latency() for insert in self.inserts)


class MixSession(Record):
    format: Literal["openscissors.scoring.session/1"] = "openscissors.scoring.session/1"
    id: Id
    name: str = ""
    sequence: Id = "main"
    master: Id = "master"
    buses: tuple[BusSpec, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_session(self) -> Self:
        _unique((bus.id for bus in self.buses), "bus")
        by_id = {bus.id: bus for bus in self.buses}
        master = by_id.get(self.master)
        if master is None or master.kind != "master":
            raise ValueError("MixSession requires a master bus with the declared ID")
        masters = [bus for bus in self.buses if bus.kind == "master"]
        if len(masters) != 1:
            raise ValueError("MixSession requires exactly one master bus")
        voices: set[str] = set()
        track_refs: set[str] = set()
        for bus in self.buses:
            if bus.id != self.master:
                parent = by_id.get(bus.parent or "")
                if parent is None:
                    raise ValueError(f"Bus {bus.id} references unknown parent {bus.parent}")
                if parent.kind not in ("master", "subgroup"):
                    raise ValueError("Bus parents must be master or subgroup buses")
                # Walk the parent chain to reject cycles and detached buses.
                seen: set[str] = set()
                cursor = bus
                while cursor.id != self.master:
                    if cursor.id in seen:
                        raise ValueError("Bus parent graph contains a cycle")
                    seen.add(cursor.id)
                    if cursor.parent is None or cursor.parent not in by_id:
                        raise ValueError(f"Bus {cursor.id} is not connected to {self.master}")
                    cursor = by_id[cursor.parent]
            if bus.voice is not None:
                if bus.voice in voices:
                    raise ValueError(f"Voice {bus.voice} has more than one track bus")
                voices.add(bus.voice)
            if bus.external is not None and bus.external.track_id is not None:
                key = f"{bus.external.sequence or self.sequence}:{bus.external.track_id}"
                if key in track_refs:
                    raise ValueError(f"External track {key} is routed more than once")
                track_refs.add(key)
            for send in bus.sends:
                if bus.kind != "track":
                    raise ValueError("Only track buses can send to returns")
                target = by_id.get(send.to)
                if target is None or target.kind != "return" or target.id == bus.id:
                    raise ValueError(f"Send {send.id} must target a return bus")
                if send.to == bus.id:
                    raise ValueError("A bus cannot send to itself")
            for sidechain in bus.sidechains:
                if sidechain.source == bus.id:
                    raise ValueError("A bus cannot sidechain itself")
                source = by_id.get(sidechain.source)
                if source is None or source.kind == "master":
                    raise ValueError(
                        f"Sidechain {sidechain.id} references an unknown or master source"
                    )
        return self

    def bus(self, bus_id: str) -> BusSpec:
        for bus in self.buses:
            if bus.id == bus_id:
                return bus
        raise ValueError(f"Unknown bus: {bus_id}")

    def track_buses(self) -> tuple[BusSpec, ...]:
        return tuple(bus for bus in self.buses if bus.kind == "track")

    def return_buses(self) -> tuple[BusSpec, ...]:
        return tuple(bus for bus in self.buses if bus.kind == "return")


class StemPlan(Record):
    id: Id
    name: str
    kind: Literal["master", "dry", "wet"]
    bus: Id
    description: str = ""


class BusTiming(Record):
    bus: Id
    insert_latency_samples: int = Field(default=0, ge=0)
    path_latency_samples: int = Field(default=0, ge=0)


class Compensation(Record):
    source: Id
    target: Id
    edge: Literal["direct", "send"]
    samples: int = Field(default=0, ge=0)


class Diagnostic(Record):
    level: Literal["info", "warning", "error"] = "info"
    code: str = Field(min_length=1)
    message: str = ""
    object: str = ""
    voice: Id | None = None
    instrument: Id | None = None
    details: dict[str, str] = {}


class HeldNote(Record):
    voice: Id
    note_id: Id
    midi: int = Field(ge=0, le=127)
    started_at_sample: int = Field(ge=0)
    release_at_sample: int = Field(ge=0)
    sustained_by_pedal: bool = False


class SeekState(Record):
    requested_start_sample: int = Field(ge=0)
    render_start_sample: int = Field(ge=0)
    pedal_down: bool = False
    held_notes: tuple[HeldNote, ...] = ()
    tail_samples: int = Field(default=0, ge=0)
    reverb_tail_samples: int = Field(default=0, ge=0)
    delay_tail_samples: int = Field(default=0, ge=0)
    seek_position: Rational = Field(default=Fraction(0), ge=0)
    seek_seconds: Rational = Field(default=Fraction(0), ge=0)

    @model_validator(mode="after")
    def check_seek(self) -> Self:
        if self.render_start_sample > self.requested_start_sample:
            raise ValueError("Preroll render start must not exceed the requested start")
        return self


class RenderEvent(Record):
    id: Id
    kind: Literal["note_on", "note_off", "control", "pedal", "bend"]
    voice: Id
    at_sample: int = Field(ge=0)
    source_position: Rational | None = Field(default=None, ge=0)
    note_id: Id | None = None
    source_note_id: Id | None = None
    midi: int | None = Field(default=None, ge=0, le=127)
    velocity: int | None = Field(default=None, ge=0, le=127)
    controller: int | None = Field(default=None, ge=0, le=127)
    value: float | None = None
    articulation: str | None = None
    substituted_from: str | None = None
    manual_override: bool = False
    vibrato_cents: float | None = Field(default=None, ge=0, le=200)
    vibrato_rate_hz: float | None = Field(default=None, gt=0, le=20)
    vibrato_delay_seconds: float = Field(default=0.0, ge=0, le=5)
    tuning_cents: float | None = Field(default=None, ge=-200, le=200)

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.kind == "note_on":
            if self.midi is None or self.velocity is None:
                raise ValueError("note_on events require midi and velocity")
        elif self.kind == "note_off":
            if self.midi is None:
                raise ValueError("note_off events require midi")
        elif self.kind == "control":
            if self.controller is None or self.value is None:
                raise ValueError("control events require controller and value")
            if not 0 <= self.value <= 127:
                raise ValueError("control values must lie in 0..127")
        elif self.kind == "pedal":
            if self.value not in (0, 127):
                raise ValueError("pedal values must be 0 or 127")
        elif self.kind == "bend":
            if self.value is None or not -24 <= self.value <= 24:
                raise ValueError("bend values are semitone offsets in -24..24")
        return self


class WorkerPlan(Record):
    protocol: Literal["openscissors.scoring.audio-worker/1"] = (
        "openscissors.scoring.audio-worker/1"
    )
    sample_rate: int = Field(ge=1)
    buffer_size: int = Field(default=128, ge=16, le=4096)
    lookahead_samples: int = Field(default=256, ge=0)
    prebuffer_samples: int = Field(default=512, ge=0)
    seek_strategy: Literal["preroll-state"] = "preroll-state"
    range_behavior: str = (
        "seek emits held notes, pedal state and tail-aware preroll; blocks stop at range end"
    )
    deterministic: bool = True
    nondeterministic: tuple[str, ...] = ()
    max_polyphony: int = Field(default=1, ge=1)
    instrument_engines: tuple[str, ...] = ()


class RenderPlan(Record):
    format: Literal["openscissors.scoring.render_plan/1"] = (
        "openscissors.scoring.render_plan/1"
    )
    id: Id
    score_id: Id
    performance_id: Id
    score_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    performance_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    sequence: Id = "main"
    fps: Rational = Field(default=Fraction(30), gt=0)
    sample_rate: int = Field(default=48000, ge=1)
    resolution: int = Field(default=480, ge=1)
    tempo: TempoMap = TempoMap()
    meter: MeterMap = MeterMap()
    expanded_length: Rational = Field(ge=0)
    cue_length_samples: int = Field(ge=0)
    start_sample: int = Field(default=0, ge=0)
    end_sample: int = Field(gt=0)
    preroll_start_sample: int = Field(default=0, ge=0)
    seek: SeekState = SeekState(requested_start_sample=0, render_start_sample=0)
    instruments: tuple[InstrumentResolution, ...] = ()
    events: tuple[RenderEvent, ...] = ()
    session: MixSession = MixSession(
        id="default",
        buses=(BusSpec(id="master", kind="master"),),
    )
    stems: tuple[StemPlan, ...] = ()
    bus_timing: tuple[BusTiming, ...] = ()
    compensations: tuple[Compensation, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    missing_packs: tuple[str, ...] = ()
    substitutions: tuple[Substitution, ...] = ()
    frozen: tuple[FrozenReference, ...] = ()
    nondeterministic: tuple[str, ...] = ()
    worker: WorkerPlan | None = None

    @model_validator(mode="after")
    def check_plan(self) -> Self:
        if self.end_sample <= self.start_sample:
            raise ValueError("Render range end must be greater than start")
        if self.preroll_start_sample > self.start_sample:
            raise ValueError("Preroll start must not exceed range start")
        if self.end_sample > self.cue_length_samples:
            raise ValueError("Render range exceeds the planned cue length")
        if self.seek.requested_start_sample != self.start_sample:
            raise ValueError("Seek state must describe the requested range start")
        if self.seek.render_start_sample != self.preroll_start_sample:
            raise ValueError("Seek state must describe the preroll start")
        _unique((item.id for item in self.events), "render event")
        _unique((item.voice for item in self.instruments), "instrument voice")
        for left, right in zip(self.events, self.events[1:], strict=False):
            if left.at_sample > right.at_sample:
                raise ValueError("Render events must be sorted by sample time")
        voices = {item.voice for item in self.instruments}
        for event in self.events:
            if voices and event.voice not in voices:
                raise ValueError(f"Event {event.id} references an unresolved voice")
        bus_ids = {bus.id for bus in self.session.buses}
        for stem in self.stems:
            if stem.bus not in bus_ids:
                raise ValueError(f"Stem {stem.id} references an unknown bus")
        master_stems = [stem for stem in self.stems if stem.kind == "master"]
        if self.stems and (len(master_stems) != 1 or master_stems[0].bus != self.session.master):
            raise ValueError("A stem plan requires exactly one master stem on the master bus")
        return self


class RenderReport(Record):
    """Deterministic summary returned by offline renders and stem exports."""

    format: Literal["openscissors.scoring.render_report/1"] = (
        "openscissors.scoring.render_report/1"
    )
    plan_id: Id
    master_file: str
    master_format: Literal["wav", "flac"]
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    sample_rate: int = Field(ge=1)
    channels: int = Field(default=2, ge=1, le=8)
    start_sample: int = Field(ge=0)
    end_sample: int = Field(gt=0)
    frames: int = Field(ge=0)
    peak: float = Field(ge=0)
    rms: float = Field(ge=0)
    stems: tuple[dict[str, JsonValue], ...] = ()
    reconstruction: dict[str, JsonValue] | None = None
    instruments: tuple[dict[str, JsonValue], ...] = ()
    diagnostics: tuple[dict[str, JsonValue], ...] = ()
    frozen: tuple[dict[str, JsonValue], ...] = ()
    nondeterministic: tuple[str, ...] = ()
    manifest_file: str | None = None
