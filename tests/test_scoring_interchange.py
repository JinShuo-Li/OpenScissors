"""Tests for MIDI and MusicXML interchange, source ticks and loss reports."""

from __future__ import annotations

import json
import struct
from fractions import Fraction

import pytest

from openscissors.scoring.clock import MeterChange, MeterMap, TempoEvent, TempoMap
from openscissors.scoring.midi import (
    export_midi,
    export_midi_file,
    import_midi,
    import_midi_file,
    midi_note_name,
)
from openscissors.scoring.models import (
    Bend,
    Chord,
    ControllerEvent,
    Dynamic,
    KeySignature,
    Motif,
    MotifNote,
    Note,
    NotePerformance,
    PedalEvent,
    Performance,
    Pitch,
    Repeat,
    Score,
    ScoreSource,
    Section,
    Transposition,
    Tuplet,
    Vibrato,
    Voice,
)
from openscissors.scoring.musicxml import (
    export_musicxml,
    export_musicxml_file,
    import_musicxml,
    import_musicxml_file,
)


def _midi_score() -> Score:
    return Score(
        id="midi-src",
        title="MIDI Source",
        key=KeySignature(tonic=2),
        meter=MeterMap(),
        tempo=TempoMap(
            events=(TempoEvent(at=0, bpm=100), TempoEvent(at=4, bpm=90))
        ),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="gm.program.0",
                notes=(
                    Note(
                        id="a1",
                        onset=0,
                        duration=1,
                        pitch=Pitch.parse("C#4"),
                        velocity=90,
                        articulations=("accent",),
                    ),
                    Note(
                        id="a2",
                        onset=1,
                        duration=Fraction(2, 3),
                        pitch=Pitch.parse("E4"),
                        tie="start",
                        tuplet=Tuplet(actual=3, normal=2, group="triplet"),
                    ),
                    Note(id="r1", onset=Fraction(5, 3), duration=Fraction(1, 3), is_rest=True),
                    Note(
                        id="a3",
                        onset=2,
                        duration=1,
                        pitch=Pitch.parse("G#4"),
                        tie="stop",
                        dissonance=True,
                    ),
                    Note(id="a4", onset=4, duration=2, pitch=Pitch.parse("A4"), velocity=70),
                ),
            ),
            Voice(
                id="drums",
                instrument="gm.drum.standard",
                percussion=True,
                drum_kit="standard",
                clef="percussion",
                notes=(
                    Note(
                        id="d1",
                        onset=0,
                        duration=Fraction(1, 4),
                        pitch=Pitch(step="C", octave=2),
                        velocity=100,
                    ),
                    Note(id="d2", onset=1, duration=Fraction(1, 4), pitch=Pitch(step="D", octave=2), velocity=80),
                ),
            ),
            Voice(
                id="violin",
                instrument="gm.program.40",
                notes=(Note(id="v1", onset=4, duration=2, pitch=Pitch.parse("E5")),),
            ),
        ),
    )


def _midi_performance(score: Score) -> Performance:
    return Performance(
        id="midi-perf",
        score_id=score.id,
        notes=(
            NotePerformance(
                note_id="a1",
                timing_offset=Fraction(1, 100),
                velocity=88,
                articulations=("staccato",),
            ),
            NotePerformance(
                note_id="v1",
                vibrato=Vibrato(depth_cents=15, rate_hz=5.5),
            ),
        ),
        controllers=(
            ControllerEvent(id="cc1", at=0, controller=11, value=100),
            ControllerEvent(id="cc2", at=2, controller=7, value=90),
        ),
        pedal=(PedalEvent(id="ped1", at=0, down=True), PedalEvent(id="ped2", at=2, down=False)),
        bends=(
            Bend(id="bend1", at=1, duration=Fraction(1, 2), semitones=1.5, voice="piano"),
        ),
    )


