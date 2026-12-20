"""MusicXML 4.0 partwise importer."""


import re
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from ..._common import fresh_id as _fresh_id
from ..clock import (
    MeterChange,
    MeterMap,
    TempoEvent,
    TempoMap,
)
from ..instruments import instrument_for_program
from ..loss_report import LossItem, LossReport, make_report
from ..models import (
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
from ._common import (
    _ID_RE,
    _STEP_PC,
    _XML_TO_ARTICULATION,
    _XML_TO_CLEF,
    _XML_TO_QUALITY,
    _child,
    _child_text,
    _children,
    _fifths_for,
    _frac,
    _kebab,
    _key_from_fifths,
    _local,
    _root_pc,
)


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



def _parse_part_list(
    root: ET.Element, state: _ImportState
) -> tuple[dict[str, dict], dict[str, int]]:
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

    return part_info, instrument_unpitched


def _build_meter_map(
    all_raw_meter: list[dict], parsed_parts: list[dict], length: Fraction, state: _ImportState
) -> tuple[MeterMap, Fraction]:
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
    return meter, pickup_value


def _build_tempo_map(all_raw_tempo: list[dict], length: Fraction) -> TempoMap:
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
    return tempo


def _build_imported_dynamics(
    raw_dynamics: list[dict], length: Fraction, state: _ImportState
) -> list[Dynamic]:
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

    return dynamics


def _build_imported_chords(
    raw_harmonies: list[dict], length: Fraction, state: _ImportState
) -> list[Chord]:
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

    return chords


def _build_imported_repeats(
    parsed_parts: list[dict], length: Fraction, state: _ImportState
) -> list[Repeat]:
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

    return repeats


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
    part_info, instrument_unpitched = _parse_part_list(root, state)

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
    meter, pickup_value = _build_meter_map(all_raw_meter, parsed_parts, length, state)
    # Tempo map.
    tempo = _build_tempo_map(all_raw_tempo, length)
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
    dynamics = _build_imported_dynamics(raw_dynamics, length, state)

    # Chords/harmony from first part.
    chords = _build_imported_chords(raw_harmonies, length, state)

    # Repeats from first-part barlines.
    repeats = _build_imported_repeats(parsed_parts, length, state)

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
