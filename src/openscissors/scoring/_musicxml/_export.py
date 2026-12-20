"""MusicXML 4.0 partwise exporter."""


import math
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from ..._common import fresh_id as _fresh_id
from ..._common import round_half_up as _round_half_up
from ..instruments import program_for_instrument
from ..loss_report import LossItem, LossReport, make_report
from ..models import (
    Note,
    Performance,
    Pitch,
    Score,
    Tuplet,
)
from ._common import (
    _ARTICULATION_TO_XML,
    _CLEF_TO_XML,
    _NCNAME_RE,
    _QUALITY_TO_XML,
    _fifths_for,
    _pc_step_alter,
    _tick_exact,
    _type_for,
)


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



def _record_export_losses(
    score: Score, performance: Performance, losses: _ExportLosses
) -> list:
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
    return repeats_to_export


def _assign_part_ids_and_channels(score: Score) -> tuple[list[str], list[int]]:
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

    return part_ids, channels


def _write_part_list(
    root: ET.Element, score: Score, part_ids: list[str], channels: list[int]
) -> dict[str, dict[int, str]]:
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

    return percussion_note_map


def _build_part_elements(
    root: ET.Element,
    score: Score,
    part_ids: list[str],
    percussion_note_map: dict[str, dict[int, str]],
    spans: list[tuple[int, Fraction, Fraction, Fraction]],
    divisions: int,
    prefer_flats: bool,
    sorted_tempo: list[tuple[Fraction, Fraction]],
    measure_index_for_start,
    measure_index_for_end,
    xml_id_used: set[str],
    note_segment_counts: dict[str, int],
    repeats_to_export: list,
    losses: _ExportLosses,
) -> None:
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


def _build_export_report(
    score: Score,
    divisions: int,
    preserved_from_source: bool,
    losses: _ExportLosses,
) -> LossReport:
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
    return report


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
    repeats_to_export = _record_export_losses(score, performance, losses)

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

    part_ids, channels = _assign_part_ids_and_channels(score)
    percussion_note_map = _write_part_list(root, score, part_ids, channels)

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
    _build_part_elements(
        root,
        score,
        part_ids,
        percussion_note_map,
        spans,
        divisions,
        prefer_flats,
        sorted_tempo,
        measure_index_for_start,
        measure_index_for_end,
        xml_id_used,
        note_segment_counts,
        repeats_to_export,
        losses,
    )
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

    report = _build_export_report(score, divisions, preserved_from_source, losses)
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