def test_midi_export_import_ticks_expression_and_loss_report(tmp_path) -> None:
    score = _midi_score()
    performance = _midi_performance(score)
    data, report = export_midi(score, performance, ticks_per_quarter=480)
    assert data[:4] == b"MThd" and b"MTrk" in data
    summary = report.summary()
    assert summary["source_format"] == "midi"
    assert summary["direction"] == "export"
    assert summary["resolution"] == 480
    assert summary["lossless"] is False
    assert summary["note_count"] == 7
    assert report.preserved_source_ticks is False
    features = {item.feature for item in report.losses}
    assert {"notation", "tuplets", "ties", "vibrato-and-tuning"} <= features
    assert {"expression", "plugin_state", "instrument"} <= set(report.categories())
    assert "tick-rounding" in features
    assert "tempo_map" in summary["preserved_features"]
    assert "sustain_pedal" in summary["preserved_features"]
    assert "pitch_bend" in summary["preserved_features"]
    json.dumps(summary)

    imported_score, imported_perf, imported_report = import_midi(
        data, score_id="midi-in", title="Imported"
    )
    assert imported_score.id == "midi-in"
    assert imported_score.source.kind == "midi"
    assert imported_score.source.ticks_per_quarter == 480
    assert imported_score.source.preserve_ticks is True
    assert imported_score.key == score.key
    assert imported_score.length == Fraction(8)
    assert imported_score.meter.changes[0].numerator == 4
    assert len(imported_score.tempo.events) == 2
    assert float(imported_score.tempo.events[0].bpm) == 100
    assert abs(float(imported_score.tempo.events[1].bpm) - 90) < 0.01
    assert [voice.id for voice in imported_score.voices] == ["piano", "midi-t3-c10", "violin"]
    assert [voice.id for voice in imported_score.voices if voice.percussion] == ["midi-t3-c10"]
    assert imported_score.voices[1].drum_kit == "standard"
    notes = [note for voice in imported_score.voices for note in voice.notes]
    assert len(notes) == 7
    assert all(note.source_tick is not None for note in notes)
    assert all(note.source_duration_ticks and note.source_duration_ticks > 0 for note in notes)
    piano_notes = list(imported_score.voices[0].notes)
    by_tick = {note.source_tick: note for note in piano_notes}
    # The performed staccato/timing note and the exact triplet are both tick-stable.
    assert by_tick[5].onset == Fraction(5, 480)
    assert by_tick[480].duration == Fraction(2, 3)
    assert by_tick[480].source_duration_ticks == 320
    assert by_tick[480].pitch.midi == 64  # E4 in concert pitch
    assert by_tick[1920].pitch.step == "A"
    assert all(note.articulations == () for note in notes)
    assert all(note.is_rest is False for note in notes)
    # Expression survives as an event stream on the linked performance.
    assert {item.controller for item in imported_perf.controllers} >= {7, 11}
    nonzero_bends = [bend for bend in imported_perf.bends if abs(bend.semitones) > 0.01]
    assert len(nonzero_bends) == 1
    assert nonzero_bends[0].at == Fraction(1)
    assert nonzero_bends[0].voice == "piano"
    assert abs(nonzero_bends[0].semitones - 1.5) < 0.01
    assert any(bend.at == Fraction(3, 2) and bend.semitones == 0 for bend in imported_perf.bends)
    assert any(event.down for event in imported_perf.pedal)
    assert any(not event.down for event in imported_perf.pedal)
    assert imported_perf.score_id == imported_score.id
    assert imported_perf.notes == ()

    imported_summary = imported_report.summary()
    assert imported_summary["direction"] == "import"
    assert imported_summary["preserved_source_ticks"] is True
    assert imported_summary["source_resolution"] == 480
    assert imported_summary["resolution"] == 480
    assert imported_summary["note_count"] == 7
    assert imported_summary["track_count"] == 4
    assert {"notation", "expression", "plugin_state"} <= set(imported_report.categories())
    assert {"source_ticks", "source_resolution", "tempo_map"} <= set(
        imported_summary["preserved_features"]
    )
    # Re-exporting tick-preserving input keeps source ticks and round-trips again.
    data2, report2 = export_midi(imported_score, imported_perf)
    assert report2.preserved_source_ticks is True
    assert report2.preserved_source_ticks is True
    score3, _, report3 = import_midi(data2, score_id="midi-in-2")
    assert report3.preserved_source_ticks is True
    assert sorted(note.source_tick for voice in score3.voices for note in voice.notes) == sorted(
        note.source_tick for note in notes
    )
    assert [voice.instrument for voice in score3.voices] == [
        voice.instrument for voice in imported_score.voices
    ]
    # File helpers and format-0 export.
    midi_path = tmp_path / "cue.mid"
    file_report = export_midi_file(midi_path, imported_score, imported_perf)
    assert midi_path.read_bytes()[:4] == b"MThd"
    assert file_report.source_format == "midi"
    loaded_score, loaded_perf, file_import = import_midi_file(midi_path, score_id="midi-file")
    assert loaded_score.id == "midi-file"
    assert loaded_score.source.reference == str(midi_path)
    assert loaded_perf.score_id == "midi-file"
    assert file_import.source_format == "midi"
    fmt0, _ = export_midi(score, None, ticks_per_quarter=96, midi_format=0)
    fmt0_score, _, fmt0_report = import_midi(fmt0)
    assert fmt0_report.resolution == 96
    assert {note.source_tick % 1 for v in fmt0_score.voices for note in v.notes} == {0}
    with pytest.raises(ValueError):
        export_midi(score, None, midi_format=2)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        export_midi(score, None, ticks_per_quarter=0)
    with pytest.raises(ValueError):
        export_midi(score, Performance(id="wrong", score_id="other"))


