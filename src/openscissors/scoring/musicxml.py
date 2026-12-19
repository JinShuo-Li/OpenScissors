"""Pure-Python MusicXML 4.0 partwise import/export with loss reports.

The exporter writes original notation, ties, tuplets, articulations, dynamics
(including hairpins), harmony, tempo, meter, repeats, transposition and
percussion maps.  The importer reads the same vocabulary, preserves source
divisions/ticks where exact, and declares unrepresented engraving,
performance and plugin state in a :class:`LossReport`.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from .clock import (
    MeterChange,
    MeterMap,
    TempoEvent,
    TempoMap,
)
from .instruments import instrument_for_program, program_for_instrument
from .loss_report import LossItem, LossReport, make_report
from .models import (
    CHORD_INTERVALS,
    Chord,
    Dynamic,
    KeySignature,
    Note,
    Performance,
    Pitch,
    Repeat,
    Score,
    ScoreSource,
    Transposition,
    Tuplet,
    Voice,
)

__all__ = [
    "export_musicxml",
    "export_musicxml_file",
    "import_musicxml",
    "import_musicxml_file",
    "LossReport",
]

_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_NCNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")

_PC_STEP_SHARP = (
    ("C", 0), ("C", 1), ("D", 0), ("D", 1), ("E", 0), ("F", 0),
    ("F", 1), ("G", 0), ("G", 1), ("A", 0), ("A", 1), ("B", 0),
)
_PC_STEP_FLAT = (
    ("C", 0), ("D", -1), ("D", 0), ("E", -1), ("E", 0), ("F", 0),
    ("G", -1), ("G", 0), ("A", -1), ("A", 0), ("B", -1), ("B", 0),
)
_STEP_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_STEP_ORDER = ("C", "D", "E", "F", "G", "A", "B")

_QUALITY_TO_XML = {
    "maj": "major",
    "min": "minor",
    "dim": "diminished",
    "aug": "augmented",
    "dom7": "dominant",
    "maj7": "major-seventh",
    "min7": "minor-seventh",
    "dim7": "diminished-seventh",
    "halfdim7": "half-diminished",
    "sus2": "suspended-second",
    "sus4": "suspended-fourth",
    "minmaj7": "major-minor",
    "6": "major-sixth",
    "min6": "minor-sixth",
    "9": "dominant-ninth",
    "min9": "minor-ninth",
    "maj9": "major-ninth",
    "add9": "other",
    "5": "power",
}
_XML_TO_QUALITY = {
    "major": "maj",
    "minor": "min",
    "diminished": "dim",
    "augmented": "aug",
    "dominant": "dom7",
    "major-seventh": "maj7",
    "minor-seventh": "min7",
    "diminished-seventh": "dim7",
    "half-diminished": "halfdim7",
    "suspended-second": "sus2",
    "suspended-fourth": "sus4",
    "major-minor": "minmaj7",
    "major-sixth": "6",
    "minor-sixth": "min6",
    "dominant-ninth": "9",
    "minor-ninth": "min9",
    "major-ninth": "maj9",
    "power": "5",
}
_CLEF_TO_XML = {
    "treble": ("G", "2"),
    "bass": ("F", "4"),
    "alto": ("C", "3"),
    "tenor": ("C", "4"),
    "percussion": ("percussion", "2"),
    "grand": ("G", "2"),
}
_XML_TO_CLEF = {
    ("G", "2"): "treble",
    ("F", "4"): "bass",
    ("C", "3"): "alto",
    ("C", "4"): "tenor",
    ("percussion", "2"): "percussion",
    ("percussion", "1"): "percussion",
    ("G", "1"): "grand",
}
_ARTICULATION_TO_XML = {
    "staccato": "staccato",
    "accent": "accent",
    "tenuto": "tenuto",
    "marcato": "strong-accent",
    "staccatissimo": "staccatissimo",
    "spiccato": "spiccato",
}
_XML_TO_ARTICULATION = {
    "strong-accent": "marcato",
    "staccato": "staccato",
    "accent": "accent",
    "tenuto": "tenuto",
    "staccatissimo": "staccatissimo",
    "spiccato": "spiccato",
    "detached-legato": "detached-legato",
}
_SIMPLE_TYPES: tuple[tuple[Fraction, str], ...] = (
    (Fraction(8), "breve"),
    (Fraction(4), "whole"),
    (Fraction(2), "half"),
    (Fraction(1), "quarter"),
    (Fraction(1, 2), "eighth"),
    (Fraction(1, 4), "16th"),
    (Fraction(1, 8), "32nd"),
    (Fraction(1, 16), "64th"),
    (Fraction(1, 32), "128th"),
)
_KEY_FIFTHS = {
    0: 0, 7: 1, 2: 2, 9: 3, 4: 4, 11: 5, 6: 6,
    5: -1, 10: -2, 3: -3, 8: -4, 1: -5,
}


def _round_half_up(value: Fraction) -> int:
    floor = value.numerator // value.denominator
    remainder = value - floor
    return floor + 1 if remainder >= Fraction(1, 2) else floor


def _fifths_for(key: KeySignature) -> int:
    relative_major = key.tonic if key.mode == "major" else (key.tonic + 3) % 12
    return _KEY_FIFTHS[relative_major]


def _key_from_fifths(fifths: int, mode: str) -> KeySignature:
    major_tonic = (fifths * 7) % 12
    if mode == "minor":
        return KeySignature(tonic=(major_tonic - 3) % 12, mode="minor")
    return KeySignature(tonic=major_tonic, mode="major")


def _pc_step_alter(pc: int, *, prefer_flats: bool) -> tuple[str, int]:
    pc = pc % 12
    table = _PC_STEP_FLAT if prefer_flats else _PC_STEP_SHARP
    return table[pc]


def _root_pc(step: str, alter: int) -> int:
    return (_STEP_PC[step] + alter) % 12


def _kebab(tag: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", lambda match: "-" + match.group(1), tag).lower()


def _child_text(element: ET.Element | None, tag: str, default: str | None = None) -> str | None:
    if element is None:
        return default
    found = element.find(tag)
    if found is None or found.text is None:
        return default
    return found.text.strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(element) if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    for child in list(element):
        if _local(child.tag) == name:
            return child
    return None


def _frac(text: str, label: str = "value") -> Fraction:
    try:
        value = Fraction(text.strip())
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(f"Invalid rational {label}: {text!r}") from error
    return value


def _tick_exact(value: Fraction, divisions: int, label: str = "position") -> int:
    scaled = value * divisions
    if scaled.denominator != 1:
        raise ValueError(
            f"MusicXML {label} {value} is not representable at divisions={divisions}"
        )
    return int(scaled.numerator)


def _type_for(duration: Fraction) -> tuple[str, int] | None:
    for base, name in _SIMPLE_TYPES:
        if duration == base:
            return name, 0
        if duration == base * Fraction(3, 2):
            return name, 1
        if duration == base * Fraction(7, 4):
            return name, 2
    return None


def _fresh_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _sanitize_id(base: str, used: set[str]) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", base)
    if not cleaned or not re.match(r"^[A-Za-z0-9_]", cleaned):
        cleaned = f"v-{cleaned}"
    return _fresh_id(cleaned, used)


class _ExportLosses:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], LossItem] = {}

    def add(
        self,
        category: str,
        feature: str,
        message: str,
        *,
        severity: str = "warning",
        preserved: bool = False,
        detail: dict | None = None,
    ) -> None:
        key = (category, feature)
        if key not in self._items:
            self._items[key] = LossItem(
                category=category,  # type: ignore[arg-type]
                feature=feature,
                message=message,
                severity=severity,  # type: ignore[arg-type]
                preserved=preserved,
                detail=detail or {},
            )

    def items(self) -> list[LossItem]:
        return list(self._items.values())


def _xml_bytes(root: ET.Element) -> bytes:
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + body + b"\n"


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    element = ET.SubElement(parent, tag, attrs)
    if text is not None:
        element.text = text
    return element


def _divisions_for(score: Score) -> tuple[int, int, bool]:
    """Return (divisions, lcm_denominators, preserved_from_source)."""
    fractions: list[Fraction] = [score.length]
    for voice in score.voices:
        for note in voice.notes:
            fractions.extend((note.onset, note.duration))
    for chord in score.chords:
        fractions.extend((chord.at, chord.duration))
    for dynamic in score.dynamics:
        fractions.append(dynamic.at)
        if dynamic.end is not None:
            fractions.append(dynamic.end)
    for event in score.tempo.events:
        fractions.append(event.at)
        if event.ramp is not None:
            fractions.append(event.ramp.end_at)
    for change in score.meter.changes:
        fractions.append(change.at)
        fractions.append(change.bar_quarters)
    lcm_den = 1
    for value in fractions:
        lcm_den = math.lcm(lcm_den, value.denominator)
    source_divisions = (
        score.source.divisions if score.source.kind == "musicxml" else None
    )
    if source_divisions and source_divisions % lcm_den == 0:
        return source_divisions, lcm_den, True
    base = source_divisions or (
        score.source.ticks_per_quarter if score.source.kind == "musicxml" else 480
    )
    if base % lcm_den == 0:
        return base, lcm_den, bool(source_divisions)
    combined = math.lcm(base, lcm_den)
    if combined > 100_000_000:
        combined = lcm_den
    return combined, lcm_den, False


def _measure_spans(score: Score) -> list[tuple[int, Fraction, Fraction, Fraction]]:
    spans = []
    for bar in score.meter.bars_until(score.length):
        if bar.start >= score.length:
            break
        end = min(bar.end, score.length)
        duration = end - bar.start
        if duration > 0:
            spans.append((bar.number, bar.start, end, duration))
    if not spans:
        raise ValueError("Score has no measurable bars")
    return spans


def _tie_flags_for_segment(
    note: Note,
    segment_start: Fraction,
    segment_end: Fraction,
) -> tuple[bool, bool]:
    stop = segment_start > note.onset or note.tie in ("stop", "continue")
    start = segment_end < note.end or note.tie in ("start", "continue")
    return stop, start


def _note_xml(
    parent: ET.Element,
    *,
    note: Note,
    written_pitch: Pitch | None,
    duration_ticks: int,
    voice_number: int,
    is_chord: bool,
    tie_start: bool,
    tie_stop: bool,
    written_duration: Fraction,
    tuplet: Tuplet | None,
    xml_id: str | None,
    percussion: bool,
    instrument_ref: str | None,
) -> None:
    attrs: dict[str, str] = {}
    if xml_id is not None:
        attrs["id"] = xml_id
    element = _sub(parent, "note", **attrs)
    if is_chord:
        _sub(element, "chord")
    if note.is_rest:
        _sub(element, "rest")
    elif percussion and written_pitch is not None:
        unpitched = _sub(element, "unpitched")
        _sub(unpitched, "display-step", written_pitch.step)
        _sub(unpitched, "display-octave", str(written_pitch.octave))
        if instrument_ref is not None:
            _sub(element, "instrument", id=instrument_ref)
    else:
        assert written_pitch is not None
        pitch_el = _sub(element, "pitch")
        _sub(pitch_el, "step", written_pitch.step)
        if written_pitch.alter != 0:
            _sub(pitch_el, "alter", str(written_pitch.alter))
        _sub(pitch_el, "octave", str(written_pitch.octave))
    _sub(element, "duration", str(duration_ticks))
    if tie_stop:
        _sub(element, "tie", type="stop")
    if tie_start:
        _sub(element, "tie", type="start")
    _sub(element, "voice", str(voice_number))
    note_type = _type_for(written_duration)
    if note_type is not None:
        type_name, dots = note_type
        _sub(element, "type", type_name)
        for _ in range(dots):
            _sub(element, "dot")
    if tuplet is not None:
        time_mod = _sub(element, "time-modification")
        _sub(time_mod, "actual-notes", str(tuplet.actual))
        _sub(time_mod, "normal-notes", str(tuplet.normal))
    if note.articulations or tie_start or tie_stop:
        notations = _sub(element, "notations")
        if tie_stop:
            _sub(notations, "tied", type="stop")
        if tie_start:
            _sub(notations, "tied", type="start")
        if note.articulations:
            articulations_el = _sub(notations, "articulations")
            for articulation in note.articulations:
                xml_tag = _ARTICULATION_TO_XML.get(articulation)
                if xml_tag is not None:
                    _sub(articulations_el, xml_tag)
                else:
                    _sub(articulations_el, "other-articulation", articulation)


def export_musicxml(
    score: Score,
    performance: Performance | None = None,
) -> tuple[bytes, LossReport]:
    """Serialize a score to MusicXML 4.0 partwise bytes plus loss report."""
    if performance is None:
        performance = Performance(id=f"perf-{score.id}", score_id=score.id)
    if performance.score_id != score.id:
        raise ValueError("Performance score_id must match the score ID")
    divisions, lcm_den, preserved_from_source = _divisions_for(score)
    losses = _ExportLosses()
    losses.add(
        "notation",
        "engraving-layout",
        (
            "MusicXML export preserves musical notation, not page layout, fonts, "
            "engraving or application-specific display settings."
        ),
        severity="info",
    )
    losses.add(
        "expression",
        "performance-realization",
        (
            "Playback-only timing, velocity, vibrato, bends, pedal and tuning are not "
            "encoded as MusicXML notation; use MIDI or the session manifest."
        ),
        severity="info",
    )
    losses.add(
        "plugin_state",
        "plugin-state",
        (
            "MusicXML does not serialize mixer inserts, instrument plugin state, frozen "
            "stems or the session manifest."
        ),
        severity="info",
    )
    if score.sections or score.motifs:
        losses.add(
            "notation",
            "sections-and-motifs",
            (
                "Score sections and motif definitions are not standard MusicXML elements "
                "and are omitted from export."
            ),
            severity="warning",
        )
    if score.repeats:
        aligned_repeats = []
        spans_for_repeat = _measure_spans(score)
        starts = {start for _number, start, _end, _duration in spans_for_repeat}
        ends = {end for _number, _start, end, _duration in spans_for_repeat}
        for repeat in score.repeats:
            if repeat.start in starts and repeat.end in ends:
                aligned_repeats.append(repeat)
            else:
                losses.add(
                    "notation",
                    "unaligned-repeat",
                    (
                        f"Repeat {repeat.id} boundaries do not align with measures and were "
                        "omitted from MusicXML barlines."
                    ),
                    severity="warning",
                )
        repeats_to_export = aligned_repeats
    else:
        repeats_to_export = []
    if score.chords:
        losses.add(
            "notation",
            "chord-durations",
            (
                "MusicXML harmony symbols carry no duration; chord durations are implied by "
                "the following harmony or score end."
            ),
            severity="info",
        )
    if any(dynamic.shape != "mark" for dynamic in score.dynamics):
        losses.add(
            "expression",
            "hairpin-shape",
            (
                "Dynamic hairpins are exported as MusicXML wedge directions between their "
                "start and end positions."
            ),
            severity="info",
        )
    perf_default = (
        not performance.notes
        and not performance.controllers
        and not performance.pedal
        and not performance.bends
        and not performance.tunings
        and not performance.phrases
    )
    if not perf_default:
        losses.add(
            "expression",
            "performance-data",
            (
                "Performance timing offsets, controllers, pedal, bends and tuning exist on "
                "the linked performance and are not written into MusicXML notation."
            ),
            severity="warning",
            detail={
                "note_performances": len(performance.notes),
                "controllers": len(performance.controllers),
                "pedal": len(performance.pedal),
                "bends": len(performance.bends),
            },
        )
    if any(event.ramp is not None for event in score.tempo.events):
        losses.add(
            "timing",
            "tempo-ramp",
            "Tempo ramps are approximated by discrete MusicXML metronome marks at boundaries.",
            severity="warning",
        )
    if any(voice.transposition.total != 0 for voice in score.voices):
        losses.add(
            "notation",
            "transposed-spelling",
            "Written pitches for transposing parts are re-spelled from concert MIDI.",
            severity="info",
        )
    if any(note.tie != "none" for voice in score.voices for note in voice.notes):
        losses.add(
            "notation",
            "tie-crossings",
            (
                "Notes crossing barlines are split into tied MusicXML segments; continuing "
                "segments receive generated identifiers."
            ),
            severity="info",
        )

    root = ET.Element("score-partwise", version="4.0")
    work = _sub(root, "work")
    _sub(work, "work-title", score.title or score.id)
    identification = _sub(root, "identification")
    if score.composer:
        creator = _sub(identification, "creator", score.composer, type="composer")
        creator.set("type", "composer")
    encoding = _sub(identification, "encoding")
    _sub(encoding, "software", "OpenScissors scoring (original implementation)")

    spans = _measure_spans(score)
    prefer_flats = _fifths_for(score.key) < 0

    part_ids: list[str] = []
    used_part_ids: set[str] = set()
    for index, voice in enumerate(score.voices):
        if _NCNAME_RE.fullmatch(voice.id) and voice.id not in used_part_ids:
            part_id = voice.id
            used_part_ids.add(part_id)
        else:
            part_id = _fresh_id(f"P{index + 1}", used_part_ids)
        part_ids.append(part_id)

    # Channel assignment consistent with MIDI conventions (10 is percussion).
    channels: list[int] = []
    used_channels: set[int] = set()
    cursor = 0
    for voice in score.voices:
        percussion = voice.percussion or voice.instrument in ("osc.drums", "osc.percussion")
        if percussion:
            channels.append(9)
            continue
        while cursor in used_channels or cursor == 9:
            cursor += 1
        if cursor > 15:
            channels.append(0)
        else:
            channels.append(cursor)
            used_channels.add(cursor)
            cursor += 1

    part_list = _sub(root, "part-list")
    percussion_note_map: dict[str, dict[int, str]] = {}
    for part_index, voice in enumerate(score.voices):
        part_id = part_ids[part_index]
        percussion = voice.percussion or voice.instrument in ("osc.drums", "osc.percussion")
        score_part = _sub(part_list, "score-part", id=part_id)
        _sub(score_part, "part-name", voice.name or voice.id)
        if percussion:
            midis = sorted(
                {
                    note.pitch.midi
                    for note in voice.notes
                    if not note.is_rest and note.pitch is not None
                }
            )
            percussion_note_map[voice.id] = {}
            for midi in midis:
                instrument_id = f"{part_id}-I{midi}"
                percussion_note_map[voice.id][midi] = instrument_id
                score_inst = _sub(score_part, "score-instrument", id=instrument_id)
                _sub(score_inst, "instrument-name", f"Percussion {midi}")
                midi_inst = _sub(score_part, "midi-instrument", id=instrument_id)
                _sub(midi_inst, "midi-channel", "10")
                _sub(midi_inst, "midi-unpitched", str(midi + 1))
        else:
            instrument_id = f"{part_id}-I1"
            score_inst = _sub(score_part, "score-instrument", id=instrument_id)
            _sub(score_inst, "instrument-name", voice.instrument)
            midi_inst = _sub(score_part, "midi-instrument", id=instrument_id)
            _sub(midi_inst, "midi-channel", str(channels[part_index] + 1))
            program = program_for_instrument(voice.instrument, percussion=False)
            _sub(midi_inst, "midi-program", str(program + 1))
    if not score.voices:
        # MusicXML requires at least one part for a valid part-list; represent an
        # empty score with a single empty part.
        score_part = _sub(part_list, "score-part", id="P1")
        _sub(score_part, "part-name", score.title or score.id)

    # Tempo points (global).
    tempo_points: dict[Fraction, Fraction] = {}
    for event in score.tempo.events:
        tempo_points[event.at] = event.bpm
        if event.ramp is not None:
            tempo_points[event.ramp.end_at] = event.ramp.end_bpm
    if not tempo_points:
        tempo_points[Fraction(0)] = Fraction(120)
    if Fraction(0) not in tempo_points:
        tempo_points[Fraction(0)] = score.tempo.bpm_at(Fraction(0))
    sorted_tempo = sorted(tempo_points.items())

    # Dynamics / harmony / wedges helper per position.
    def measure_index_for_start(position: Fraction) -> int | None:
        for index, (_num, start, end, _duration) in enumerate(spans):
            if start <= position < end:
                return index
        return None

    def measure_index_for_end(position: Fraction) -> int | None:
        for index, (_num, start, end, _duration) in enumerate(spans):
            if start < position <= end:
                return index
        return None

    xml_id_used: set[str] = set()
    note_segment_counts: dict[str, int] = {}
    for voice in score.voices:
        for note in voice.notes:
            overlaps = 0
            for _num, start, end, _duration in spans:
                if note.onset < end and note.end > start:
                    overlaps += 1
            note_segment_counts[note.id] = overlaps

    # Build each part.
    for part_index, voice in enumerate(score.voices):
        part_id = part_ids[part_index]
        percussion = voice.percussion or voice.instrument in ("osc.drums", "osc.percussion")
        part_el = _sub(root, "part", id=part_id)
        part_note_instruments = percussion_note_map.get(voice.id, {})
        # Pre-group directions per measure.
        directions_by_measure: dict[int, list[tuple[Fraction, int, ET.Element]]] = {}
        harmony_by_measure: dict[int, list[tuple[Fraction, ET.Element]]] = {}

        def add_direction(
            position: Fraction,
            element: ET.Element,
            order: int = 0,
            directions_by_measure=directions_by_measure,
        ) -> None:
            index = measure_index_for_start(position)
            if index is None:
                if position == score.length and spans:
                    index = len(spans) - 1
                    measure_start = spans[index][1]
                    offset = (position - measure_start) * divisions
                    if offset.denominator == 1 and int(offset) > 0:
                        offset_el = ET.Element("offset")
                        offset_el.text = str(int(offset))
                        element.append(offset_el)
                    else:
                        return
                else:
                    return
            directions_by_measure.setdefault(index, []).append(
                (position, order, element)
            )

        # Tempo directions in the first part.
        if part_index == 0:
            for position, bpm in sorted_tempo:
                if position > score.length:
                    continue
                if position == score.length and score.length > 0 and len(spans) > 1:
                    # Still place at the final measure end.
                    pass
                direction = ET.Element("direction", placement="above")
                direction_type = _sub(direction, "direction-type")
                metronome = _sub(direction_type, "metronome")
                _sub(metronome, "beat-unit", "quarter")
                _sub(metronome, "per-minute", f"{float(bpm):.6f}".rstrip("0").rstrip("."))
                sound = _sub(direction, "sound")
                sound.set("tempo", f"{float(bpm):.6f}".rstrip("0").rstrip("."))
                add_direction(position, direction, order=0)
        # Dynamics and wedges.
        for dynamic in score.dynamics:
            applies = dynamic.voice == voice.id or (
                dynamic.voice is None and part_index == 0
            )
            if not applies:
                continue
            if dynamic.at > score.length:
                continue
            direction = ET.Element("direction", placement="below")
            direction_type = _sub(direction, "direction-type")
            dynamics_el = _sub(direction_type, "dynamics")
            _sub(dynamics_el, dynamic.marking)
            if dynamic.voice is not None:
                _sub(direction, "voice", voice.id)
            add_direction(dynamic.at, direction, order=1)
            if dynamic.shape in ("crescendo", "diminuendo"):
                start_wedge = ET.Element("direction", placement="below")
                start_type = _sub(start_wedge, "direction-type")
                wedge_el = _sub(start_type, "wedge", type=dynamic.shape)
                wedge_el.set("number", "1")
                if dynamic.voice is not None:
                    _sub(start_wedge, "voice", voice.id)
                add_direction(dynamic.at, start_wedge, order=2)
                stop_wedge = ET.Element("direction", placement="below")
                stop_type = _sub(stop_wedge, "direction-type")
                stop_el = _sub(stop_type, "wedge", type="stop")
                stop_el.set("number", "1")
                if dynamic.voice is not None:
                    _sub(stop_wedge, "voice", voice.id)
                assert dynamic.end is not None
                # Ensure wedge stop is attached within a valid measure, including
                # a measure end boundary via explicit offset.
                index = measure_index_for_end(dynamic.end)
                if index is not None:
                    directions_by_measure.setdefault(index, []).append(
                        (dynamic.end, 2, stop_wedge)
                    )
        # Harmony symbols in first part.
        if part_index == 0 and score.chords:
            for chord in sorted(score.chords, key=lambda item: (item.at, item.id)):
                index = measure_index_for_start(chord.at)
                if index is None:
                    continue
                harmony = ET.Element("harmony")
                root_el = _sub(harmony, "root")
                step, alter = _pc_step_alter(chord.root, prefer_flats=prefer_flats)
                _sub(root_el, "root-step", step)
                if alter:
                    _sub(root_el, "root-alter", str(alter))
                kind_name = _QUALITY_TO_XML[chord.quality]
                kind = _sub(harmony, "kind", kind_name)
                kind.set("text", chord.symbol)
                if chord.bass is not None:
                    bass_el = _sub(harmony, "bass")
                    bass_step, bass_alter = _pc_step_alter(chord.bass, prefer_flats=prefer_flats)
                    _sub(bass_el, "bass-step", bass_step)
                    if bass_alter:
                        _sub(bass_el, "bass-alter", str(bass_alter))
                offset_ticks = _tick_exact(chord.at - spans[index][1], divisions)
                if offset_ticks:
                    _sub(harmony, "offset", str(offset_ticks))
                harmony_by_measure.setdefault(index, []).append((chord.at, harmony))

        for measure_index, (bar_number, measure_start, measure_end, measure_duration) in enumerate(spans):
            measure_attrs: dict[str, str] = {"number": str(bar_number)}
            if bar_number == 0:
                measure_attrs["implicit"] = "yes"
            measure_el = _sub(part_el, "measure", **measure_attrs)
            measure_ticks = _tick_exact(measure_duration, divisions)
            # Attributes.
            active_change = score.meter.changes[0]
            change_here = False
            for change in score.meter.changes:
                if change.at <= measure_start:
                    active_change = change
                if change.at == measure_start and measure_index > 0:
                    change_here = True
            include_attributes = measure_index == 0 or change_here
            if include_attributes:
                attributes = _sub(measure_el, "attributes")
                if measure_index == 0:
                    _sub(attributes, "divisions", str(divisions))
                    key_el = _sub(attributes, "key")
                    _sub(key_el, "fifths", str(_fifths_for(score.key)))
                    _sub(key_el, "mode", score.key.mode)
                if measure_index == 0 or change_here:
                    time_el = _sub(attributes, "time")
                    _sub(time_el, "beats", str(active_change.numerator))
                    _sub(time_el, "beat-type", str(active_change.denominator))
                if measure_index == 0:
                    clef_sign, clef_line = _CLEF_TO_XML[voice.clef]
                    clef_el = _sub(attributes, "clef")
                    _sub(clef_el, "sign", clef_sign)
                    _sub(clef_el, "line", clef_line)
                    if voice.transposition.total != 0:
                        transpose_el = _sub(attributes, "transpose")
                        _sub(
                            transpose_el,
                            "chromatic",
                            str(-voice.transposition.semitones),
                        )
                        if voice.transposition.octave:
                            _sub(
                                transpose_el,
                                "octave-change",
                                str(-voice.transposition.octave),
                            )
            # Repeat barlines (first part).
            if part_index == 0:
                for repeat in repeats_to_export:
                    if repeat.start == measure_start:
                        barline = _sub(measure_el, "barline", location="left")
                        _sub(
                            barline,
                            "repeat",
                            direction="forward",
                            times=str(repeat.times),
                        )
                    if repeat.end == measure_end:
                        barline = _sub(measure_el, "barline", location="right")
                        _sub(
                            barline,
                            "repeat",
                            direction="backward",
                            times=str(repeat.times),
                        )
            # Directions and harmonies.
            direction_entries = sorted(
                directions_by_measure.get(measure_index, []),
                key=lambda item: (item[0], item[1]),
            )
            for position, _order, direction in direction_entries:
                offset_ticks = _tick_exact(position - measure_start, divisions)
                existing_offset = direction.find("offset")
                if existing_offset is not None:
                    if offset_ticks != int(existing_offset.text or "0"):
                        # Replace offset with actual position offset.
                        direction.remove(existing_offset)
                        _sub(direction, "offset", str(offset_ticks))
                elif offset_ticks:
                    _sub(direction, "offset", str(offset_ticks))
                # Move offset before voice? MusicXML accepts offset near end; keep.
                measure_el.append(direction)
            for position, harmony in sorted(
                harmony_by_measure.get(measure_index, []),
                key=lambda item: item[0],
            ):
                offset_ticks = _tick_exact(position - measure_start, divisions)
                existing_offset = harmony.find("offset")
                if existing_offset is not None:
                    if offset_ticks != int(existing_offset.text or "0"):
                        harmony.remove(existing_offset)
                        if offset_ticks:
                            _sub(harmony, "offset", str(offset_ticks))
                elif offset_ticks:
                    _sub(harmony, "offset", str(offset_ticks))
                measure_el.append(harmony)
            # Collect note segments for this measure.
            segments = []
            for note in sorted(voice.notes, key=lambda item: (item.onset, item.id)):
                if note.onset >= measure_end or note.end <= measure_start:
                    continue
                seg_start = max(note.onset, measure_start)
                seg_end = min(note.end, measure_end)
                if seg_end <= seg_start:
                    continue
                tie_stop, tie_start = _tie_flags_for_segment(note, seg_start, seg_end)
                written_pitch = None
                if not note.is_rest and note.pitch is not None:
                    if voice.transposition.total != 0:
                        written_midi = note.pitch.midi + voice.transposition.total
                        if not 0 <= written_midi <= 127:
                            raise ValueError(
                                f"Written pitch of note {note.id} exceeds MIDI range"
                            )
                        written_pitch = Pitch.from_midi(
                            written_midi, prefer_flats=prefer_flats
                        )
                    else:
                        written_pitch = note.pitch
                segments.append(
                    {
                        "note": note,
                        "onset": seg_start,
                        "duration": seg_end - seg_start,
                        "tie_stop": tie_stop,
                        "tie_start": tie_start,
                        "written_pitch": written_pitch,
                    }
                )
            # Group equal onset/duration non-rest notes into chords.
            segments.sort(key=lambda item: (item["onset"], item["duration"], item["note"].id))
            groups: list[list[dict]] = []
            for segment in segments:
                if (
                    groups
                    and not segment["note"].is_rest
                    and not groups[-1][0]["note"].is_rest
                    and groups[-1][0]["onset"] == segment["onset"]
                    and groups[-1][0]["duration"] == segment["duration"]
                ):
                    groups[-1].append(segment)
                else:
                    groups.append([segment])
            groups.sort(key=lambda group: (group[0]["onset"], group[0]["duration"], group[0]["note"].id))
            # Assign groups to non-overlapping streams within the measure.
            streams: list[dict] = []
            for group in groups:
                onset = group[0]["onset"]
                duration = group[0]["duration"]
                target = None
                for stream in streams:
                    if stream["cursor"] <= onset:
                        target = stream
                        break
                if target is None:
                    target = {"cursor": measure_start, "groups": []}
                    streams.append(target)
                target["groups"].append(group)
                target["cursor"] = onset + duration
            if not streams:
                # Represent empty measure with a forward so import knows its length.
                forward = _sub(measure_el, "forward")
                _sub(forward, "duration", str(measure_ticks))
                _sub(forward, "voice", "1")
            for stream_index, stream in enumerate(streams):
                if stream_index > 0:
                    backup = _sub(measure_el, "backup")
                    _sub(backup, "duration", str(measure_ticks))
                cursor_position = measure_start
                for group in stream["groups"]:
                    group_onset = group[0]["onset"]
                    group_duration = group[0]["duration"]
                    gap = group_onset - cursor_position
                    if gap > 0:
                        forward = _sub(measure_el, "forward")
                        _sub(forward, "duration", str(_tick_exact(gap, divisions)))
                        _sub(forward, "voice", str(stream_index + 1))
                        cursor_position = group_onset
                    for chord_index, segment in enumerate(group):
                        note = segment["note"]
                        xml_id = None
                        if (
                            note_segment_counts.get(note.id, 0) == 1
                            and _NCNAME_RE.fullmatch(note.id)
                            and note.id not in xml_id_used
                        ):
                            xml_id = note.id
                            xml_id_used.add(note.id)
                        written_duration = segment["duration"]
                        if note.tuplet is not None:
                            written_duration = segment["duration"] / note.tuplet.ratio
                        instrument_ref = None
                        if percussion and not note.is_rest and note.pitch is not None:
                            instrument_ref = part_note_instruments.get(note.pitch.midi)
                        _note_xml(
                            measure_el,
                            note=note,
                            written_pitch=segment["written_pitch"],
                            duration_ticks=_tick_exact(segment["duration"], divisions),
                            voice_number=stream_index + 1,
                            is_chord=chord_index > 0,
                            tie_start=segment["tie_start"],
                            tie_stop=segment["tie_stop"],
                            written_duration=written_duration,
                            tuplet=note.tuplet,
                            xml_id=xml_id,
                            percussion=percussion,
                            instrument_ref=instrument_ref,
                        )
                    cursor_position = group_onset + group_duration
                if cursor_position < measure_end:
                    forward = _sub(measure_el, "forward")
                    _sub(
                        forward,
                        "duration",
                        str(_tick_exact(measure_end - cursor_position, divisions)),
                    )
                    _sub(forward, "voice", str(stream_index + 1))
    if not score.voices:
        # Emit a minimal empty part matching the part-list placeholder.
        part_el = _sub(root, "part", id="P1")
        for bar_number, measure_start, _measure_end, measure_duration in spans:
            measure_el = _sub(part_el, "measure", number=str(bar_number))
            if bar_number == 0:
                measure_el.set("implicit", "yes")
            if measure_start == spans[0][1]:
                attributes = _sub(measure_el, "attributes")
                _sub(attributes, "divisions", str(divisions))
                key_el = _sub(attributes, "key")
                _sub(key_el, "fifths", str(_fifths_for(score.key)))
                time_el = _sub(attributes, "time")
                _sub(time_el, "beats", "4")
                _sub(time_el, "beat-type", "4")
            forward = _sub(measure_el, "forward")
            _sub(forward, "duration", str(_tick_exact(measure_duration, divisions)))

    # Source-tick preservation check.
    source_ticks_preserved = False
    if score.source.kind == "musicxml" and score.source.preserve_ticks:
        source_divisions = score.source.divisions or score.source.ticks_per_quarter
        all_notes = [note for voice in score.voices for note in voice.notes]
        if source_divisions == divisions and all_notes:
            source_ticks_preserved = all(
                note.source_tick is not None
                and note.source_duration_ticks is not None
                and _round_half_up(note.onset * divisions) == note.source_tick
                and _round_half_up(note.duration * divisions) == note.source_duration_ticks
                for note in all_notes
            )
        if not source_ticks_preserved and source_divisions == divisions:
            losses.add(
                "timing",
                "source-ticks-edited",
                "Source MusicXML ticks changed; exported ticks follow current musical positions.",
                severity="info",
            )
    if score.source.kind == "musicxml" and not preserved_from_source:
        losses.add(
            "timing",
            "resolution-changed",
            (
                f"Output divisions {divisions} differ from source divisions "
                f"{score.source.divisions or score.source.ticks_per_quarter} to represent "
                "current rhythmic values exactly."
            ),
            severity="info",
            detail={
                "source_divisions": score.source.divisions or score.source.ticks_per_quarter,
                "output_divisions": divisions,
            },
        )
    preserved_features = [
        "note_pitch_spelling",
        "rhythmic_positions",
        "ties",
        "tuplets",
        "articulations",
        "dynamics",
        "harmony",
        "tempo_map",
        "meter_map",
        "key_signature",
        "repeats",
        "transposition",
        "part_instruments",
        "source_divisions",
    ]
    if not source_ticks_preserved:
        preserved_features = [
            item for item in preserved_features if item != "source_divisions"
        ]
    report = make_report(
        "musicxml",
        "export",
        resolution=divisions,
        source_resolution=(
            score.source.divisions or score.source.ticks_per_quarter
            if score.source.kind == "musicxml"
            else None
        ),
        preserved_source_ticks=source_ticks_preserved,
        losses=losses.items(),
        preserved_features=preserved_features,
        note_count=sum(
            1 for voice in score.voices for note in voice.notes if not note.is_rest
        ),
        track_count=len(score.voices) if score.voices else 1,
    )
    return _xml_bytes(root), report


def export_musicxml_file(
    path: str | Path,
    score: Score,
    performance: Performance | None = None,
) -> LossReport:
    data, report = export_musicxml(score, performance)
    Path(path).write_bytes(data)
    return report


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


class _ImportState:
    def __init__(self) -> None:
        self.losses: list[LossItem] = []
        self._keys: set[tuple[str, str]] = set()

    def add(
        self,
        category: str,
        feature: str,
        message: str,
        *,
        severity: str = "warning",
        preserved: bool = False,
        detail: dict | None = None,
    ) -> None:
        key = (category, feature)
        if key in self._keys:
            return
        self._keys.add(key)
        self.losses.append(
            LossItem(
                category=category,  # type: ignore[arg-type]
                feature=feature,
                message=message,
                severity=severity,  # type: ignore[arg-type]
                preserved=preserved,
                detail=detail or {},
            )
        )

    def bump(self, key: str, message: str, *, category: str = "notation", feature: str | None = None, severity: str = "warning") -> None:
        self.add(category, feature or key, message, severity=severity)


def _parse_direction(
    direction: ET.Element,
    *,
    measure_start: Fraction,
    cursor: Fraction,
    divisions: int,
    part_voice_id: str,
    last_marking: list[str],
    pending_wedges: list[dict],
    raw_dynamics: list[dict],
    raw_tempos: list[dict],
    state: _ImportState,
) -> None:
    offset_text = _child_text(direction, "offset", "0") or "0"
    try:
        offset_ticks = int(offset_text)
    except ValueError:
        offset_ticks = 0
        state.add(
            "notation",
            "direction-offset",
            f"Invalid direction offset {offset_text!r} treated as zero.",
            severity="warning",
        )
    position = measure_start + cursor + Fraction(offset_ticks, divisions)
    voice_text = _child_text(direction, "voice")
    voice_id = part_voice_id if voice_text == part_voice_id else None
    direction_type = _child(direction, "direction-type")
    tempo_value: Fraction | None = None
    if direction_type is not None:
        for dyn_container in _children(direction_type, "dynamics"):
            for dyn_child in list(dyn_container):
                tag = _local(dyn_child.tag).lower()
                marking = tag
                if tag == "other-dynamics":
                    text = (dyn_child.text or "").strip().lower()
                    if re.fullmatch(r"[a-z]{1,8}", text):
                        marking = text
                    else:
                        continue
                if not re.fullmatch(r"[a-z]{1,8}", marking):
                    continue
                record = {
                    "at": position,
                    "marking": marking,
                    "voice": voice_id,
                    "shape": "mark",
                    "end": None,
                }
                raw_dynamics.append(record)
                last_marking[0] = marking
        for wedge in _children(direction_type, "wedge"):
            kind = wedge.get("type", "")
            if kind in ("crescendo", "diminuendo"):
                pending_wedges.append(
                    {
                        "at": position,
                        "type": kind,
                        "voice": voice_id,
                        "marking": last_marking[0],
                    }
                )
            elif kind == "stop":
                for pending_index in range(len(pending_wedges) - 1, -1, -1):
                    pending = pending_wedges[pending_index]
                    if pending["voice"] == voice_id:
                        pending_wedges.pop(pending_index)
                        break
                else:
                    pending = pending_wedges.pop() if pending_wedges else None
                if pending is not None:
                    attached = False
                    for existing in reversed(raw_dynamics):
                        if (
                            existing["at"] == pending["at"]
                            and existing["voice"] == pending["voice"]
                            and existing["shape"] == "mark"
                        ):
                            existing["shape"] = pending["type"]
                            existing["end"] = position
                            attached = True
                            break
                    if not attached:
                        raw_dynamics.append(
                            {
                                "at": pending["at"],
                                "marking": pending["marking"],
                                "voice": pending["voice"],
                                "shape": pending["type"],
                                "end": position,
                            }
                        )
        for metronome in _children(direction_type, "metronome"):
            per_minute = _child_text(metronome, "per-minute")
            if per_minute:
                try:
                    tempo_value = _frac(per_minute, "per-minute")
                except ValueError:
                    state.add(
                        "timing",
                        "tempo-invalid",
                        f"Ignored invalid metronome marking {per_minute!r}.",
                        severity="warning",
                    )
        for words in list(direction_type):
            if _local(words.tag) in ("rehearsal", "words"):
                state.add(
                    "notation",
                    "direction-words",
                    "MusicXML words/rehearsal directions are not stored in the score.",
                    severity="info",
                )
    sound = _child(direction, "sound")
    if sound is not None and sound.get("tempo"):
        try:
            tempo_value = _frac(sound.get("tempo", ""), "sound tempo")
        except ValueError:
            state.add(
                "timing",
                "tempo-invalid",
                f"Ignored invalid sound tempo {sound.get('tempo')!r}.",
                severity="warning",
            )
    if tempo_value is not None:
        if tempo_value <= 0:
            state.add(
                "timing",
                "tempo-nonpositive",
                "Ignored non-positive MusicXML tempo marking.",
                severity="warning",
            )
        else:
            raw_tempos.append({"at": position, "bpm": tempo_value})


def import_musicxml(
    data: bytes | str,
    *,
    score_id: str = "musicxml-score",
    title: str = "",
    performance_id: str | None = None,
    reference: str = "",
) -> tuple[Score, Performance, LossReport]:
    """Parse MusicXML partwise data into linked Score/Performance records."""
    if isinstance(data, str):
        xml_text = data
    elif isinstance(data, (bytes, bytearray, memoryview)):
        xml_text = bytes(data).decode("utf-8")
    else:
        raise TypeError("MusicXML input must be bytes or str")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as error:
        raise ValueError(f"Invalid MusicXML: {error}") from error
    if _local(root.tag) != "score-partwise":
        raise ValueError(
            "Only MusicXML score-partwise documents are supported; "
            f"found {_local(root.tag)}"
        )
    state = _ImportState()
    title_el = root.find("work/work-title")
    resolved_title = title or (title_el.text.strip() if title_el is not None and title_el.text else "")
    resolved_composer = ""
    identification = _child(root, "identification")
    if identification is not None:
        for creator in _children(identification, "creator"):
            if creator.get("type") == "composer" and creator.text:
                resolved_composer = creator.text.strip()
                break
    # Part list metadata.
    part_list = _child(root, "part-list")
    part_info: dict[str, dict] = {}
    instrument_unpitched: dict[str, int] = {}
    if part_list is not None:
        for score_part in _children(part_list, "score-part"):
            part_id = score_part.get("id", "")
            if not part_id:
                continue
            info = {
                "name": _child_text(score_part, "part-name", "") or "",
                "instrument_name": "",
                "program": 0,
                "channel": 1,
                "instruments": {},
            }
            score_instruments = _children(score_part, "score-instrument")
            for score_inst in score_instruments:
                inst_id = score_inst.get("id", "")
                inst_name = _child_text(score_inst, "instrument-name", "") or ""
                info["instruments"][inst_id] = {"name": inst_name, "midi": None}
                if not info["instrument_name"] and inst_name:
                    info["instrument_name"] = inst_name
            for midi_inst in _children(score_part, "midi-instrument"):
                inst_id = midi_inst.get("id", "")
                entry = info["instruments"].setdefault(inst_id, {"name": "", "midi": None})
                program_text = _child_text(midi_inst, "midi-program")
                if program_text:
                    try:
                        program = int(program_text) - 1
                        if 0 <= program <= 127:
                            entry["program"] = program
                            if info["program"] == 0:
                                info["program"] = program
                    except ValueError:
                        state.add(
                            "instrument",
                            "midi-program-invalid",
                            f"Invalid midi-program {program_text!r} in part {part_id}.",
                            severity="warning",
                        )
                channel_text = _child_text(midi_inst, "midi-channel")
                if channel_text and channel_text.isdigit():
                    info["channel"] = int(channel_text)
                unpitched_text = _child_text(midi_inst, "midi-unpitched")
                if unpitched_text and unpitched_text.isdigit():
                    midi_value = max(0, min(127, int(unpitched_text) - 1))
                    entry["midi"] = midi_value
                    instrument_unpitched[inst_id] = midi_value
            part_info[part_id] = info

    part_elements = _children(root, "part")
    if not part_elements:
        raise ValueError("MusicXML contains no parts")
    parsed_parts: list[dict] = []
    all_raw_meter: list[dict] = []
    all_raw_tempo: list[dict] = []
    raw_dynamics: list[dict] = []
    raw_harmonies: list[dict] = []
    harmony_counter = 0
    divisions_changed = False
    first_part_initial_divisions: int | None = None
    part_layouts: list[dict] = []

    for part_index, part_el in enumerate(part_elements):
        part_id = part_el.get("id", f"P{part_index + 1}")
        info = part_info.get(
            part_id,
            {
                "name": part_id,
                "instrument_name": "",
                "program": 0,
                "channel": 1,
                "instruments": {},
            },
        )
        divisions: int | None = None
        initial_divisions: int | None = None
        clef = "treble"
        transpose = Transposition()
        current_key = KeySignature()
        key_seen = False
        time_numerator, time_denominator = 4, 4
        measure_start = Fraction(0)
        pickup: Fraction | None = None
        part_notes: list[dict] = []
        part_last_marking = ["mf"]
        pending_wedges: list[dict] = []
        part_barlines: list[dict] = []
        measure_counter = 0
        tuplet_counter = 0
        note_counter = 0
        previous_note_onset: Fraction | None = None
        part_time_changes: list[tuple[Fraction, int, int]] = []
        for measure_el in _children(part_el, "measure"):
            measure_number_text = measure_el.get("number", str(measure_counter + 1))
            implicit = measure_el.get("implicit") == "yes"
            cursor = Fraction(0)
            max_cursor = Fraction(0)
            pending_measure_barlines: list[dict] = []
            for child in list(measure_el):
                tag = _local(child.tag)
                if tag == "attributes":
                    div_text = _child_text(child, "divisions")
                    if div_text:
                        try:
                            value = int(div_text)
                            if value <= 0:
                                raise ValueError
                            divisions = value
                            if initial_divisions is None:
                                initial_divisions = value
                                if first_part_initial_divisions is None:
                                    first_part_initial_divisions = value
                            elif value != initial_divisions:
                                divisions_changed = True
                        except ValueError:
                            state.add(
                                "timing",
                                "divisions-invalid",
                                f"Ignored invalid MusicXML divisions value {div_text!r}.",
                                severity="warning",
                            )
                    key_el = _child(child, "key")
                    if key_el is not None and not key_seen:
                        fifths_text = _child_text(key_el, "fifths", "0") or "0"
                        mode = (_child_text(key_el, "mode", "major") or "major").strip()
                        try:
                            current_key = _key_from_fifths(int(fifths_text), "minor" if mode == "minor" else "major")
                            key_seen = True
                        except ValueError:
                            state.add(
                                "notation",
                                "key-signature-invalid",
                                f"Ignored invalid key signature fifths={fifths_text!r}.",
                                severity="warning",
                            )
                    time_el = _child(child, "time")
                    if time_el is not None:
                        beats_text = _child_text(time_el, "beats")
                        beat_type_text = _child_text(time_el, "beat-type")
                        if beats_text and beat_type_text:
                            try:
                                numerator = int(beats_text)
                                denominator = int(beat_type_text)
                                if numerator <= 0 or denominator <= 0:
                                    raise ValueError
                                time_numerator, time_denominator = numerator, denominator
                                part_time_changes.append(
                                    (measure_start, numerator, denominator)
                                )
                                all_raw_meter.append(
                                    {
                                        "at": measure_start,
                                        "numerator": numerator,
                                        "denominator": denominator,
                                    }
                                )
                            except ValueError:
                                state.add(
                                    "notation",
                                    "time-signature-invalid",
                                    f"Ignored invalid MusicXML time signature {beats_text}/{beat_type_text}.",
                                    severity="warning",
                                )
                        elif _child(time_el, "senza-misura") is not None:
                            state.add(
                                "notation",
                                "senza-misura",
                                "Senza-misura time signatures are not supported; kept 4/4.",
                                severity="warning",
                            )
                    clef_el = _child(child, "clef")
                    if clef_el is not None:
                        sign = (_child_text(clef_el, "sign", "G") or "G").strip()
                        line = (_child_text(clef_el, "line", "2") or "2").strip()
                        clef = _XML_TO_CLEF.get((sign, line), clef)
                    transpose_el = _child(child, "transpose")
                    if transpose_el is not None:
                        chromatic_text = _child_text(transpose_el, "chromatic", "0") or "0"
                        octave_text = _child_text(transpose_el, "octave-change", "0") or "0"
                        try:
                            transpose = Transposition(
                                semitones=-int(chromatic_text),
                                octave=-int(octave_text),
                            )
                        except (ValueError, Exception) as error:  # pydantic validation
                            state.add(
                                "notation",
                                "transpose-invalid",
                                f"Ignored invalid transpose marking: {error}",
                                severity="warning",
                            )
                elif tag == "note":
                    if divisions is None:
                        raise ValueError("MusicXML note encountered before divisions attribute")
                    if _child(child, "grace") is not None:
                        state.add(
                            "notation",
                            "grace-notes",
                            "Grace notes are not represented in the score timeline and were skipped.",
                            severity="warning",
                        )
                        continue
                    if _child(child, "cue") is not None:
                        state.add(
                            "notation",
                            "cue-notes",
                            "Cue notes were skipped.",
                            severity="warning",
                        )
                        continue
                    duration_text = _child_text(child, "duration")
                    if duration_text is None:
                        state.add(
                            "notation",
                            "note-duration-missing",
                            "A MusicXML note without duration was skipped.",
                            severity="warning",
                        )
                        continue
                    try:
                        duration_divisions = int(duration_text)
                    except ValueError:
                        state.add(
                            "timing",
                            "duration-invalid",
                            f"Ignored note with invalid duration {duration_text!r}.",
                            severity="warning",
                        )
                        continue
                    if duration_divisions <= 0:
                        state.add(
                            "timing",
                            "duration-nonpositive",
                            "Ignored note with non-positive duration.",
                            severity="warning",
                        )
                        continue
                    duration_q = Fraction(duration_divisions, divisions)
                    is_chord = _child(child, "chord") is not None
                    is_rest = _child(child, "rest") is not None
                    if is_chord:
                        if previous_note_onset is None:
                            onset_rel = cursor
                        else:
                            onset_rel = previous_note_onset
                    else:
                        onset_rel = cursor
                        previous_note_onset = onset_rel
                        cursor += duration_q
                        if cursor > max_cursor:
                            max_cursor = cursor
                    onset_abs = measure_start + onset_rel
                    note_counter += 1
                    xml_id_attr = child.get("id") or ""
                    articulations: list[str] = []
                    tie_types: set[str] = set()
                    notations = _child(child, "notations")
                    if notations is not None:
                        for tied in _children(notations, "tied"):
                            kind = tied.get("type", "")
                            if kind in ("start", "stop", "continue"):
                                tie_types.add(kind)
                        for art_container in _children(notations, "articulations"):
                            for art_child in list(art_container):
                                art_tag = _local(art_child.tag)
                                if art_tag == "other-articulation":
                                    name = (art_child.text or "").strip()
                                    if re.fullmatch(r"[a-z][a-z0-9_-]*", name):
                                        articulations.append(name)
                                else:
                                    mapped = _XML_TO_ARTICULATION.get(
                                        art_tag, _kebab(art_tag)
                                    )
                                    if re.fullmatch(r"[a-z][a-z0-9_-]*", mapped):
                                        articulations.append(mapped)
                        for technical in _children(notations, "technical"):
                            for tech_child in list(technical):
                                tag_name = _kebab(_local(tech_child.tag))
                                if tag_name in ("pizzicato", "tremolo"):
                                    articulations.append(tag_name)
                    for tie_el in _children(child, "tie"):
                        kind = tie_el.get("type", "")
                        if kind in ("start", "stop", "continue"):
                            tie_types.add(kind)
                    if "start" in tie_types and "stop" in tie_types:
                        tie = "continue"
                    elif "start" in tie_types:
                        tie = "start"
                    elif "stop" in tie_types:
                        tie = "stop"
                    else:
                        tie = "none"
                    tuplet: Tuplet | None = None
                    time_mod = _child(child, "time-modification")
                    if time_mod is not None:
                        actual_text = _child_text(time_mod, "actual-notes")
                        normal_text = _child_text(time_mod, "normal-notes")
                        if actual_text and normal_text:
                            try:
                                actual = int(actual_text)
                                normal = int(normal_text)
                                if actual >= 2 and normal >= 1:
                                    tuplet = Tuplet(
                                        actual=actual,
                                        normal=normal,
                                        group=f"{part_id}-tuplet-{tuplet_counter}",
                                    )
                                    tuplet_counter += 1
                            except ValueError:
                                state.add(
                                    "notation",
                                    "tuplet-invalid",
                                    "Ignored invalid time-modification values.",
                                    severity="warning",
                                )
                    if _child(child, "lyric") is not None:
                        state.add(
                            "notation",
                            "lyrics",
                            "MusicXML lyrics are not stored in the score model.",
                            severity="info",
                        )
                    pitch: Pitch | None = None
                    unpitched = False
                    if is_rest:
                        pitch = None
                    else:
                        pitch_el = _child(child, "pitch")
                        unpitched_el = _child(child, "unpitched")
                        if pitch_el is not None:
                            step = (_child_text(pitch_el, "step", "C") or "C").upper()
                            if step not in _STEP_PC:
                                state.add(
                                    "notation",
                                    "pitch-step-invalid",
                                    f"Invalid pitch step {step!r}; used C.",
                                    severity="warning",
                                )
                                step = "C"
                            alter_text = _child_text(pitch_el, "alter", "0") or "0"
                            try:
                                alter = int(round(float(alter_text)))
                            except ValueError:
                                alter = 0
                            octave_text = _child_text(pitch_el, "octave", "4") or "4"
                            try:
                                octave = int(octave_text)
                            except ValueError:
                                octave = 4
                            try:
                                written_pitch = Pitch(
                                    step=step, alter=alter, octave=octave
                                )
                            except Exception as error:  # validation
                                state.add(
                                    "notation",
                                    "pitch-invalid",
                                    f"Skipped note with invalid pitch: {error}",
                                    severity="warning",
                                )
                                continue
                            if transpose.total != 0:
                                concert_midi = written_pitch.midi - transpose.total
                                if not 0 <= concert_midi <= 127:
                                    state.add(
                                        "notation",
                                        "transpose-range",
                                        "Skipped note whose concert pitch left MIDI range.",
                                        severity="warning",
                                    )
                                    continue
                                pitch = Pitch.from_midi(
                                    concert_midi,
                                    prefer_flats=(written_pitch.alter < 0 or _fifths_for(current_key) < 0),
                                )
                            else:
                                pitch = written_pitch
                        elif unpitched_el is not None:
                            unpitched = True
                            inst_el = _child(child, "instrument")
                            inst_id = inst_el.get("id", "") if inst_el is not None else ""
                            if inst_id in instrument_unpitched:
                                pitch = Pitch.from_midi(instrument_unpitched[inst_id])
                            else:
                                display_step = (
                                    _child_text(unpitched_el, "display-step", "C") or "C"
                                ).upper()
                                display_octave_text = _child_text(
                                    unpitched_el, "display-octave", "4"
                                ) or "4"
                                try:
                                    display_octave = int(display_octave_text)
                                    if display_step not in _STEP_PC:
                                        raise ValueError
                                    pitch = Pitch(step=display_step, octave=display_octave)
                                except ValueError:
                                    pitch = Pitch.from_midi(60)
                                    state.add(
                                        "notation",
                                        "unpitched-invalid",
                                        "Unpitched percussion note lacked a MIDI mapping; used 60.",
                                        severity="warning",
                                    )
                        else:
                            state.add(
                                "notation",
                                "note-pitch-missing",
                                "Skipped pitched note with no pitch or unpitched element.",
                                severity="warning",
                            )
                            continue
                    note_id_value = xml_id_attr if _ID_RE.fullmatch(xml_id_attr) else ""
                    if not note_id_value:
                        note_id_value = f"xml-n{note_counter}"
                    part_notes.append(
                        {
                            "id_candidate": note_id_value,
                            "onset": onset_abs,
                            "duration": duration_q,
                            "pitch": pitch,
                            "is_rest": is_rest,
                            "tie": tie,
                            "articulations": tuple(dict.fromkeys(articulations)),
                            "tuplet": tuplet,
                            "unpitched": unpitched,
                            "instrument_id": (
                                child.find("instrument").get("id", "")
                                if _child(child, "instrument") is not None
                                else ""
                            ),
                            "source_duration_ticks": duration_divisions,
                            "source_divisions": divisions,
                            "ordered": note_counter,
                            "chord": is_chord,
                        }
                    )
                elif tag == "forward":
                    if divisions is None:
                        raise ValueError("MusicXML forward before divisions attribute")
                    duration_text = _child_text(child, "duration")
                    if duration_text:
                        try:
                            value = Fraction(int(duration_text), divisions)
                            cursor += value
                            if cursor > max_cursor:
                                max_cursor = cursor
                        except ValueError:
                            state.add(
                                "timing",
                                "forward-invalid",
                                f"Ignored invalid forward duration {duration_text!r}.",
                                severity="warning",
                            )
                elif tag == "backup":
                    if divisions is None:
                        raise ValueError("MusicXML backup before divisions attribute")
                    duration_text = _child_text(child, "duration")
                    if duration_text:
                        try:
                            cursor -= Fraction(int(duration_text), divisions)
                            if cursor < 0:
                                state.add(
                                    "timing",
                                    "backup-negative",
                                    "A MusicXML backup moved before the measure start; clamped.",
                                    severity="warning",
                                )
                                cursor = Fraction(0)
                        except ValueError:
                            state.add(
                                "timing",
                                "backup-invalid",
                                f"Ignored invalid backup duration {duration_text!r}.",
                                severity="warning",
                            )
                    previous_note_onset = None
                elif tag == "direction":
                    if divisions is None:
                        raise ValueError("MusicXML direction before divisions attribute")
                    _parse_direction(
                        child,
                        measure_start=measure_start,
                        cursor=cursor,
                        divisions=divisions,
                        part_voice_id=part_id,
                        last_marking=part_last_marking,
                        pending_wedges=pending_wedges,
                        raw_dynamics=raw_dynamics,
                        raw_tempos=all_raw_tempo,
                        state=state,
                    )
                elif tag == "harmony":
                    if divisions is None:
                        raise ValueError("MusicXML harmony before divisions attribute")
                    if part_index == 0:
                        offset_text = _child_text(child, "offset", "0") or "0"
                        try:
                            offset_ticks = int(offset_text)
                        except ValueError:
                            offset_ticks = 0
                        position = measure_start + cursor + Fraction(offset_ticks, divisions)
                        root_el = _child(child, "root")
                        kind_el = _child(child, "kind")
                        if root_el is not None and kind_el is not None:
                            root_step = (_child_text(root_el, "root-step", "C") or "C").upper()
                            if root_step in _STEP_PC:
                                try:
                                    root_alter = int(
                                        round(float(_child_text(root_el, "root-alter", "0") or "0"))
                                    )
                                except ValueError:
                                    root_alter = 0
                                root_pc = _root_pc(root_step, root_alter)
                                kind_tag = (kind_el.text or "").strip().lower()
                                kind_text = (kind_el.get("text") or "").strip().lower()
                                if kind_tag == "other" and kind_text == "add9":
                                    quality = "add9"
                                elif kind_tag == "other" and kind_text in CHORD_INTERVALS:
                                    quality = kind_text
                                else:
                                    quality = _XML_TO_QUALITY.get(kind_tag, "maj")
                                bass_pc = None
                                bass_el = _child(child, "bass")
                                if bass_el is not None:
                                    bass_step = (
                                        _child_text(bass_el, "bass-step", "C") or "C"
                                    ).upper()
                                    if bass_step in _STEP_PC:
                                        try:
                                            bass_alter = int(
                                                round(float(_child_text(bass_el, "bass-alter", "0") or "0"))
                                            )
                                        except ValueError:
                                            bass_alter = 0
                                        bass_pc = _root_pc(bass_step, bass_alter)
                                harmony_counter += 1
                                raw_harmonies.append(
                                    {
                                        "at": position,
                                        "root": root_pc,
                                        "quality": quality,
                                        "bass": bass_pc,
                                        "ordered": harmony_counter,
                                    }
                                )
                elif tag == "barline":
                    if part_index == 0:
                        location = child.get("location", "right")
                        for repeat_el in _children(child, "repeat"):
                            direction = repeat_el.get("direction", "")
                            times_text = repeat_el.get("times")
                            try:
                                times = max(2, int(times_text)) if times_text else 2
                            except ValueError:
                                times = 2
                            pending_measure_barlines.append(
                                {
                                    "direction": direction,
                                    "location": location,
                                    "times": times,
                                    "measure_start": measure_start,
                                    "max_cursor": None,
                                }
                            )
                        for _ending in _children(child, "ending"):
                            state.add(
                                "notation",
                                "ending-brackets",
                                "MusicXML ending brackets are not represented; repeat times are used.",
                                severity="info",
                            )
                elif tag in ("print", "sound"):
                    if tag == "sound" and child.get("tempo"):
                        if divisions is not None:
                            try:
                                bpm = _frac(child.get("tempo", ""), "sound tempo")
                                if bpm > 0:
                                    all_raw_tempo.append(
                                        {"at": measure_start + cursor, "bpm": bpm}
                                    )
                            except ValueError:
                                pass
                elif tag == "figured-bass":
                    state.add(
                        "notation",
                        "figured-bass",
                        "Figured bass is not stored in the score model.",
                        severity="info",
                    )
                elif tag not in ("attributes", "note", "direction", "harmony", "barline", "print", "sound", "backup", "forward"):
                    state.add(
                        "notation",
                        "unsupported-element",
                        f"Unsupported MusicXML element <{tag}> was ignored.",
                        severity="info",
                    )
            # End of measure: resolve measure duration and repeat positions.
            if max_cursor <= 0:
                expected = Fraction(4 * time_numerator, time_denominator)
                measure_duration = expected
            else:
                measure_duration = max_cursor
            measure_end = measure_start + measure_duration
            if measure_counter == 0:
                expected_bar = Fraction(4 * time_numerator, time_denominator)
                if (implicit or measure_number_text == "0") and Fraction(0) < measure_duration < expected_bar:
                    pickup = measure_duration
                elif implicit and measure_duration < expected_bar:
                    pickup = measure_duration
            for barline in pending_measure_barlines:
                barline["max_cursor"] = measure_duration
                part_barlines.append(barline)
            measure_start = measure_end
            measure_counter += 1
        total_length = measure_start
        # Resolve voice ID for this part.
        parsed_parts.append(
            {
                "part_id": part_id,
                "info": info,
                "initial_divisions": initial_divisions,
                "divisions_changed": divisions is not None and initial_divisions is not None and divisions != initial_divisions,
                "notes": part_notes,
                "meter": part_time_changes,
                "pickup": pickup,
                "clef": clef,
                "transpose": transpose,
                "key": current_key if key_seen else KeySignature(),
                "length": total_length,
                "barlines": part_barlines,
                "pending_wedges": pending_wedges,
            }
        )
        part_layouts.append({"part_index": part_index, "notes": part_notes})

    # Finalize dangling wedges as ordinary dynamic marks at their start.
    for parsed in parsed_parts:
        for pending in parsed["pending_wedges"]:
            raw_dynamics.append(
                {
                    "at": pending["at"],
                    "marking": pending["marking"],
                    "voice": None,
                    "shape": "mark",
                    "end": None,
                }
            )
            state.add(
                "expression",
                "wedge-unclosed",
                "An unclosed dynamic wedge was imported as a plain dynamic mark.",
                severity="warning",
            )

    # Divisions and length.
    if first_part_initial_divisions is None:
        raise ValueError("MusicXML contains no divisions attribute")
    resolution = first_part_initial_divisions
    if divisions_changed:
        state.add(
            "timing",
            "divisions-changed",
            (
                "MusicXML divisions changed between measures; source ticks are preserved "
                "at the initial divisions where exact and normalized otherwise."
            ),
            severity="warning",
        )
    max_end = Fraction(0)
    for part in parsed_parts:
        for note in part["notes"]:
            max_end = max(max_end, note["onset"] + note["duration"])
    length = max((part["length"] for part in parsed_parts), default=Fraction(0))
    length = max(length, max_end)
    if length <= 0:
        # Empty parts: default to one bar in the active meter.
        meter_changes_raw = all_raw_meter or [
            {"at": Fraction(0), "numerator": 4, "denominator": 4}
        ]
        last = meter_changes_raw[0]
        length = Fraction(4 * last["numerator"], last["denominator"])
    # Meter map.
    meter_points: dict[Fraction, tuple[int, int]] = {}
    for item in all_raw_meter:
        if item["at"] <= length:
            meter_points[item["at"]] = (item["numerator"], item["denominator"])
    if Fraction(0) not in meter_points:
        meter_points[Fraction(0)] = (4, 4)
    meter_changes: list[MeterChange] = []
    pickup_value = next((part["pickup"] for part in parsed_parts if part["pickup"] is not None), Fraction(0))
    for position in sorted(meter_points):
        numerator, denominator = meter_points[position]
        candidate = MeterChange(at=position, numerator=numerator, denominator=denominator)
        try:
            MeterMap(
                changes=tuple([*meter_changes, candidate]),
                pickup=pickup_value if meter_changes else Fraction(0),
            )
        except ValueError as error:
            state.add(
                "timing",
                "meter-alignment",
                f"Skipped meter change at {position}: {error}",
                severity="warning",
            )
            continue
        meter_changes.append(candidate)
    if not meter_changes:
        meter_changes = [MeterChange(at=Fraction(0), numerator=4, denominator=4)]
    try:
        meter = MeterMap(changes=tuple(meter_changes), pickup=pickup_value)
    except ValueError as error:
        state.add(
            "timing",
            "pickup-invalid",
            f"Discarded invalid pickup of {pickup_value} quarters: {error}",
            severity="warning",
        )
        pickup_value = Fraction(0)
        meter = MeterMap(changes=tuple(meter_changes), pickup=Fraction(0))
    # Tempo map.
    tempo_points: dict[Fraction, Fraction] = {}
    for item in all_raw_tempo:
        if item["bpm"] > 0 and Fraction(0) <= item["at"] <= length + Fraction(1):
            tempo_points[item["at"]] = item["bpm"]
    if Fraction(0) not in tempo_points:
        tempo_points[Fraction(0)] = Fraction(120)
    tempo_events = [
        TempoEvent(at=position, bpm=tempo_points[position])
        for position in sorted(tempo_points)
    ]
    tempo = TempoMap(events=tuple(tempo_events))
    # Key from first part.
    key = parsed_parts[0]["key"] if parsed_parts else KeySignature()
    for part in parsed_parts[1:]:
        if (part["key"].tonic, part["key"].mode) != (key.tonic, key.mode):
            state.add(
                "notation",
                "part-key-signature",
                "Different part key signatures are reduced to the first part key.",
                severity="info",
            )
            break

    # Build voices.
    used_voice_ids: set[str] = set()
    used_note_ids: set[str] = set()
    voices: list[Voice] = []
    part_voice_ids: dict[str, str] = {}
    for _part_index, part in enumerate(parsed_parts):
        part_id = part["part_id"]
        voice_id = _fresh_id(part_id, used_voice_ids)
        part_voice_ids[part_id] = voice_id
        info = part["info"]
        percussion = (
            part["clef"] == "percussion"
            or info.get("channel") == 10
            or any(note["unpitched"] for note in part["notes"])
        )
        instrument_name = str(info.get("instrument_name") or "")
        if percussion:
            if instrument_name.startswith("gm.drum.") or instrument_name in ("osc.drums", "osc.percussion"):
                instrument_id = instrument_name
            else:
                instrument_id = "gm.drum.standard"
        else:
            if _ID_RE.fullmatch(instrument_name) and (
                instrument_name.startswith("osc.")
                or instrument_name.startswith("gm.")
                or instrument_name.startswith("sfz")
            ):
                instrument_id = instrument_name
            else:
                instrument_id = instrument_for_program(int(info.get("program", 0)))
        notes: list[Note] = []
        for raw_note in sorted(part["notes"], key=lambda item: (item["onset"], item["ordered"])):
            candidate_id = raw_note["id_candidate"]
            if candidate_id:
                note_id = _fresh_id(candidate_id, used_note_ids)
            else:
                note_id = _fresh_id(f"xml-n{raw_note['ordered']}", used_note_ids)
            initial_div = part["initial_divisions"] or resolution
            onset_tick_exact = raw_note["onset"] * initial_div
            source_tick = (
                int(onset_tick_exact.numerator)
                if onset_tick_exact.denominator == 1
                else None
            )
            source_duration_ticks = raw_note["source_duration_ticks"]
            if raw_note["source_divisions"] != initial_div:
                duration_at_initial = raw_note["duration"] * initial_div
                source_duration_ticks = (
                    int(duration_at_initial.numerator)
                    if duration_at_initial.denominator == 1
                    else None
                )
            try:
                note = Note(
                    id=note_id,
                    onset=raw_note["onset"],
                    duration=raw_note["duration"],
                    pitch=raw_note["pitch"],
                    is_rest=raw_note["is_rest"],
                    tie=raw_note["tie"],
                    articulations=raw_note["articulations"],
                    tuplet=raw_note["tuplet"],
                    source_tick=source_tick,
                    source_duration_ticks=source_duration_ticks,
                )
            except Exception as error:  # validation error, report and skip
                state.add(
                    "notation",
                    "note-invalid",
                    f"Skipped invalid imported note: {error}",
                    severity="warning",
                )
                continue
            notes.append(note)
        notes.sort(key=lambda item: (item.onset, item.id))
        try:
            voice = Voice(
                id=voice_id,
                name=str(info.get("name") or voice_id),
                instrument=instrument_id,
                staff=1,
                clef=part["clef"],
                transposition=part["transpose"],
                percussion=percussion,
                drum_kit="standard" if percussion else None,
                notes=tuple(notes),
            )
        except Exception as error:
            state.add(
                "notation",
                "voice-invalid",
                f"Could not build voice for part {part_id}: {error}",
                severity="warning",
            )
            raise
        voices.append(voice)

    # Dynamics (resolve part-local voice IDs).
    dynamics_by_key: dict[tuple, dict] = {}
    for dynamic in raw_dynamics:
        if dynamic["at"] > length:
            state.add(
                "notation",
                "dynamic-outside-score",
                "A dynamic outside the score duration was skipped.",
                severity="warning",
            )
            continue
        shape = dynamic["shape"]
        end = dynamic["end"]
        if shape != "mark":
            if end is None or end <= dynamic["at"]:
                shape, end = "mark", None
            elif end > length:
                end = length
                if end <= dynamic["at"]:
                    shape, end = "mark", None
        dyn_key = (dynamic["at"], dynamic["marking"], dynamic["voice"], shape, end)
        dynamics_by_key.setdefault(dyn_key, dict(dynamic, shape=shape, end=end))
    dynamics: list[Dynamic] = []
    for index, item in enumerate(
        sorted(
            dynamics_by_key.values(),
            key=lambda entry: (entry["at"], entry["voice"] or "", entry["marking"]),
        )
    ):
        try:
            dynamics.append(
                Dynamic(
                    id=f"dyn-{index + 1}",
                    at=item["at"],
                    marking=item["marking"],
                    voice=item["voice"],
                    shape=item["shape"],
                    end=item["end"],
                )
            )
        except Exception as error:
            state.add(
                "expression",
                "dynamic-invalid",
                f"Skipped invalid dynamic: {error}",
                severity="warning",
            )

    # Chords/harmony from first part.
    chords: list[Chord] = []
    harmony_by_position: dict[Fraction, dict] = {}
    for item in raw_harmonies:
        if item["at"] >= length:
            state.add(
                "notation",
                "harmony-outside-score",
                "A harmony after the score end was skipped.",
                severity="warning",
            )
            continue
        harmony_by_position[item["at"]] = item
    ordered_harmonies = sorted(harmony_by_position.items())
    for index, (position, item) in enumerate(ordered_harmonies):
        next_position = (
            ordered_harmonies[index + 1][0]
            if index + 1 < len(ordered_harmonies)
            else length
        )
        duration = min(next_position, length) - position
        if duration <= 0:
            continue
        try:
            chords.append(
                Chord(
                    id=f"chord-{index + 1}",
                    at=position,
                    duration=duration,
                    root=item["root"],
                    quality=item["quality"],
                    bass=item["bass"],
                )
            )
        except Exception as error:
            state.add(
                "notation",
                "harmony-invalid",
                f"Skipped invalid harmony: {error}",
                severity="warning",
            )
    if chords:
        state.add(
            "notation",
            "harmony-durations",
            (
                "Imported harmony durations are inferred from the next harmony or score end; "
                "chord IDs are generated."
            ),
            severity="info",
        )

    # Repeats from first-part barlines.
    repeat_events = [
        barline
        for barline in (parsed_parts[0]["barlines"] if parsed_parts else [])
        if barline["direction"] in ("forward", "backward")
    ]
    repeats: list[Repeat] = []
    pending_repeat_start: Fraction | None = None
    pending_repeat_times = 2
    for event in repeat_events:
        if event["direction"] == "forward":
            pending_repeat_start = event["measure_start"]
            pending_repeat_times = int(event["times"])
        elif event["direction"] == "backward":
            start = pending_repeat_start if pending_repeat_start is not None else Fraction(0)
            end = event["measure_start"] + (event["max_cursor"] or Fraction(0))
            times = int(event["times"]) if event["times"] > 2 else pending_repeat_times
            if end > start:
                candidate = Repeat(
                    id=f"repeat-{len(repeats) + 1}",
                    start=start,
                    end=end,
                    times=max(2, times),
                )
                test = sorted([*repeats, candidate], key=lambda item: (item.start, item.end))
                overlap = any(
                    right.start < left.end for left, right in zip(test, test[1:], strict=False)
                )
                if overlap or candidate.end > length:
                    state.add(
                        "notation",
                        "repeat-invalid",
                        "An overlapping or out-of-range repeat was skipped.",
                        severity="warning",
                    )
                else:
                    repeats.append(candidate)
            pending_repeat_start = None
            pending_repeat_times = 2
    if pending_repeat_start is not None:
        state.add(
            "notation",
            "repeat-unclosed",
            "A forward repeat without a matching backward repeat was skipped.",
            severity="warning",
        )

    # Ensure notes fit the final length after any adjustments.
    max_note_end = max(
        (note.end for voice in voices for note in voice.notes),
        default=Fraction(0),
    )
    if max_note_end > length:
        length = max_note_end
    try:
        score = Score(
            id=score_id,
            title=resolved_title,
            composer=resolved_composer,
            key=key,
            meter=meter,
            tempo=tempo,
            length=length,
            source=ScoreSource(
                kind="musicxml",
                ticks_per_quarter=resolution,
                divisions=resolution,
                reference=reference,
                preserve_ticks=True,
            ),
            chords=tuple(chords),
            voices=tuple(voices),
            dynamics=tuple(dynamics),
            repeats=tuple(sorted(repeats, key=lambda item: (item.start, item.end))),
        )
    except Exception as error:
        raise ValueError(f"Imported MusicXML could not form a valid score: {error}") from error
    performance = Performance(id=performance_id or f"perf-{score_id}", score_id=score_id)

    # Loss report.
    state.add(
        "notation",
        "engraving-layout",
        (
            "MusicXML engraving, fonts, page layout and application display settings are "
            "not represented in the score model."
        ),
        severity="info",
    )
    state.add(
        "expression",
        "performance-realization",
        (
            "MusicXML is notation; note velocities, microtiming, vibrato, bends, pedal and "
            "tuning are not encoded."
        ),
        severity="info",
    )
    state.add(
        "plugin_state",
        "plugin-state",
        (
            "MusicXML does not carry mixer inserts, plugin state, frozen stems or session "
            "manifests."
        ),
        severity="info",
    )
    source_ticks_ok = (
        not divisions_changed
        and all(
            note.source_tick is not None and note.source_duration_ticks is not None
            for voice in voices
            for note in voice.notes
        )
        and any(not note.is_rest for voice in voices for note in voice.notes)
    )
    if not source_ticks_ok and any(
        not note.is_rest for voice in voices for note in voice.notes
    ):
        state.add(
            "timing",
            "source-ticks",
            (
                "Some imported notes use fractional positions at the initial divisions, so "
                "source tick provenance is incomplete."
            ),
            severity="info",
        )
    preserved_features = [
        "note_pitch_spelling",
        "rhythmic_positions",
        "ties",
        "tuplets",
        "articulations",
        "dynamics",
        "harmony",
        "tempo_map",
        "meter_map",
        "key_signature",
        "repeats",
        "transposition",
        "part_instruments",
        "source_divisions",
    ]
    if not source_ticks_ok:
        preserved_features = ["source_divisions"] + preserved_features[:-1]
    report = make_report(
        "musicxml",
        "import",
        resolution=resolution,
        source_resolution=resolution,
        preserved_source_ticks=source_ticks_ok,
        losses=state.losses,
        preserved_features=preserved_features,
        note_count=sum(
            1 for voice in voices for note in voice.notes if not note.is_rest
        ),
        track_count=len(part_elements),
    )
    return score, performance, report


def import_musicxml_file(
    path: str | Path,
    *,
    score_id: str = "musicxml-score",
    title: str = "",
    performance_id: str | None = None,
) -> tuple[Score, Performance, LossReport]:
    target = Path(path)
    return import_musicxml(
        target.read_bytes(),
        score_id=score_id,
        title=title,
        performance_id=performance_id,
        reference=str(target),
    )
