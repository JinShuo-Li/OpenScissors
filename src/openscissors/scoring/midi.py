"""Pure-Python Standard MIDI File import/export with explicit loss reports.

Imports preserve source PPQ resolution and exact integer ticks in
``ScoreSource`` and ``Note.source_tick``/``source_duration_ticks``.  Exports
choose the preserved source PPQ unless a caller overrides it.  Notation,
expression and plugin-state data that MIDI cannot carry are declared in a
:class:`LossReport`; nothing is silently dropped.
"""

from __future__ import annotations

import re
import struct
from fractions import Fraction
from pathlib import Path
from typing import Literal

from .clock import TempoEvent, TempoMap
from .instruments import (
    InstrumentIndex,
    build_default_index,
    instrument_for_program,
    map_instruction,
    program_for_instrument,
)
from .loss_report import LossItem, LossReport, make_report
from .models import (
    Bend,
    ControllerEvent,
    KeySignature,
    Note,
    PedalEvent,
    Performance,
    Pitch,
    Score,
    ScoreSource,
    expand_repeats,
)
from .performance import dynamic_velocity

__all__ = [
    "export_midi",
    "export_midi_file",
    "import_midi",
    "import_midi_file",
    "LossItem",
    "LossReport",
    "midi_note_name",
]


def _round_half_up(value: Fraction) -> int:
    floor = value.numerator // value.denominator
    remainder = value - floor
    return floor + 1 if remainder >= Fraction(1, 2) else floor


def _vlq(value: int) -> bytes:
    if value < 0:
        raise ValueError("MIDI variable-length quantities cannot be negative")
    chunks = [value & 0x7F]
    value >>= 7
    while value:
        chunks.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(chunks))


def _read_vlq(data: bytes, position: int) -> tuple[int, int]:
    value = 0
    for _ in range(4):
        if position >= len(data):
            raise ValueError("Truncated MIDI variable-length quantity")
        byte = data[position]
        position += 1
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, position
    raise ValueError("MIDI variable-length quantity exceeds four bytes")


def _meta_event(meta_type: int, payload: bytes) -> bytes:
    return b"\xff" + bytes([meta_type]) + _vlq(len(payload)) + payload


def _decode_text(payload: bytes) -> str:
    for encoding in ("utf8", "latin1"):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    return payload.decode("latin1", errors="replace")


def _signed_byte(value: int) -> int:
    return value - 256 if value >= 128 else value


def _key_from_meta(sf: int, mi: int) -> KeySignature:
    relative_major_tonic = (sf * 7) % 12
    if mi:
        tonic = (relative_major_tonic - 3) % 12
        return KeySignature(tonic=tonic, mode="minor")
    return KeySignature(tonic=relative_major_tonic, mode="major")


_KEY_FIFTHS: dict[int, int] = {
    0: 0,
    7: 1,
    2: 2,
    9: 3,
    4: 4,
    11: 5,
    6: 6,
    5: -1,
    10: -2,
    3: -3,
    8: -4,
    1: -5,
}


def _fifths_for(key: KeySignature) -> int:
    relative_major = key.tonic if key.mode == "major" else (key.tonic + 3) % 12
    return _KEY_FIFTHS[relative_major]