def test_midi_import_rejects_malformed_and_reports_skipped_events() -> None:
    with pytest.raises(TypeError):
        import_midi("not bytes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        import_midi(b"not a midi file")
    with pytest.raises(ValueError):
        import_midi(b"MThd" + struct.pack(">IHHH", 6, 1, 1, 480))
    truncated = b"MThd" + struct.pack(">IHHH", 6, 0, 1, 480) + b"MTrk" + struct.pack(">I", 10)
    with pytest.raises(ValueError):
        import_midi(truncated)
    smpte = b"MThd" + struct.pack(">IHHH", 6, 0, 1, 0xE728) + b"MTrk" + struct.pack(">I", 0)
    with pytest.raises(ValueError, match="SMPTE"):
        import_midi(smpte)
    assert midi_note_name(69) == "A4"
    # A hand-built format-0 track with unsupported SysEx/aftertouch still imports
    # and reports each skipped feature instead of silently dropping it.
    payload = b"".join(
        (
            b"\x00\x90\x3c\x40",  # delta 0 note-on C4 vel 64
            b"\x60\xf0\x01\x7f\xf7",  # delta 96 SysEx
            b"\x00\xa0\x3c\x20",  # polyphonic aftertouch
            b"\x60\x80\x3c\x00",  # delta 96 note-off C4
            b"\x00\xff\x2f\x00",  # end of track
        )
    )
    track = b"MTrk" + struct.pack(">I", len(payload)) + payload
    smf = b"MThd" + struct.pack(">IHHH", 6, 0, 1, 480) + track
    score, performance, report = import_midi(smf, score_id="raw-midi")
    assert len([n for v in score.voices for n in v.notes]) == 1
    assert performance.score_id == "raw-midi"
    features = {item.feature for item in report.losses}
    assert {"sysex-and-sequencer-specific", "aftertouch"} <= features
    assert any(item.feature == "sysex-and-sequencer-specific" for item in report.losses)


def _musicxml_score() -> Score:
    meter = MeterMap(
        pickup=Fraction(1),
        changes=(MeterChange(at=0, numerator=4, denominator=4),),
    )
    return Score(
        id="xml-src",
        title="XML Source",
        composer="Test Composer",
        key=KeySignature(tonic=7),
        meter=meter,
        tempo=TempoMap(
            events=(TempoEvent(at=0, bpm=100), TempoEvent(at=5, bpm=90))
        ),
        length=Fraction(9),
        voices=(
            Voice(
                id="flute",
                instrument="gm.program.73",
                notes=(
                    Note(id="pick", onset=0, duration=1, pitch=Pitch.parse("G4")),
                    Note(
                        id="n1",
                        onset=1,
                        duration=1,
                        pitch=Pitch.parse("B4"),
                        articulations=("staccato",),
                    ),
                    Note(
                        id="n2",
                        onset=2,
                        duration=Fraction(2, 3),
                        pitch=Pitch.parse("D5"),
                        tie="start",
                        tuplet=Tuplet(actual=3, normal=2, group="t1"),
                    ),
                    Note(
                        id="n3",
                        onset=Fraction(8, 3),
                        duration=Fraction(1, 3),
                        pitch=Pitch.parse("E5"),
                        articulations=("accent",),
                    ),
                    Note(
                        id="n4",
                        onset=3,
                        duration=1,
                        pitch=Pitch.parse("D5"),
                        tie="stop",
                        dissonance=True,
                    ),
                    Note(
                        id="n5",
                        onset=5,
                        duration=2,
                        pitch=Pitch.parse("C5"),
                        articulations=("tenuto",),
                    ),
                ),
            ),
            Voice(
                id="clarinet",
                instrument="gm.program.71",
                clef="treble",
                transposition=Transposition(semitones=-2),
                notes=(
                    Note(id="c1", onset=1, duration=2, pitch=Pitch.parse("E4")),
                    Note(id="c2", onset=5, duration=2, pitch=Pitch.parse("F#4")),
                ),
            ),
            Voice(
                id="drums",
                instrument="gm.drum.standard",
                percussion=True,
                drum_kit="standard",
                clef="percussion",
                notes=(
                    Note(id="d1", onset=1, duration=Fraction(1, 4), pitch=Pitch(step="F", octave=4)),
                    Note(id="d2", onset=2, duration=Fraction(1, 4), pitch=Pitch(step="C", octave=5)),
                ),
            ),
        ),
        chords=(
            Chord(id="ch1", at=1, duration=2, root=7, quality="maj"),
            Chord(id="ch2", at=5, duration=2, root=0, quality="maj"),
        ),
        dynamics=(
            Dynamic(id="dyn1", at=1, marking="mf"),
            Dynamic(id="dyn2", at=3, marking="pp", shape="crescendo", end=Fraction(9, 2)),
        ),
        sections=(Section(id="sec1", start_bar=1, end_bar=3),),
        motifs=(
            Motif(
                id="mo1",
                name="M",
                notes=(MotifNote(onset=0, duration=1, pitch=Pitch.parse("G4")),),
            ),
        ),
        repeats=(Repeat(id="rep1", start=1, end=5, times=2),),
    )


def _musicxml_performance(score: Score) -> Performance:
    return Performance(
        id="xml-perf",
        score_id=score.id,
        notes=(
            NotePerformance(
                note_id="n1",
                timing_offset=Fraction(1, 50),
                velocity=88,
                vibrato=Vibrato(depth_cents=15, rate_hz=6),
            ),
        ),
        controllers=(ControllerEvent(id="cc1", at=0, controller=11, value=90),),
        pedal=(PedalEvent(id="ped1", at=0, down=True), PedalEvent(id="ped2", at=2, down=False)),
    )


def test_musicxml_roundtrip_pickup_tuplet_transposition_percussion_and_loss(tmp_path) -> None:
    score = _musicxml_score()
    performance = _musicxml_performance(score)
    data, report = export_musicxml(score, performance)
    assert data.startswith(b'<?xml version="1.0" encoding="UTF-8"?>')
    assert b"<score-partwise" in data
    assert b"<work-title>XML Source</work-title>" in data
    assert b"Test Composer" in data
    summary = report.summary()
    assert summary["source_format"] == "musicxml"
    assert summary["direction"] == "export"
    assert summary["lossless"] is False
    assert "performance-data" in {item.feature for item in report.losses}
    assert "sections-and-motifs" in {item.feature for item in report.losses}
    assert "chord-durations" in {item.feature for item in report.losses}
    assert "transposed-spelling" in {item.feature for item in report.losses}
    assert "note_pitch_spelling" in summary["preserved_features"]
    assert "tuplets" in summary["preserved_features"]
    assert "repeats" in summary["preserved_features"]
    assert "transposition" in summary["preserved_features"]
    assert summary["track_count"] == 3
    json.dumps(summary)

    imported, imported_perf, imported_report = import_musicxml(
        data, score_id="xml-in", title="Imported XML"
    )
    assert imported.title == "Imported XML"
    assert imported.key == score.key
    assert imported.meter.pickup == Fraction(1)
    assert imported.meter.changes[0].numerator == 4
    assert imported.length == Fraction(9)
    assert imported.source.kind == "musicxml"
    assert imported.source.preserve_ticks is True
    assert imported.source.divisions == 480
    assert imported.source.ticks_per_quarter == 480
    assert [event.bpm for event in imported.tempo.events] == [Fraction(100), Fraction(90)]
    assert [voice.id for voice in imported.voices] == ["flute", "clarinet", "drums"]
    flute, clarinet, drums = imported.voices
    assert flute.instrument == "gm.program.73"
    assert [note.id for note in flute.notes] == ["pick", "n1", "n2", "n3", "n4", "n5"]
    assert flute.notes[0].onset == 0 and flute.notes[0].duration == 1
    assert flute.notes[1].articulations == ("staccato",)
    assert flute.notes[2].tuplet is not None
    assert flute.notes[2].tuplet.actual == 3 and flute.notes[2].tuplet.normal == 2
    assert flute.notes[2].onset == 2 and flute.notes[2].duration == Fraction(2, 3)
    assert flute.notes[2].tie == "start" and flute.notes[4].tie == "stop"
    assert flute.notes[3].onset == Fraction(8, 3)
    assert flute.notes[3].articulations == ("accent",)
    assert flute.notes[5].articulations == ("tenuto",)
    assert flute.notes[0].source_tick == 0
    assert all(note.source_tick is not None for note in flute.notes)
    assert clarinet.transposition.semitones == -2
    assert clarinet.transposition.octave == 0
    assert clarinet.notes[0].pitch.midi == 64
    assert clarinet.notes[1].pitch.step == "F" and clarinet.notes[1].pitch.alter == 1
    assert drums.percussion is True
    assert drums.drum_kit == "standard"
    assert drums.clef == "percussion"
    assert [note.pitch.midi for note in drums.notes] == [65, 72]
    assert len(imported.chords) == 2
    assert imported.chords[0].root == 7 and imported.chords[0].quality == "maj"
    assert imported.chords[0].at == 1
    assert {dynamic.marking for dynamic in imported.dynamics} == {"mf", "pp"}
    hairpin = next(dynamic for dynamic in imported.dynamics if dynamic.marking == "pp")
    assert hairpin.shape == "crescendo"
    assert hairpin.end == Fraction(9, 2)
    assert imported.sections == ()
    assert imported.motifs == ()
    assert len(imported.repeats) == 1
    assert imported.repeats[0].start == 1 and imported.repeats[0].end == 5
    assert imported.repeats[0].times == 2
    assert imported_perf.score_id == imported.id
    assert imported_perf.notes == ()
    assert imported_perf.controllers == ()
    assert imported_perf.pedal == ()
    imported_summary = imported_report.summary()
    assert imported_summary["preserved_source_ticks"] is True
    assert imported_summary["source_resolution"] == 480
    assert imported_summary["direction"] == "import"
    assert {"notation", "expression", "plugin_state"} <= set(imported_report.categories())
    assert {"harmony-durations", "performance-realization"} <= {
        item.feature for item in imported_report.losses
    }
    assert {"source_divisions", "tuplets", "harmony"} <= set(
        imported_summary["preserved_features"]
    )
    # Ticks survive a second export/import cycle without drift.
    data2, report2 = export_musicxml(imported)
    assert report2.preserved_source_ticks is True
    score3, _, report3 = import_musicxml(data2, score_id="xml-in-2")
    assert report3.preserved_source_ticks is True
    flute3 = next(voice for voice in score3.voices if voice.id == "flute")
    assert [note.source_tick for note in flute3.notes] == [
        note.source_tick for note in flute.notes
    ]
    assert flute3.notes[2].tuplet is not None
    # File helpers.
    xml_path = tmp_path / "score.musicxml"
    file_report = export_musicxml_file(xml_path, imported)
    assert xml_path.read_bytes().startswith(b"<?xml")
    assert file_report.source_format == "musicxml"
    loaded_score, _, loaded_report = import_musicxml_file(xml_path, score_id="xml-file")
    assert loaded_score.id == "xml-file"
    assert loaded_score.source.reference == str(xml_path)
    assert loaded_report.source_format == "musicxml"


def test_musicxml_import_composer_and_invalid_inputs() -> None:
    score = _musicxml_score()
    data, _ = export_musicxml(score, None)
    imported, performance, report = import_musicxml(data, score_id="composer-check")
    assert imported.composer == "Test Composer"
    assert performance.score_id == "composer-check"
    assert report.source_format == "musicxml"
    with pytest.raises(TypeError):
        import_musicxml(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid MusicXML"):
        import_musicxml("<score-partwise>")
    with pytest.raises(ValueError, match="score-partwise"):
        import_musicxml("<score-timewise/>")
    with pytest.raises(ValueError, match="no parts"):
        import_musicxml("<score-partwise version='4.0'><part-list/></score-partwise>")
    with pytest.raises(ValueError):
        export_musicxml(
            score,
            Performance(id="wrong", score_id="different"),
        )


def test_musicxml_unsupported_articulations_and_ramps_report_losses() -> None:
    score = Score(
        id="xml-loss",
        title="Loss",
        meter=MeterMap(),
        tempo=TempoMap(
            events=(
                TempoEvent(
                    at=0,
                    bpm=120,
                    ramp=__import__(
                        "openscissors.scoring.clock", fromlist=["TempoRamp"]
                    ).TempoRamp(end_at=4, end_bpm=60),
                ),
            )
        ),
        length=Fraction(4),
        voices=(
            Voice(
                id="v",
                instrument="gm.program.0",
                notes=(
                    Note(
                        id="n1",
                        onset=0,
                        duration=1,
                        pitch=Pitch.parse("C4"),
                        articulations=("spiccato", "trill"),
                    ),
                    Note(
                        id="n2",
                        onset=1,
                        duration=1,
                        pitch=Pitch.parse("D4"),
                        velocity=40,
                    ),
                    Note(id="r", onset=2, duration=2, is_rest=True),
                ),
            ),
        ),
        source=ScoreSource(kind="original", ticks_per_quarter=480),
    )
    data, report = export_musicxml(score, None)
    features = {item.feature for item in report.losses}
    assert "tempo-ramp" in features
    imported, _, import_report = import_musicxml(data)
    assert len(imported.voices[0].notes) == 3
    # Rests survive roundtrip as rests, while note playback velocity is notation-only.
    assert imported.voices[0].notes[2].is_rest is True
    assert imported.voices[0].notes[1].velocity is None
    assert import_report.source_format == "musicxml"