def midi_note_name(midi: int) -> str:
    names = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
    return f"{names[midi % 12]}{midi // 12 - 1}"


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def _fresh_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _parse_track(
    track_bytes: bytes,
    track_index: int,
    ppq: int,
) -> tuple[dict, list[dict]]:
    position = 0
    end = len(track_bytes)
    absolute_tick = 0
    running_status: int | None = None
    pending: dict[tuple[int, int], list[dict]] = {}
    notes: list[dict] = []
    track: dict = {
        "index": track_index,
        "name": "",
        "instrument_name": "",
        "tempos": [],
        "timesigs": [],
        "keysigs": [],
        "controllers": [],
        "programs": [],
        "bends": [],
        "sysex_count": 0,
        "sequencer_specific_count": 0,
        "aftertouch_count": 0,
        "text_count": 0,
        "lyric_count": 0,
        "marker_count": 0,
        "smpte_count": 0,
        "unmatched_notes_off": 0,
        "missing_notes_off": 0,
        "end_tick": 0,
    }
    current_program: dict[int, int] = {}
    while position < end:
        delta, position = _read_vlq(track_bytes, position)
        absolute_tick += delta
        if position >= end:
            raise ValueError("Truncated MIDI track event")
        first = track_bytes[position]
        if first < 0x80:
            if running_status is None:
                raise ValueError("MIDI running status without a prior status byte")
            status = running_status
            data_start = position
        else:
            status = first
            position += 1
            data_start = position
            if status < 0xF0:
                running_status = status
            elif status < 0xF8:
                running_status = None
        if 0x80 <= status <= 0xEF:
            kind = status & 0xF0
            channel = status & 0x0F
            count = 1 if kind in (0xC0, 0xD0) else 2
            if data_start + count > end:
                raise ValueError("Truncated MIDI channel message")
            data1 = track_bytes[data_start]
            data2 = track_bytes[data_start + 1] if count == 2 else 0
            position = data_start + count
            if kind == 0x90 and data2 > 0:
                pending.setdefault((channel, data1), []).append(
                    {
                        "track": track_index,
                        "channel": channel,
                        "pitch": data1,
                        "velocity": data2,
                        "start_tick": absolute_tick,
                        "program": current_program.get(channel, 0),
                    }
                )
            elif kind == 0x80 or (kind == 0x90 and data2 == 0):
                queue = pending.get((channel, data1))
                if queue:
                    started = queue.pop(0)
                    started["end_tick"] = absolute_tick
                    started["duration_ticks"] = max(0, absolute_tick - started["start_tick"])
                    notes.append(started)
                else:
                    track["unmatched_notes_off"] += 1
            elif kind == 0xB0:
                track["controllers"].append(
                    {
                        "track": track_index,
                        "channel": channel,
                        "tick": absolute_tick,
                        "cc": data1,
                        "value": data2,
                    }
                )
            elif kind == 0xC0:
                current_program[channel] = data1
                track["programs"].append(
                    {
                        "track": track_index,
                        "channel": channel,
                        "tick": absolute_tick,
                        "program": data1,
                    }
                )
            elif kind == 0xE0:
                value = (data2 << 7) | data1
                track["bends"].append(
                    {
                        "track": track_index,
                        "channel": channel,
                        "tick": absolute_tick,
                        "value": value,
                    }
                )
            elif kind == 0xA0 or kind == 0xD0:
                track["aftertouch_count"] += 1
        elif status == 0xFF:
            if position >= end:
                raise ValueError("Truncated MIDI meta event")
            meta_type = track_bytes[position]
            position += 1
            length, position = _read_vlq(track_bytes, position)
            payload = track_bytes[position : position + length]
            if len(payload) != length:
                raise ValueError("Truncated MIDI meta payload")
            position += length
            if meta_type == 0x51:
                if length != 3:
                    raise ValueError("Tempo meta event must be three bytes")
                micros = int.from_bytes(payload, "big")
                if micros <= 0:
                    raise ValueError("Tempo meta event must be positive")
                track["tempos"].append({"tick": absolute_tick, "micros": micros})
            elif meta_type == 0x58:
                if length < 2:
                    raise ValueError("Time signature meta event too short")
                numerator = payload[0]
                denominator = 1 << payload[1]
                if numerator <= 0:
                    raise ValueError("Time signature numerator must be positive")
                track["timesigs"].append(
                    {
                        "tick": absolute_tick,
                        "numerator": numerator,
                        "denominator": denominator,
                    }
                )
            elif meta_type == 0x59:
                if length < 2:
                    raise ValueError("Key signature meta event too short")
                track["keysigs"].append(
                    {
                        "tick": absolute_tick,
                        "key": _key_from_meta(_signed_byte(payload[0]), payload[1]),
                    }
                )
            elif meta_type == 0x03:
                track["name"] = _decode_text(payload)
            elif meta_type == 0x04:
                track["instrument_name"] = _decode_text(payload)
            elif meta_type in (0x01, 0x02):
                track["text_count"] += 1
            elif meta_type == 0x05:
                track["lyric_count"] += 1
            elif meta_type in (0x06, 0x07):
                track["marker_count"] += 1
            elif meta_type == 0x7F:
                track["sequencer_specific_count"] += 1
            elif meta_type == 0x54:
                track["smpte_count"] += 1
            elif meta_type == 0x2F:
                # End of track: remaining bytes are padding.
                break
        elif status in (0xF0, 0xF7):
            length, position = _read_vlq(track_bytes, position)
            if position + length > end:
                raise ValueError("Truncated MIDI SysEx event")
            position += length
            track["sysex_count"] += 1
        elif status in (0xF1, 0xF2, 0xF3):
            count = {0xF1: 1, 0xF2: 2, 0xF3: 1}[status]
            if data_start + count > end:
                raise ValueError("Truncated MIDI system common message")
            position = data_start + count
        elif status in (0xF6, 0xF8, 0xF9, 0xFA, 0xFB, 0xFC, 0xFD, 0xFE):
            position = data_start
        else:
            raise ValueError(f"Unsupported MIDI status byte: 0x{status:02x}")
    for queue in pending.values():
        for started in queue:
            started["end_tick"] = max(absolute_tick, started["start_tick"] + 1)
            started["duration_ticks"] = started["end_tick"] - started["start_tick"]
            notes.append(started)
            track["missing_notes_off"] += 1
    track["end_tick"] = absolute_tick
    return track, notes


def import_midi(
    data: bytes,
    *,
    score_id: str = "midi-score",
    title: str = "",
    performance_id: str | None = None,
    reference: str = "",
) -> tuple[Score, Performance, LossReport]:
    """Parse Standard MIDI File bytes into linked Score/Performance records."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("MIDI input must be bytes")
    raw = bytes(data)
    if len(raw) < 14 or raw[:4] != b"MThd":
        raise ValueError("Not a Standard MIDI File: missing MThd header")
    header_length = struct.unpack(">I", raw[4:8])[0]
    if header_length < 6 or 8 + header_length > len(raw):
        raise ValueError("Truncated or invalid MThd header")
    fmt, track_count, division = struct.unpack(">HHH", raw[8:14])
    if fmt not in (0, 1, 2):
        raise ValueError(f"Unsupported MIDI file format: {fmt}")
    if division & 0x8000:
        raise ValueError("SMPTE time division is not supported; use ticks per quarter")
    if division <= 0:
        raise ValueError("MIDI PPQ division must be positive")
    ppq = division
    position = 8 + header_length
    tracks: list[dict] = []
    raw_notes: list[dict] = []
    for index in range(track_count):
        if position + 8 > len(raw):
            raise ValueError("Truncated MIDI file: missing MTrk chunk")
        chunk_id = raw[position : position + 4]
        chunk_length = struct.unpack(">I", raw[position + 4 : position + 8])[0]
        position += 8
        if chunk_id != b"MTrk":
            raise ValueError(f"Expected MTrk chunk, found {chunk_id!r}")
        if position + chunk_length > len(raw):
            raise ValueError("Truncated MIDI track chunk")
        chunk = raw[position : position + chunk_length]
        position += chunk_length
        track, notes = _parse_track(chunk, index, ppq)
        tracks.append(track)
        raw_notes.extend(notes)
    # ------------------------------------------------------------------
    # Meter and tempo maps
    # ------------------------------------------------------------------
    time_points: dict[int, tuple[int, int]] = {}
    for track in tracks:
        for item in track["timesigs"]:
            time_points[item["tick"]] = (item["numerator"], item["denominator"])
    from .clock import MeterChange, MeterMap

    losses: list[LossItem] = []
    meter_changes: list[MeterChange] = []
    if 0 in time_points:
        initial_num, initial_den = time_points[0]
        meter_changes.append(
            MeterChange(at=Fraction(0), numerator=initial_num, denominator=initial_den)
        )
    else:
        meter_changes.append(MeterChange(at=Fraction(0), numerator=4, denominator=4))
    for tick in sorted(time_points):
        if tick == 0:
            continue
        numerator, denominator = time_points[tick]
        candidate = MeterChange(
            at=Fraction(tick, ppq), numerator=numerator, denominator=denominator
        )
        try:
            MeterMap(changes=tuple([*meter_changes, candidate]))
        except ValueError as error:
            losses.append(
                LossItem(
                    category="timing",
                    feature="time-signature-alignment",
                    message=(
                        f"Time signature change at tick {tick} was skipped because it does "
                        f"not align with a bar boundary: {error}"
                    ),
                    severity="warning",
                )
            )
            continue
        meter_changes.append(candidate)
    meter = MeterMap(changes=tuple(meter_changes))

    tempo_points: dict[int, int] = {}
    for track in tracks:
        for item in track["tempos"]:
            tempo_points[item["tick"]] = item["micros"]
    tempo_events: list[TempoEvent] = []
    if 0 not in tempo_points:
        tempo_points[0] = 500_000
    for tick in sorted(tempo_points):
        micros = tempo_points[tick]
        tempo_events.append(
            TempoEvent(
                at=Fraction(tick, ppq),
                bpm=Fraction(60_000_000, micros),
            )
        )
    tempo = TempoMap(events=tuple(tempo_events))

    key_sequence = sorted(
        (
            item
            for track in tracks
            for item in track["keysigs"]
        ),
        key=lambda item: item["tick"],
    )
    key = KeySignature()
    if key_sequence:
        key = next((item["key"] for item in key_sequence if item["tick"] == 0), key_sequence[0]["key"])
        if len({(item["key"].tonic, item["key"].mode) for item in key_sequence}) > 1:
            losses.append(
                LossItem(
                    category="notation",
                    feature="key-signature-changes",
                    message="Only the first MIDI key signature is stored in the score key.",
                    severity="info",
                )
            )

    # ------------------------------------------------------------------
    # Voices and notes
    # ------------------------------------------------------------------
    end_ticks = [0]
    for track in tracks:
        for item in track["controllers"]:
            end_ticks.append(item["tick"])
        for item in track["bends"]:
            end_ticks.append(item["tick"])
    for item in raw_notes:
        end_ticks.append(item.get("end_tick", item["start_tick"]))
    max_tick = max(end_ticks) if end_ticks else 0
    if raw_notes:
        max_end_position = max(Fraction(item["end_tick"], ppq) for item in raw_notes)
        if max_end_position > 0:
            bar = meter.bar_for_position(max_end_position - Fraction(1, 10**9))
            length = meter.bar_start(bar + 1)
        else:
            length = meter.bar_start(2)
    elif max_tick > 0:
        pos = Fraction(max_tick, ppq)
        bar = meter.bar_for_position(max(pos - Fraction(1, 10**9), Fraction(0)))
        length = meter.bar_start(bar + 1 if pos > 0 else 2)
    else:
        length = meter.bar_start(2)
    if length <= 0:
        length = meter.bar_start(2)
    track_by_group: dict[tuple[int, int, int], list[dict]] = {}
    for raw_note in raw_notes:
        channel = raw_note["channel"]
        program = 0 if channel == 9 else int(raw_note["program"])
        key_tuple = (int(raw_note["track"]), channel, program)
        track_by_group.setdefault(key_tuple, []).append(raw_note)
    group_count_by_track_channel: dict[tuple[int, int], int] = {}
    for track_index, channel, _program in track_by_group:
        key_pair = (track_index, channel)
        group_count_by_track_channel[key_pair] = group_count_by_track_channel.get(key_pair, 0) + 1
    channel_voice_map: dict[tuple[int, int], list[str]] = {}
    used_voice_ids: set[str] = set()
    voices = []
    note_counter = 0
    prefer_flats = key.mode == "minor" or _fifths_for(key) < 0
    sorted_groups = sorted(track_by_group)
    for track_index, channel, program in sorted_groups:
        track = tracks[track_index] if track_index < len(tracks) else {"name": ""}
        track_name = str(track.get("name", ""))
        if (
            track_name
            and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", track_name)
            and track_name not in used_voice_ids
            and group_count_by_track_channel.get((track_index, channel), 0) == 1
            and channel != 9
        ):
            voice_id = track_name
            used_voice_ids.add(voice_id)
        else:
            base = f"midi-t{track_index + 1}-c{channel + 1}"
            if group_count_by_track_channel.get((track_index, channel), 0) > 1:
                base = f"{base}-p{program}"
            voice_id = _fresh_id(base, used_voice_ids)
        channel_voice_map.setdefault((track_index, channel), []).append(voice_id)
        voice_notes: list[Note] = []
        group_notes = sorted(
            track_by_group[(track_index, channel, program)],
            key=lambda item: (
                item["start_tick"],
                item["pitch"],
                item.get("end_tick", item["start_tick"]),
                item["velocity"],
            ),
        )
        for raw_note in group_notes:
            note_counter += 1
            start_tick = int(raw_note["start_tick"])
            end_tick = int(raw_note.get("end_tick", start_tick + 1))
            duration_ticks = max(1, end_tick - start_tick)
            pitch = Pitch.from_midi(int(raw_note["pitch"]), prefer_flats=prefer_flats)
            voice_notes.append(
                Note(
                    id=f"midi-n{note_counter}",
                    onset=Fraction(start_tick, ppq),
                    duration=Fraction(duration_ticks, ppq),
                    pitch=pitch,
                    velocity=max(1, min(127, int(raw_note["velocity"]))),
                    source_tick=start_tick,
                    source_duration_ticks=duration_ticks,
                )
            )
        voice_notes.sort(key=lambda item: (item.onset, item.id))
        percussion = channel == 9
        instrument_id = "gm.drum.standard" if percussion else instrument_for_program(program)
        pitches = [item.pitch.midi for item in voice_notes if item.pitch is not None]
        clef: Literal["treble", "bass", "percussion"] = (
            "percussion" if percussion else ("bass" if pitches and sum(pitches) / len(pitches) < 55 else "treble")
        )
        voices.append(
            {
                "id": voice_id,
                "name": track_name or voice_id,
                "instrument": instrument_id,
                "clef": clef,
                "percussion": percussion,
                "drum_kit": "standard" if percussion else None,
                "notes": tuple(voice_notes),
                "program": program,
                "track": track_index,
                "channel": channel,
            }
        )
    # Rebuild Voice records from validated payloads via the model.
    from .models import Voice

    voice_records = tuple(
        Voice(
            id=item["id"],
            name=item["name"],
            instrument=item["instrument"],
            clef=item["clef"],
            percussion=item["percussion"],
            drum_kit=item["drum_kit"],
            notes=item["notes"],
        )
        for item in voices
    )
    score = Score(
        id=score_id,
        title=title,
        key=key,
        meter=meter,
        tempo=tempo,
        length=length,
        source=ScoreSource(
            kind="midi",
            ticks_per_quarter=ppq,
            divisions=None,
            reference=reference,
            preserve_ticks=True,
        ),
        voices=voice_records,
    )

    # ------------------------------------------------------------------
    # Performance controllers, pedals and bends
    # ------------------------------------------------------------------
    def voices_for(track_index: int, channel: int) -> str | None:
        matches = channel_voice_map.get((track_index, channel), [])
        return matches[0] if len(matches) == 1 else None

    controllers: list[ControllerEvent] = []
    pedal_events: list[PedalEvent] = []
    bends: list[Bend] = []
    controller_counter = 0
    pedal_counter = 0
    bend_counter = 0
    rpn_controller_seen = False
    drum_bank_seen = False
    for track in tracks:
        track_index = int(track["index"])
        for item in sorted(track["controllers"], key=lambda entry: entry["tick"]):
            at = Fraction(item["tick"], ppq)
            voice_id = voices_for(track_index, item["channel"])
            cc = int(item["cc"])
            value = int(item["value"])
            if cc in (6, 38, 98, 99, 100, 101):
                rpn_controller_seen = True
            if cc in (0, 32) and item["channel"] == 9:
                drum_bank_seen = True
            if cc == 64:
                pedal_counter += 1
                pedal_events.append(
                    PedalEvent(
                        id=f"midi-pedal-{pedal_counter}",
                        at=at,
                        down=value >= 64,
                        voice=voice_id,
                        manual=True,
                    )
                )
            else:
                controller_counter += 1
                controllers.append(
                    ControllerEvent(
                        id=f"midi-cc-{controller_counter}",
                        at=at,
                        controller=cc,
                        value=float(value),
                        voice=voice_id,
                        manual=True,
                        label=f"midi-cc{cc}",
                    )
                )
    active_bends: dict[tuple[int, int], list[dict]] = {}
    for track in tracks:
        track_index = int(track["index"])
        for item in sorted(track["bends"], key=lambda entry: entry["tick"]):
            active_bends.setdefault((track_index, int(item["channel"])), []).append(item)
    for (track_index, channel), items in sorted(active_bends.items()):
        voice_id = voices_for(track_index, channel)
        for item_index, item in enumerate(items):
            tick = int(item["tick"])
            next_tick = (
                int(items[item_index + 1]["tick"])
                if item_index + 1 < len(items)
                else max(max_tick + 1, tick + 1)
            )
            if next_tick <= tick:
                continue
            semitones = ((int(item["value"]) - 8192) / 8192.0) * 2.0
            bend_counter += 1
            bends.append(
                Bend(
                    id=f"midi-bend-{bend_counter}",
                    at=Fraction(tick, ppq),
                    duration=Fraction(max(1, next_tick - tick), ppq),
                    semitones=round(max(-24.0, min(24.0, semitones)), 6),
                    voice=voice_id,
                    manual=True,
                )
            )
    performance = Performance(
        id=performance_id or f"perf-{score_id}",
        score_id=score_id,
        controllers=tuple(sorted(controllers, key=lambda item: (item.at, item.id))),
        pedal=tuple(sorted(pedal_events, key=lambda item: (item.at, not item.down, item.id))),
        bends=tuple(sorted(bends, key=lambda item: (item.at, item.id))),
    )

    # ------------------------------------------------------------------
    # Loss report
    # ------------------------------------------------------------------
    losses.insert(
        0,
        LossItem(
            category="notation",
            feature="notation-and-spelling",
            message=(
                "MIDI is a performance stream: pitch spelling, rests, ties, tuplets, "
                "clefs, dynamics notation, sections and motifs are not stored."
            ),
            severity="warning",
            preserved=False,
        ),
    )
    losses.append(
        LossItem(
            category="expression",
            feature="expression-resolution",
            message=(
                "MIDI expression is limited to 7-bit velocity/controllers and pitch "
                "bend; microtonal tuning and vibrato metadata are not encoded."
            ),
            severity="info",
            preserved=False,
        )
    )
    losses.append(
        LossItem(
            category="plugin_state",
            feature="plugin-state",
            message=(
                "Standard MIDI files do not carry mixer inserts, synth plugin state or "
                "frozen stem references."
            ),
            severity="info",
            preserved=False,
        )
    )
    sysex_count = sum(int(track["sysex_count"]) for track in tracks)
    seq_count = sum(int(track["sequencer_specific_count"]) for track in tracks)
    if sysex_count or seq_count:
        losses.append(
            LossItem(
                category="plugin_state",
                feature="sysex-and-sequencer-specific",
                message=(
                    f"Skipped {sysex_count} SysEx and {seq_count} sequencer-specific "
                    "payload(s); plugin state is not imported or executed."
                ),
                severity="warning",
                preserved=False,
                detail={"sysex": sysex_count, "sequencer_specific": seq_count},
            )
        )
    aftertouch = sum(int(track["aftertouch_count"]) for track in tracks)
    if aftertouch:
        losses.append(
            LossItem(
                category="expression",
                feature="aftertouch",
                message=f"Skipped {aftertouch} channel/polyphonic aftertouch message(s).",
                severity="warning",
                preserved=False,
                detail={"count": aftertouch},
            )
        )
    text_count = sum(int(track["text_count"]) + int(track["lyric_count"]) + int(track["marker_count"]) for track in tracks)
    if text_count:
        losses.append(
            LossItem(
                category="notation",
                feature="text-and-markers",
                message=(
                    f"MIDI text, lyric and marker events ({text_count}) are not stored "
                    "in the score."
                ),
                severity="info",
                preserved=False,
                detail={"count": text_count},
            )
        )
    unmatched = sum(int(track["unmatched_notes_off"]) for track in tracks)
    missing = sum(int(track["missing_notes_off"]) for track in tracks)
    if unmatched or missing:
        losses.append(
            LossItem(
                category="timing",
                feature="note-pairing",
                message=(
                    f"Note pairing repaired {unmatched} unmatched note-off and {missing} "
                    "missing note-off event(s) at track end."
                ),
                severity="warning",
                preserved=False,
                detail={"unmatched_off": unmatched, "missing_off": missing},
            )
        )
    if bends:
        losses.append(
            LossItem(
                category="expression",
                feature="pitch-bend-range",
                message=(
                    "MIDI pitch bend is imported assuming the default +/-2 semitone "
                    "range; RPN bend-range messages are not applied."
                ),
                severity="info",
                preserved=False,
            )
        )
    if rpn_controller_seen:
        losses.append(
            LossItem(
                category="expression",
                feature="rpn-nrpn",
                message="RPN/NRPN controller messages are preserved only as raw CC events.",
                severity="info",
                preserved=False,
            )
        )
    if drum_bank_seen:
        losses.append(
            LossItem(
                category="instrument",
                feature="drum-bank-selection",
                message=(
                    "Drum bank-select CC0/CC32 values are preserved as controllers but "
                    "the voice uses the standard drum kit identity."
                ),
                severity="info",
                preserved=False,
            )
        )
    for track in tracks:
        if track["timesigs"]:
            denominator = track["timesigs"][0]["denominator"]
            if denominator & (denominator - 1):
                losses.append(
                    LossItem(
                        category="notation",
                        feature="time-signature-denominator",
                        message=f"Time signature denominator {denominator} is not a power of two.",
                        severity="warning",
                        preserved=False,
                    )
                )
    preserved_features = [
        "tempo_map",
        "time_signature",
        "key_signature",
        "note_ticks",
        "note_velocity",
        "program_changes",
        "controllers",
        "sustain_pedal",
        "pitch_bend",
        "source_ticks",
        "source_resolution",
    ]
    report = make_report(
        "midi",
        "import",
        resolution=ppq,
        source_resolution=ppq,
        preserved_source_ticks=True,
        losses=losses,
        preserved_features=preserved_features,
        note_count=len(raw_notes),
        track_count=len(tracks),
    )
    return score, performance, report


def import_midi_file(
    path: str | Path,
    *,
    score_id: str = "midi-score",
    title: str = "",
    performance_id: str | None = None,
) -> tuple[Score, Performance, LossReport]:
    target = Path(path)
    return import_midi(
        target.read_bytes(),
        score_id=score_id,
        title=title,
        performance_id=performance_id,
        reference=str(target),
    )


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


class _ExportLosses:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], LossItem] = {}
        self.counts: dict[str, int] = {}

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
        if key in self._items:
            return
        self._items[key] = LossItem(
            category=category,  # type: ignore[arg-type]
            feature=feature,
            message=message,
            severity=severity,  # type: ignore[arg-type]
            preserved=preserved,
            detail=detail or {},
        )

    def bump(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1

    def items(self) -> list[LossItem]:
        return list(self._items.values())


def _midi_tick(quarter: Fraction, ppq: int, losses: _ExportLosses) -> int:
    exact = quarter * ppq
    rounded = _round_half_up(exact)
    if rounded != exact:
        losses.bump("tick_rounding")
    return max(0, rounded)


def export_midi(
    score: Score,
    performance: Performance | None = None,
    *,
    ticks_per_quarter: int | None = None,
    midi_format: Literal[0, 1] = 1,
    index: InstrumentIndex | None = None,
) -> tuple[bytes, LossReport]:
    """Serialize a score and performance to a Standard MIDI File plus loss report."""
    if midi_format not in (0, 1):
        raise ValueError("Only MIDI formats 0 and 1 are supported for export")
    if performance is None:
        performance = Performance(id=f"perf-{score.id}", score_id=score.id)
    if performance.score_id != score.id:
        raise ValueError("Performance score_id must match the score ID")
    ppq = (
        int(ticks_per_quarter)
        if ticks_per_quarter is not None
        else (
            score.source.ticks_per_quarter
            if score.source.preserve_ticks
            else 480
        )
    )
    if not 1 <= ppq <= 32767:
        raise ValueError("MIDI ticks per quarter must lie in 1..32767")
    idx = index or build_default_index()
    losses = _ExportLosses()
    losses.add(
        "notation",
        "notation",
        (
            "MIDI stores a performance stream: pitch spelling, rests, ties, tuplets, "
            "clefs, dynamics notation, sections and motifs are not encoded."
        ),
        severity="warning",
    )
    losses.add(
        "expression",
        "expression-discretization",
        (
            "Expression curves are quantized to 7-bit velocity/CC events and pitch bend; "
            "microtonal tuning and continuous curves are approximated."
        ),
        severity="info",
    )
    losses.add(
        "plugin_state",
        "plugin-state",
        (
            "MIDI export does not serialize mixer inserts, instrument plugin state, "
            "frozen stems or the session manifest."
        ),
        severity="info",
    )
    if score.repeats:
        losses.add(
            "notation",
            "repeats",
            "Repeats are expanded into linear performance events during MIDI export.",
            severity="info",
            detail={"repeats": len(score.repeats)},
        )
    if any(note.tie != "none" for voice in score.voices for note in voice.notes):
        losses.add(
            "notation",
            "ties",
            "Ties are exported as separate note events rather than tied notation.",
            severity="info",
        )
    if any(note.tuplet is not None for voice in score.voices for note in voice.notes):
        losses.add(
            "notation",
            "tuplets",
            "Tuplet grouping is expressed only by timing, not tuplet notation.",
            severity="info",
        )
    if score.key.tonic != 0 or score.key.mode != "major":
        # Key signature itself is preserved; only spelling nuances are lost.
        pass

    expanded = expand_repeats(score)
    perf_map = performance.note_map()
    source_notes: dict[str, Note] = {
        note.id: note for voice in score.voices for note in voice.notes
    }
    source_voice_by_note: dict[str, str] = {
        note.id: voice.id for voice in score.voices for note in voice.notes
    }

    def base_velocity(voice_id: str, expanded_note) -> int:
        source_note = source_notes.get(expanded_note.source_note_id)
        if expanded_note.velocity is not None:
            return int(expanded_note.velocity)
        if source_note is not None and source_note.velocity is not None:
            return int(source_note.velocity)
        onset = source_note.onset if source_note is not None else expanded_note.onset
        return dynamic_velocity(score, voice_id, onset)

    # Conductor events ---------------------------------------------------
    conductor_events: list[tuple[int, int, bytes]] = []

    def add_meta(
        target: list[tuple[int, int, bytes]],
        tick: int,
        meta_type: int,
        payload: bytes,
        order: int = 0,
    ) -> None:
        target.append((tick, order, _meta_event(meta_type, payload)))

    if midi_format == 1:
        add_meta(conductor_events, 0, 0x03, b"OpenScissors Conductor")
    # Tempo events.
    tempo_points: dict[int, Fraction] = {}
    for event in score.tempo.events:
        tick = _midi_tick(event.at, ppq, losses)
        tempo_points[tick] = event.bpm
        if event.ramp is not None:
            ramp_tick = _midi_tick(event.ramp.end_at, ppq, losses)
            tempo_points[ramp_tick] = event.ramp.end_bpm
            losses.add(
                "timing",
                "tempo-ramp",
                (
                    "Linear tempo ramps are approximated by discrete MIDI tempo events at "
                    "ramp boundaries; intermediate curvature differs."
                ),
                severity="warning",
            )
    if 0 not in tempo_points:
        tempo_points[0] = Fraction(120)
    for tick in sorted(tempo_points):
        bpm = tempo_points[tick]
        if bpm <= 0 or not bpm.denominator or not bpm.numerator:
            raise ValueError("Tempo must be positive")
        micros_exact = Fraction(60_000_000, 1) / bpm
        micros = _round_half_up(micros_exact)
        if micros != micros_exact:
            losses.bump("tempo_rounding")
        if micros > 0xFFFFFF:
            micros = 0xFFFFFF
            losses.add(
                "timing",
                "tempo-range",
                "Very slow tempi are clamped to the MIDI 24-bit microseconds range.",
                severity="warning",
            )
        if micros < 1:
            micros = 1
            losses.add(
                "timing",
                "tempo-range",
                "Very fast tempi are clamped to the MIDI microseconds range.",
                severity="warning",
            )
        add_meta(conductor_events, tick, 0x51, micros.to_bytes(3, "big"), order=1)
    # Time signatures.
    for change in score.meter.changes:
        if change.at > expanded.length:
            continue
        tick = _midi_tick(change.at, ppq, losses)
        if change.denominator <= 0 or change.denominator & (change.denominator - 1):
            raise ValueError("MIDI time signature denominators must be powers of two")
        exponent = change.denominator.bit_length() - 1
        payload = bytes([change.numerator, exponent, 24, 8])
        add_meta(conductor_events, tick, 0x58, payload, order=2)
    # Key signature (first/only score key).
    fifths = _fifths_for(score.key)
    add_meta(
        conductor_events,
        0,
        0x59,
        bytes([fifths & 0xFF, 1 if score.key.mode == "minor" else 0]),
        order=3,
    )

    # Voice tracks -------------------------------------------------------
    voice_tracks: list[tuple[int, list[tuple[int, int, bytes]], int]] = []
    used_channels: set[int] = set()
    channel_cursor = 0
    percussion_voice_count = 0
    articulation_substitutions: set[str] = set()
    vibrato_seen = False
    bend_seen = False
    hairpin_seen = False
    mapped_voice_instruments: list[str] = []
    noninteger_cc_count = 0
    for voice in score.voices:
        percussion = voice.percussion or voice.instrument in ("osc.drums", "osc.percussion")
        if percussion:
            channel = 9
            percussion_voice_count += 1
        else:
            while channel_cursor in used_channels or channel_cursor == 9:
                channel_cursor += 1
            if channel_cursor > 15:
                channel = next((item for item in range(16) if item != 9), 0)
                losses.add(
                    "routing",
                    "midi-channel-limit",
                    "More than 15 melodic voices are mapped onto shared MIDI channels.",
                    severity="warning",
                )
            else:
                channel = channel_cursor
                used_channels.add(channel)
                channel_cursor += 1
        entry = idx.find(voice.instrument)
        if voice.instrument.startswith("gm.program."):
            try:
                program = int(voice.instrument.rsplit(".", 1)[-1])
            except ValueError:
                program = program_for_instrument(voice.instrument, percussion=percussion)
            if not 0 <= program <= 127:
                program = 0
        else:
            program = program_for_instrument(voice.instrument, percussion=percussion)
            mapped_voice_instruments.append(f"{voice.id}:{voice.instrument}->GM{program}")
        events: list[tuple[int, int, bytes]] = []
        add_meta(events, 0, 0x03, voice.id.encode("utf8"), order=0)
        add_meta(events, 0, 0x04, voice.instrument.encode("utf8"), order=0)
        events.append((0, 1, bytes([0xC0 | channel, program & 0x7F])))
        if voice.instrument.startswith("gm.drum."):
            kit = voice.instrument.rsplit(".", 1)[-1]
            # No standard bank-select encoding for custom kit names; report if nonstandard.
            if kit not in ("standard", "room", "power", "electronic", "jazz", "brush", "orchestra", "sfx"):
                losses.add(
                    "instrument",
                    "drum-kit",
                    f"Drum kit {kit} is exported on channel 10 without kit-bank metadata.",
                    severity="info",
                )
        elif percussion:
            losses.add(
                "instrument",
                "drum-patch",
                f"Percussion voice {voice.id} ({voice.instrument}) maps to GM channel 10.",
                severity="info",
            )
        # Performance controllers and score dynamics.
        voice_controllers = [
            item
            for item in performance.controllers
            if item.voice is None or item.voice == voice.id
        ]
        has_perf_expression = any(item.controller == 11 for item in voice_controllers)
        for item in voice_controllers:
            tick = _midi_tick(item.at, ppq, losses)
            value_exact = Fraction(str(item.value))
            value = _round_half_up(value_exact)
            if value != value_exact:
                noninteger_cc_count += 1
            value = max(0, min(127, value))
            events.append(
                (
                    tick,
                    4,
                    bytes([0xB0 | channel, item.controller & 0x7F, value]),
                )
            )
        if not has_perf_expression:
            relevant = sorted(
                (
                    dynamic
                    for dynamic in score.dynamics
                    if dynamic.voice in (None, voice.id)
                ),
                key=lambda item: (item.at, item.id),
            )
            for dynamic in relevant:
                tick = _midi_tick(dynamic.at, ppq, losses)
                value = max(0, min(127, _round_half_up(Fraction(str(dynamic.level * 127)))))
                events.append((tick, 4, bytes([0xB0 | channel, 11, value])))
                if dynamic.shape != "mark" and dynamic.end is not None:
                    hairpin_seen = True
                    target = dynamic.level + (0.18 if dynamic.shape == "crescendo" else -0.18)
                    target_value = max(
                        0, min(127, _round_half_up(Fraction(str(target * 127))))
                    )
                    end_tick = _midi_tick(dynamic.end, ppq, losses)
                    events.append(
                        (end_tick, 4, bytes([0xB0 | channel, 11, target_value]))
                    )
                    losses.add(
                        "expression",
                        "hairpin-approximation",
                        "Dynamic hairpins are approximated by two CC11 endpoints.",
                        severity="info",
                    )
        # Pedal events.
        for item in performance.pedal:
            if item.voice is not None and item.voice != voice.id:
                continue
            tick = _midi_tick(item.at, ppq, losses)
            events.append(
                (
                    tick,
                    4,
                    bytes([0xB0 | channel, 64, 127 if item.down else 0]),
                )
            )
        # Pitch bends.
        for item in performance.bends:
            effective_voice = item.voice
            if effective_voice is None and item.note_id is not None:
                effective_voice = source_voice_by_note.get(item.note_id)
            if effective_voice is not None and effective_voice != voice.id:
                continue
            bend_seen = True
            raw_value = 8192 + (item.semitones / 2.0) * 8191
            value_int = max(0, min(16383, int(round(raw_value))))
            low = value_int & 0x7F
            high = (value_int >> 7) & 0x7F
            tick = _midi_tick(item.at, ppq, losses)
            events.append((tick, 4, bytes([0xE0 | channel, low, high])))
            reset_tick = _midi_tick(item.at + item.duration, ppq, losses)
            events.append((reset_tick, 4, bytes([0xE0 | channel, 0x00, 0x40])))
        if any(
            bend.voice in (None, voice.id) and bend.note_id is None
            for bend in performance.bends
        ):
            pass
        # Notes.
        voice_expanded = [note for note in expanded.notes if note.voice == voice.id]
        for expanded_note in voice_expanded:
            if expanded_note.is_rest or expanded_note.pitch is None:
                continue
            perf = perf_map.get(expanded_note.id) or perf_map.get(expanded_note.source_note_id)
            timing_offset = perf.timing_offset if perf is not None else Fraction(0)
            duration_ratio = perf.duration_ratio if perf is not None else 1.0
            onset_quarters = expanded_note.onset + timing_offset
            if onset_quarters < 0:
                losses.add(
                    "timing",
                    "negative-onset",
                    "Negative performed note onsets were clamped to zero.",
                    severity="warning",
                )
                onset_quarters = Fraction(0)
            articulation_scale_duration = 1.0
            articulation_scale_velocity = 1.0
            articulation_add_velocity = 0.0
            requested = list(expanded_note.articulations)
            if perf is not None:
                requested.extend(perf.articulations)
                if perf.vibrato is not None:
                    vibrato_seen = True
            for instruction in dict.fromkeys(requested):
                if entry is None:
                    articulation_substitutions.add(
                        f"{instruction}@{voice.instrument} (no patch entry)"
                    )
                    continue
                mapped = map_instruction(entry, instruction)
                controls = mapped.get("controls", {})
                if not mapped["available"]:
                    articulation_substitutions.add(
                        f"{instruction}@{voice.instrument}->{mapped['resolved_articulation']}"
                    )
                if isinstance(controls, dict):
                    articulation_scale_duration *= float(controls.get("duration_scale", 1.0))
                    articulation_scale_velocity *= float(controls.get("velocity_scale", 1.0))
                    articulation_add_velocity += float(controls.get("accent", 0.0))
            start_tick = _midi_tick(onset_quarters, ppq, losses)
            duration_quarters = (
                expanded_note.duration
                * Fraction(str(duration_ratio))
                * Fraction(str(articulation_scale_duration))
            )
            duration_ticks = max(1, _midi_tick(duration_quarters, ppq, losses) if duration_quarters > 0 else 1)
            end_tick = start_tick + duration_ticks
            if perf is not None and perf.velocity is not None:
                velocity_base = perf.velocity
            else:
                velocity_base = base_velocity(voice.id, expanded_note)
            velocity_float = (
                velocity_base * articulation_scale_velocity
                + articulation_add_velocity * 24.0
            )
            velocity = max(1, min(127, int(round(velocity_float))))
            midi_pitch = expanded_note.pitch.midi
            events.append(
                (start_tick, 5, bytes([0x90 | channel, midi_pitch, velocity]))
            )
            events.append(
                (end_tick, 3, bytes([0x80 | channel, midi_pitch, 0]))
            )
        if events:
            last_tick = max(tick for tick, _order, _data in events)
        else:
            last_tick = 0
        # End-of-track marker is appended during serialization.
        voice_tracks.append((channel, events, last_tick))

    # Loss items aggregated from export observations.
    if losses.counts.get("tick_rounding"):
        losses.add(
            "timing",
            "tick-rounding",
            (
                f"{losses.counts['tick_rounding']} event time(s) were rounded to the nearest "
                f"integer MIDI tick at {ppq} PPQ."
            ),
            severity="warning",
            detail={"count": losses.counts["tick_rounding"], "ppq": ppq},
        )
    if losses.counts.get("tempo_rounding"):
        losses.add(
            "timing",
            "tempo-rounding",
            (
                f"{losses.counts['tempo_rounding']} tempo value(s) were rounded to integer "
                "microseconds per quarter."
            ),
            severity="info",
        )
    if mapped_voice_instruments:
        losses.add(
            "instrument",
            "instrument-program-mapping",
            (
                "Instrument patches mapped to General MIDI programs; exact original synthesis "
                f"or sample timbre is not embedded: {', '.join(mapped_voice_instruments)}"
            ),
            severity="warning",
            detail={"voices": len(mapped_voice_instruments)},
        )
    if articulation_substitutions:
        losses.add(
            "expression",
            "articulation-substitution",
            (
                "Requested articulations used explicit substitutes: "
                + ", ".join(sorted(articulation_substitutions))
            ),
            severity="warning",
            detail={"count": len(articulation_substitutions)},
        )
    if vibrato_seen or performance.tunings:
        pieces = []
        if vibrato_seen:
            pieces.append("vibrato")
        if performance.tunings:
            pieces.append("tuning tables")
        losses.add(
            "expression",
            "vibrato-and-tuning",
            (
                f"{' and '.join(pieces).capitalize()} are not represented in Standard MIDI "
                "Files; see the scoring session manifest."
            ),
            severity="warning",
        )
    if bend_seen or performance.bends:
        losses.add(
            "expression",
            "pitch-bend-range",
            "Pitch bends are encoded assuming a +/-2 semitone MIDI bend range.",
            severity="info",
        )
    if hairpin_seen:
        losses.add(
            "expression",
            "hairpin-approximation",
            "Dynamic hairpins are approximated by two CC11 endpoints.",
            severity="info",
        )
    if noninteger_cc_count:
        losses.add(
            "expression",
            "cc-resolution",
            f"{noninteger_cc_count} controller value(s) were rounded to 7-bit integers.",
            severity="info",
            detail={"count": noninteger_cc_count},
        )
    if score.source.kind == "midi" and ppq != score.source.ticks_per_quarter:
        losses.add(
            "timing",
            "resolution-changed",
            (
                f"Output PPQ {ppq} differs from preserved source resolution "
                f"{score.source.ticks_per_quarter}."
            ),
            severity="info",
            detail={
                "source_resolution": score.source.ticks_per_quarter,
                "output_resolution": ppq,
            },
        )

    source_ticks_preserved = False
    if (
        score.source.kind == "midi"
        and score.source.preserve_ticks
        and ppq == score.source.ticks_per_quarter
    ):
        all_notes = [note for voice in score.voices for note in voice.notes]
        if all_notes:
            source_ticks_preserved = all(
                note.source_tick is not None
                and note.source_duration_ticks is not None
                and _round_half_up(note.onset * ppq) == note.source_tick
                and _round_half_up(note.duration * ppq) == note.source_duration_ticks
                for note in all_notes
            )

    def serialize_track(events: list[tuple[int, int, bytes]]) -> bytes:
        ordered = sorted(events, key=lambda item: (item[0], item[1], item[2]))
        out = bytearray()
        previous_tick = 0
        for tick, _order, payload in ordered:
            if tick < previous_tick:
                tick = previous_tick
            out.extend(_vlq(tick - previous_tick))
            out.extend(payload)
            previous_tick = tick
        out.extend(_vlq(0))
        out.extend(b"\xff\x2f\x00")
        return bytes(out)

    conductor_with_end = conductor_events
    tracks_payload: list[bytes] = []
    if midi_format == 0:
        combined = list(conductor_events)
        for _channel, events, _last_tick in voice_tracks:
            combined.extend(events)
        tracks_payload.append(serialize_track(combined))
        track_count_out = 1
    else:
        tracks_payload.append(serialize_track(conductor_with_end))
        for _channel, events, _last_tick in voice_tracks:
            tracks_payload.append(serialize_track(events))
        track_count_out = 1 + len(voice_tracks)
    header = b"MThd" + struct.pack(">IHHH", 6, midi_format, track_count_out, ppq)
    body = b"".join(
        b"MTrk" + struct.pack(">I", len(payload)) + payload
        for payload in tracks_payload
    )
    preserved_features = [
        "tempo_map",
        "time_signature",
        "key_signature",
        "note_ticks",
        "note_velocity",
        "program_changes",
        "controllers",
        "sustain_pedal",
        "pitch_bend",
        "source_ticks",
        "source_resolution",
    ]
    if not source_ticks_preserved:
        preserved_features = [item for item in preserved_features if item not in ("source_ticks", "source_resolution")]
        if score.source.kind == "midi" and ppq == score.source.ticks_per_quarter:
            losses.add(
                "timing",
                "source-ticks-edited",
                (
                    "Source MIDI ticks changed or new notes lack source provenance; "
                    "exported ticks follow current musical positions."
                ),
                severity="info",
            )
    report = make_report(
        "midi",
        "export",
        resolution=ppq,
        source_resolution=(
            score.source.ticks_per_quarter if score.source.kind == "midi" else None
        ),
        preserved_source_ticks=source_ticks_preserved,
        losses=losses.items(),
        preserved_features=preserved_features,
        note_count=sum(
            1
            for voice in score.voices
            for note in voice.notes
            if not note.is_rest
        ),
        track_count=track_count_out,
    )
    return header + body, report


def export_midi_file(
    path: str | Path,
    score: Score,
    performance: Performance | None = None,
    *,
    ticks_per_quarter: int | None = None,
    midi_format: Literal[0, 1] = 1,
    index: InstrumentIndex | None = None,
) -> LossReport:
    data, report = export_midi(
        score,
        performance,
        ticks_per_quarter=ticks_per_quarter,
        midi_format=midi_format,
        index=index,
    )
    Path(path).write_bytes(data)
    return report
