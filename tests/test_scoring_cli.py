"""Tests for the scoring JSON CLI registration and command execution."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

import pytest

from openscissors.scoring import cli as scoring_cli
from openscissors.scoring.clock import MeterMap, TempoEvent, TempoMap
from openscissors.scoring.models import (
    Chord,
    Dynamic,
    KeySignature,
    Note,
    Pitch,
    Score,
    Voice,
)
from openscissors.scoring.performance import generate_performance


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openscissors-cli-test")
    commands = parser.add_subparsers(dest="command", required=True)
    scoring_cli.add_commands(commands)
    return parser


def _run(argv: list[str], *, parser: argparse.ArgumentParser | None = None) -> dict:
    parser = parser or _parser()
    args = parser.parse_args(["scoring", *argv])
    return scoring_cli.execute(None, args)


def _stable(result: dict) -> str:
    return json.dumps(result, sort_keys=True, separators=(",", ":"))


def _fixture_score() -> Score:
    return Score(
        id="cli-fixture",
        title="CLI fixture",
        composer="Test Composer",
        key=KeySignature(tonic=0),
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),)),
        length=Fraction(8),
        chords=(
            Chord(id="c1", at=Fraction(0), duration=4, root=0, quality="maj"),
            Chord(id="c2", at=Fraction(4), duration=4, root=5, quality="maj"),
        ),
        voices=(
            Voice(
                id="piano",
                name="Piano",
                instrument="osc.piano",
                clef="treble",
                notes=(
                    Note(
                        id="n1",
                        onset=Fraction(0),
                        duration=Fraction(1),
                        pitch=Pitch.parse("C4"),
                        velocity=88,
                    ),
                    Note(
                        id="n2",
                        onset=Fraction(1),
                        duration=Fraction(1),
                        pitch=Pitch.parse("E4"),
                        velocity=82,
                    ),
                    Note(
                        id="n3",
                        onset=Fraction(2),
                        duration=Fraction(1),
                        pitch=Pitch.parse("G4"),
                        velocity=86,
                    ),
                    Note(
                        id="n4",
                        onset=Fraction(4),
                        duration=Fraction(2),
                        pitch=Pitch.parse("F4"),
                        velocity=90,
                    ),
                    Note(id="rest1", onset=Fraction(6), duration=Fraction(2), is_rest=True),
                ),
            ),
        ),
        dynamics=(
            Dynamic(id="d1", at=Fraction(0), marking="mf", voice="piano"),
            Dynamic(id="d2", at=Fraction(4), marking="f", voice="piano"),
        ),
    )


def _write_fixtures(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    score = _fixture_score()
    score_path = tmp_path / "score.json"
    score_path.write_text(score.model_dump_json(indent=2), encoding="utf8")
    performance = generate_performance(
        score,
        performance_id="perf-cli",
        seed=3,
        timing=Fraction(1, 50),
        velocity=0.03,
        duration=0.02,
        vibrato_voices=("piano",),
        vibrato_depth_cents=10,
        expression=True,
        pedal=True,
    )
    performance_path = tmp_path / "performance.json"
    performance_path.write_text(performance.model_dump_json(indent=2), encoding="utf8")
    other_path = tmp_path / "other-perf.json"
    other = generate_performance(
        _fixture_score(), performance_id="perf-other", seed=4
    )
    other_path.write_text(other.model_dump_json(indent=2), encoding="utf8")
    helper_score = Score(
        id="cli-helper",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),)),
        length=Fraction(8),
        voices=score.voices,
        chords=score.chords[:1],
    )
    helper_path = tmp_path / "helper-score.json"
    helper_path.write_text(helper_score.model_dump_json(indent=2), encoding="utf8")
    return score_path, performance_path, other_path, helper_path


def test_cli_registration_and_score_clock_spot_sync(tmp_path) -> None:
    parser = _parser()
    top_subparsers = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    scoring_parser = top_subparsers.choices["scoring"]
    scoring_subparsers = next(
        action
        for action in scoring_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    choices = scoring_subparsers.choices
    for command in (
        "score",
        "perform",
        "render-plan",
        "clock",
        "spot",
        "arrange",
        "instruments",
        "render",
        "stems",
        "session",
        "sync",
        "midi",
        "musicxml",
        "audition",
        "worker",
        "one-clock",
        "exercises",
    ):
        assert command in choices

    default_score = _run(["score"])
    assert default_score["command"] == "score"
    assert default_score["score_id"] == "exercise-dry-piano"
    assert default_score["bars"] == 1
    assert default_score["summary"]["bars"] == 1
    assert _stable(default_score) == _stable(_run(["score"]))

    score_path, _, _, _ = _write_fixtures(tmp_path)
    out_path = tmp_path / "out-score.json"
    loaded = _run(
        [
            "score",
            "--score",
            str(score_path),
            "--fps",
            "30",
            "--sample-rate",
            "48000",
            "--output",
            str(out_path),
        ]
    )
    assert loaded["score_id"] == "cli-fixture"
    assert loaded["bars"] == 2
    assert loaded["length"] == "8"
    assert loaded["summary"]["length_seconds"] == "4"
    assert loaded["summary"]["length_samples"] == 192000
    assert out_path.is_file()
    assert Score.model_validate_json(out_path.read_text(encoding="utf8")).id == "cli-fixture"

    one_clock_score = _run(["score", "--one-clock"])
    assert one_clock_score["score_id"] == "one-clock-cue"
    assert one_clock_score["bars"] == 16
    assert one_clock_score["length"] == "64"

    # Clock conversions are exact rational operations in every direction.
    clock_bar = _run(
        [
            "clock",
            "--bpm",
            "120",
            "--meter",
            "4/4",
            "--fps",
            "30",
            "--sample-rate",
            "48000",
            "--bar",
            "2",
        ]
    )
    assert clock_bar["query"]["bar"] == 2
    assert clock_bar["query"]["start_frame"] == 60
    assert clock_bar["query"]["start_sample"] == 96000
    assert clock_bar["query"]["start_seconds"] == "2"
    assert clock_bar["bar"]["start_position"] == "4"
    assert "half-even" in clock_bar["rounding"]["sample"]
    assert "half-even" in clock_bar["rounding"]["frame"]

    clock_position = _run(
        ["clock", "--bpm", "120", "--fps", "30", "--sample-rate", "48000", "--position", "4"]
    )
    assert clock_position["query"]["bar"] == 2
    assert clock_position["point"]["frame"] == 60
    assert clock_position["point"]["sample"] == 96000
    clock_seconds = _run(
        ["clock", "--bpm", "120", "--fps", "30", "--sample-rate", "48000", "--seconds", "2"]
    )
    assert clock_seconds["query"]["position"] == "4"
    assert clock_seconds["query"]["frame"] == 60
    assert clock_seconds["query"]["sample"] == 96000
    clock_frame = _run(
        ["clock", "--bpm", "120", "--fps", "30", "--sample-rate", "48000", "--frame", "60"]
    )
    assert clock_frame["query"]["seconds"] == "2"
    assert clock_frame["query"]["sample"] == 96000
    assert clock_frame["query"]["position"] == "4"
    clock_sample = _run(
        ["clock", "--bpm", "120", "--fps", "30", "--sample-rate", "48000", "--sample", "96000"]
    )
    assert clock_sample["query"]["seconds"] == "2"
    assert clock_sample["query"]["frame"] == 60
    assert clock_sample["query"]["position"] == "4"

    pickup_clock = _run(
        [
            "clock",
            "--meter",
            "7/8",
            "--pickup",
            "1/2",
            "--bpm",
            "120",
            "--fps",
            "30000/1001",
            "--sample-rate",
            "48000",
            "--bar",
            "0",
        ]
    )
    assert pickup_clock["meter"]["pickup"] == "1/2"
    assert pickup_clock["bar"]["bar"] == 0
    assert pickup_clock["bar"]["pickup"] is True
    assert pickup_clock["bar"]["end_position"] == "1/2"
    assert pickup_clock["query"]["start_sample"] == 0

    score_clock = _run(["clock", "--score", str(score_path), "--fps", "30"])
    assert score_clock["summary"]["bars"] == 2
    assert len(score_clock["bars"]) == 2
    assert score_clock["bars"][1]["start_position"] == "4"

    with pytest.raises(ValueError):
        _run(["clock", "--position", "not-a-fraction"])

    one_clock = _run(["clock", "--one-clock", "--audio"])
    evidence = one_clock["one_clock"]
    assert evidence["format"] == "openscissors.scoring.one_clock/1"
    assert evidence["original"]["bar9_frame"] == 480
    assert evidence["original"]["bar9_sample"] == 768000
    assert evidence["original"]["cue_seconds"] == "32"
    assert evidence["cut_move"]["new_hit_sample"] == 787200
    assert evidence["cut_move"]["endpoint_sample"] == 1536000
    assert evidence["sustained_pedal_across_cut"]["held_notes"][0]["note_id"] == "held-across-cut"
    assert evidence["seek_into_reverb_tail"]["tail_samples"] == 96000

    spotted = _run(
        [
            "spot",
            "--bpm",
            "120",
            "--fps",
            "30",
            "--sample-rate",
            "48000",
            "--hit",
            "frame:90:cut",
            "--hit",
            "seconds:3",
            "--hits",
            json.dumps([{"id": "beat-two", "position": "2", "label": "beat"}]),
            "--beat-unit",
            "1/2",
        ]
    )
    assert spotted["command"] == "spot"
    assert spotted["hit_count"] == 3
    assert spotted["hits"][0]["cue_id"] == "hit-90"
    assert spotted["hits"][0]["label"] == "cut"
    assert spotted["hits"][0]["target_frame"] == 90
    assert spotted["hits"][0]["target_sample"] == 144000
    assert spotted["hits"][0]["target_position"] == "6"
    assert len(spotted["hits"][0]["options"]) == 4
    assert {item["kind"] for item in spotted["hits"][0]["options"]} == {
        "exact",
        "previous_downbeat",
        "next_downbeat",
        "nearest_beat",
    }
    assert spotted["hits"][2]["options"][3]["beat_index"] == 4
    with pytest.raises(ValueError):
        _run(["spot", "--bpm", "120"])
    with pytest.raises(ValueError):
        _run(["spot", "--bpm", "120", "--hit", "frame:30", "--beat-unit", "0"])

    compare = _run(["sync", "--mode", "compare"])
    assert compare["command"] == "sync"
    assert compare["mode"] == "compare"
    assert compare["comparison"]
    conflicts = _run(["sync", "--mode", "conflicts"])
    assert conflicts["mode"] == "conflicts"
    assert conflicts["conflicts"]
    sync_one_clock = _run(["sync", "--mode", "one-clock"])
    assert sync_one_clock["one_clock"]["original"]["bar9_frame"] == 480
    mapped = _run(
        [
            "sync",
            "--mode",
            "map",
            "--score",
            str(score_path),
            "--fps",
            "30",
            "--sample-rate",
            "48000",
            "--frame",
            "60",
        ]
    )
    assert mapped["frame"] == 60
    assert mapped["position"] == "4"
    assert mapped["bar"] == 2
    assert mapped["sample"] == 96000
    mapped_bar = _run(["sync", "--mode", "map", "--bar", "9"])
    assert mapped_bar["bar"] == 9
    assert mapped_bar["start_frame"] == 480
    mapped_position = _run(["sync", "--mode", "map", "--position", "4"])
    assert mapped_position["seconds"] == "2"
    assert mapped_position["frame"] == 60


def test_cli_perform_and_arrange_editing_operations(tmp_path) -> None:
    score_path, performance_path, other_path, helper_path = _write_fixtures(tmp_path)
    perf_out = tmp_path / "performed.json"
    performed = _run(
        [
            "perform",
            "--score",
            str(score_path),
            "--seed",
            "9",
            "--performance-id",
            "cli-perf",
            "--timing",
            "1/100",
            "--velocity",
            "0.05",
            "--duration",
            "0.03",
            "--vibrato-voices",
            "piano",
            "--vibrato-depth",
            "8",
            "--articulation-alternates",
            "staccato,legato",
            "--articulation-probability",
            "0.5",
            "--pedal",
            "--swing",
            "0.6",
            "--groove",
            "swing8",
            "--strength",
            "0.7",
            "--quantize",
            "1/4",
            "--quantize-strength",
            "1/2",
            "--bars",
            "1",
            "--voices",
            "piano",
            "--output",
            str(perf_out),
        ]
    )
    assert performed["command"] == "perform"
    assert performed["performance"]["id"] == "cli-perf"
    assert performed["performance"]["score_id"] == "cli-fixture"
    assert performed["summary"]["id"] == "cli-perf"
    assert performed["summary"]["mapped_notes"] == 4
    assert performed["summary"]["pedal_events"] > 0
    assert performed["summary"]["controllers"] > 0
    assert performed["written"] == str(perf_out)
    assert perf_out.is_file()
    assert _stable(performed) == _stable(
        _run(
            [
                "perform",
                "--score",
                str(score_path),
                "--seed",
                "9",
                "--performance-id",
                "cli-perf",
                "--timing",
                "1/100",
                "--velocity",
                "0.05",
                "--duration",
                "0.03",
                "--vibrato-voices",
                "piano",
                "--vibrato-depth",
                "8",
                "--articulation-alternates",
                "staccato,legato",
                "--articulation-probability",
                "0.5",
                "--pedal",
                "--swing",
                "0.6",
                "--groove",
                "swing8",
                "--strength",
                "0.7",
                "--quantize",
                "1/4",
                "--quantize-strength",
                "1/2",
                "--bars",
                "1",
                "--voices",
                "piano",
                "--output",
                str(perf_out),
            ]
        )
    )
    with pytest.raises(ValueError):
        _run(
            [
                "perform",
                "--exercise",
                "dry-piano",
                "--performance",
                str(other_path),
            ]
        )

    # Transpose selected notes and write a new score.
    transposed_out = tmp_path / "transposed.json"
    transposed = _run(
        [
            "arrange",
            "--score",
            str(score_path),
            "--performance",
            str(performance_path),
            "--operation",
            "transpose",
            "--note-ids",
            "n1,n2",
            "--semitones",
            "2",
            "--output",
            str(transposed_out),
            "--performance-output",
            str(tmp_path / "transposed-perf.json"),
        ]
    )
    assert transposed["operation"] == "transpose"
    assert transposed["transposed"] == 2
    notes = {n["id"]: n for n in transposed["score"]["voices"][0]["notes"]}
    assert notes["n1"]["id"] == "n1"
    original = _fixture_score()
    score_after = Score.model_validate(transposed["score"])
    assert score_after.voice("piano").notes[0].pitch.midi == original.voice("piano").notes[0].pitch.midi + 2
    assert score_after.voice("piano").notes[1].pitch.midi == original.voice("piano").notes[1].pitch.midi + 2
    assert score_after.voice("piano").notes[2].pitch.midi == original.voice("piano").notes[2].pitch.midi
    assert transposed["written"] == str(transposed_out)
    assert transposed["performance_written"] == str(tmp_path / "transposed-perf.json")

    base = [
        "arrange",
        "--score",
        str(score_path),
        "--performance",
        str(performance_path),
    ]
    regenerated = _run(base + ["--operation", "regenerate", "--seed", "5", "--bars", "1"])
    assert regenerated["operation"] == "regenerate"
    assert regenerated["performance"]["score_id"] == "cli-fixture"
    assert "performance_summary" in regenerated
    humanized = _run(base + ["--operation", "humanize", "--seed", "5"])
    assert humanized["operation"] == "humanize"
    swung = _run(base + ["--operation", "swing", "--amount", "0.6"])
    assert swung["operation"] == "swing"
    grooved = _run(base + ["--operation", "groove", "--template", "swing8"])
    assert grooved["operation"] == "groove"
    quantized_perf = _run(
        base + ["--operation", "quantize-performance", "--grid", "1/8", "--strength", "1"]
    )
    assert quantized_perf["operation"] == "quantize-performance"
    quantized_score = _run(
        base + ["--operation", "quantize-score", "--grid", "1/8", "--strength", "1/2"]
    )
    assert quantized_score["operation"] == "quantize-score"
    assert "score" in quantized_score
    with pytest.raises(ValueError):
        _run(base + ["--operation", "groove"])
    with pytest.raises(ValueError):
        _run(base + ["--operation", "groove", "--template", "missing"])

    tempo_changed = _run(
        base
        + [
            "--operation",
            "set-tempo",
            "--at",
            "4",
            "--bpm",
            "90",
        ]
    )
    assert tempo_changed["operation"] == "set-tempo"
    assert len(tempo_changed["tempo"]) == 2
    assert tempo_changed["tempo"][1]["bpm"] == "90"
    meter_changed = _run(
        base
        + [
            "--operation",
            "set-meter",
            "--at",
            "4",
            "--numerator",
            "3",
            "--denominator",
            "4",
        ]
    )
    assert meter_changed["meter"]["changes"][1]["numerator"] == 3
    pickup_changed = _run(
        base
        + [
            "--operation",
            "set-pickup",
            "--pickup",
            "1/2",
            "--rewrite",
        ]
    )
    assert pickup_changed["pickup"] == "1/2"
    assert pickup_changed["length"] == "17/2"

    hints_result = _run(base + ["--operation", "hints"])
    assert hints_result["operation"] == "hints"
    assert isinstance(hints_result["hints"], list)
    hint_score = Score(
        id="cli-hints",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),)),
        length=Fraction(16),
        voices=(
            Voice(
                id="flute",
                instrument="osc.flute",
                notes=(
                    Note(
                        id="low",
                        onset=Fraction(0),
                        duration=Fraction(9),
                        pitch=Pitch.parse("C1"),
                    ),
                    Note(
                        id="high",
                        onset=Fraction(10),
                        duration=Fraction(1),
                        pitch=Pitch.parse("C7"),
                    ),
                ),
            ),
        ),
    )
    hint_path = tmp_path / "hints-score.json"
    hint_path.write_text(hint_score.model_dump_json(), encoding="utf8")
    hints_with_issues = _run(
        ["arrange", "--score", str(hint_path), "--operation", "hints"]
    )
    hint_kinds = {item["kind"] for item in hints_with_issues["hints"]}
    assert {"range", "voice-leading", "breath"} <= hint_kinds
    assert any(item["severity"] == "warning" for item in hints_with_issues["hints"])

    motif_path = tmp_path / "motif-score.json"
    captured = _run(
        [
            "arrange",
            "--score",
            str(score_path),
            "--operation",
            "capture-motif",
            "--source-voice",
            "piano",
            "--start",
            "0",
            "--end",
            "3",
            "--motif-id",
            "cli-motif",
            "--motif-name",
            "Fixture motif",
            "--output",
            str(motif_path),
        ]
    )
    assert captured["operation"] == "capture-motif"
    assert captured["motif"]["id"] == "cli-motif"
    assert len(captured["motif"]["notes"]) == 3
    assert motif_path.is_file()
    developed = _run(
        [
            "arrange",
            "--score",
            str(motif_path),
            "--operation",
            "develop-motif",
            "--motif-id",
            "cli-motif",
            "--transforms",
            "transpose,invert,retrograde",
            "--count",
            "3",
            "--target-voice",
            "piano",
            "--candidate",
            "1",
            "--output",
            str(tmp_path / "developed.json"),
        ]
    )
    assert developed["operation"] == "develop-motif"
    assert developed["candidate_count"] == 3
    assert developed["selected"]["id"] == developed["candidates"][1]["id"]
    assert "score" in developed
    assert developed["written"] == str(tmp_path / "developed.json")
    with pytest.raises(ValueError):
        _run(
            [
                "arrange",
                "--score",
                str(motif_path),
                "--operation",
                "develop-motif",
                "--motif-id",
                "missing",
            ]
        )
    auto_developed = _run(
        [
            "arrange",
            "--score",
            str(score_path),
            "--operation",
            "develop-motif",
            "--motif-id",
            "auto-motif",
            "--source-voice",
            "piano",
            "--start",
            "0",
            "--end",
            "3",
            "--count",
            "2",
            "--candidate",
            "0",
        ]
    )
    assert auto_developed["candidate_count"] == 2
    assert len(auto_developed["score"]["voices"]) == 2
    assert any(
        motif["id"] == "auto-motif"
        for motif in auto_developed["score"]["motifs"]
    )


def test_cli_arrange_composition_candidates_and_errors(tmp_path) -> None:
    score_path, performance_path, _, helper_path = _write_fixtures(tmp_path)
    base = [
        "arrange",
        "--score",
        str(score_path),
        "--performance",
        str(performance_path),
    ]
    reharm = _run(
        base
        + [
            "--operation",
            "reharmonize",
            "--chord-ids",
            "c1,c2",
            "--strategies",
            "relative,sus,colored",
            "--count",
            "3",
            "--candidate",
            "1",
            "--output",
            str(tmp_path / "reharm.json"),
        ]
    )
    assert reharm["operation"] == "reharmonize"
    assert reharm["candidate_count"] == 3
    assert len({item["id"] for item in reharm["candidates"]}) == 3
    assert all(item["kind"] == "reharmonization" for item in reharm["candidates"])
    assert reharm["selected"]["id"] == reharm["candidates"][1]["id"]
    assert reharm["score"]["chords"][0]["quality"] != "maj" or reharm["score"]["chords"][1]["quality"] != "maj"
    assert reharm["written"] == str(tmp_path / "reharm.json")

    voiced = _run(
        base
        + [
            "--operation",
            "voice-chords",
            "--styles",
            "close,open,shell",
            "--count",
            "3",
            "--target-voice",
            "voicing",
            "--instrument",
            "osc.piano",
        ]
    )
    assert voiced["operation"] == "voice-chords"
    assert voiced["candidate_count"] == 3
    assert all(item["kind"] == "voicing" for item in voiced["candidates"])
    assert all(len(item["hints"]) > 0 for item in voiced["candidates"])
    with pytest.raises(ValueError):
        _run(
            base
            + [
                "--operation",
                "voice-chords",
                "--styles",
                "close",
                "--count",
                "3",
            ]
        )
    counter = _run(
        base
        + [
            "--operation",
            "counterline",
            "--source-voice",
            "piano",
            "--styles",
            "contrary,thirds,bass",
            "--count",
            "3",
            "--target-voice",
            "cello",
            "--instrument",
            "osc.cello",
        ]
    )
    assert counter["operation"] == "counterline"
    assert counter["candidate_count"] == 3
    assert all(item["kind"] == "counterline" for item in counter["candidates"])
    with pytest.raises(ValueError):
        _run(base + ["--operation", "counterline"])

    orchestrated = _run(
        base
        + [
            "--operation",
            "orchestrate",
            "--strategies",
            "string-quartet,woodwind-double,brass-chorale",
            "--count",
            "3",
            "--candidate",
            "2",
        ]
    )
    assert orchestrated["operation"] == "orchestrate"
    assert orchestrated["candidate_count"] == 3
    assert all(item["kind"] == "orchestration" for item in orchestrated["candidates"])
    assert "score" in orchestrated
    assert len(orchestrated["score"]["voices"]) == 1
    assert orchestrated["score"]["voices"][0]["instrument"] == "osc.horn"
    assert any(
        op["op"] == "assign_instrument" and op["instrument"] == "osc.horn"
        for op in orchestrated["selected"]["operations"]
    )
    doubled = _run(
        base
        + [
            "--operation",
            "orchestrate",
            "--strategies",
            "woodwind-double",
            "--count",
            "1",
            "--candidate",
            "0",
        ]
    )
    assert len(doubled["score"]["voices"]) == 3
    assert {voice["instrument"] for voice in doubled["score"]["voices"]} >= {
        "osc.flute",
        "osc.clarinet",
    }

    ending = _run(
        base
        + [
            "--operation",
            "fit-ending",
            "--target-seconds",
            "3",
            "--strategies",
            "trim,cadence,time-fit",
            "--count",
            "3",
        ]
    )
    assert ending["operation"] == "fit-ending"
    assert ending["candidate_count"] == 3
    assert all(item["kind"] == "ending" for item in ending["candidates"])
    ending_frame = _run(
        base
        + [
            "--operation",
            "fit-ending",
            "--target-frame",
            "90",
            "--fps",
            "30",
            "--strategies",
            "cadence",
        ]
    )
    assert ending_frame["candidate_count"] == 1
    with pytest.raises(ValueError):
        _run(
            base
            + [
                "--operation",
                "reharmonize",
                "--strategies",
                "relative",
                "--count",
                "2",
            ]
        )
    with pytest.raises(ValueError):
        _run(base + ["--operation", "reharmonize", "--chord-ids", "missing"])
    with pytest.raises(ValueError):
        _run(base + ["--operation", "voice-chords", "--candidate", "9"])
    with pytest.raises(ValueError):
        _run(base + ["--operation", "fit-ending", "--target-seconds", "0"])
    helper_hints = _run(
        [
            "arrange",
            "--score",
            str(helper_path),
            "--operation",
            "hints",
        ]
    )
    assert helper_hints["operation"] == "hints"

    # Unknown operations are rejected by argparse choices.
    with pytest.raises(SystemExit):
        _run(["arrange", "--score", str(score_path), "--operation", "unknown"])


def test_cli_instruments_audition_and_missing_soundfont(tmp_path) -> None:
    coverage = _run(["instruments", "--coverage"])
    assert coverage["command"] == "instruments"
    assert coverage["index"]["entries"] == 161
    assert coverage["programs_declared"] == 128
    assert coverage["kits_declared"] == 8
    assert coverage["soundfont_present"] is False
    assert coverage["audio_available"] is False
    assert coverage["missing_dependencies"]
    assert coverage["honest_note"]

    gm_entry = _run(["instruments", "gm.program.0"])
    assert gm_entry["instrument"] == "gm.program.0"
    assert gm_entry["entry"]["engine"] == "soundfont"
    assert gm_entry["permissions"]
    assert gm_entry["preview"]
    assert gm_entry["instructions"]
    assert gm_entry["gm_coverage"]["programs_declared"] == 128

    filtered = _run(["instruments", "--family", "Piano", "--engine", "soundfont"])
    assert len(filtered["entries"]) == 8
    assert all(item["family"] == "Piano" for item in filtered["entries"])
    assert all(item["engine"] == "soundfont" for item in filtered["entries"])
    with pytest.raises(ValueError):
        _run(["instruments", "no.such.instrument"])

    audition_out = tmp_path / "audition.wav"
    auditioned = _run(
        [
            "audition",
            "osc.piano",
            "--articulation",
            "staccato",
            "--sample-rate",
            "8000",
            "--write",
            str(audition_out),
        ]
    )
    assert auditioned["command"] == "audition"
    assert auditioned["instrument"] == "osc.piano"
    assert auditioned["articulation"] == "staccato"
    assert auditioned["audio"]["frames"] > 0
    assert auditioned["audio"]["peak"] > 0
    assert auditioned["audio"]["rms"] > 0
    assert auditioned["metadata"]
    assert auditioned["written"]["path"] == str(audition_out)
    assert audition_out.is_file()
    assert audition_out.read_bytes()[:4] == b"RIFF"
    alternative = _run(
        [
            "audition",
            "--instrument",
            "osc.strings",
            "--sample-rate",
            "8000",
            "--seed",
            "4",
            "--format",
            "flac",
            "--write",
            str(tmp_path / "audition.flac"),
        ]
    )
    assert alternative["instrument"] == "osc.strings"
    assert (tmp_path / "audition.flac").read_bytes()[:4] == b"fLaC"
    gm_audition = _run(
        ["audition", "gm.program.0", "--sample-rate", "8000", "--seed", "1"]
    )
    assert gm_audition["plan"]["instrument"] == "gm.program.0"
    assert gm_audition["plan"]["engine"] == "soundfont"
    assert gm_audition["plan"]["substitute_instrument"] == "osc.piano"
    assert gm_audition["plan"]["playable"] is True
    assert gm_audition["plan"]["substitutions"][0]["substitute"] == "osc.piano"
    assert any(
        item["code"] == "instrument.missing-pack"
        for item in gm_audition["plan"]["diagnostics"]
    )
    with pytest.raises(ValueError):
        _run(["audition"])
    unknown_audition = _run(["audition", "missing.instrument"])
    assert unknown_audition["plan"]["substitute_instrument"] == "osc.piano"
    assert any(
        item["code"] == "instrument.unknown"
        for item in unknown_audition["plan"]["diagnostics"]
    )


def test_cli_render_plan_render_stems_session_worker(tmp_path) -> None:
    plan_path = tmp_path / "plan.json"
    planned = _run(
        [
            "render-plan",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--worker-buffer",
            "128",
            "--output",
            str(plan_path),
        ]
    )
    assert planned["command"] == "render-plan"
    assert planned["summary"]["sample_rate"] == 8000
    assert planned["summary"]["cue_length_samples"] == 16000
    assert planned["summary"]["events"] > 0
    assert planned["summary"]["worker"]["present"] is True
    assert planned["summary"]["worker"]["buffer_size"] == 128
    assert planned["summary"]["worker"]["deterministic"] is True
    assert planned["written"] == str(plan_path)
    assert plan_path.is_file()
    assert _stable(planned) == _stable(
        _run(
            [
                "render-plan",
                "--exercise",
                "dry-piano",
                "--sample-rate",
                "8000",
                "--worker-buffer",
                "128",
                "--output",
                str(plan_path),
            ]
        )
    )

    rendered_wav = tmp_path / "render.wav"
    rendered = _run(
        [
            "render",
            "--plan",
            str(plan_path),
            "--output",
            str(rendered_wav),
        ]
    )
    assert rendered["command"] == "render"
    assert rendered["summary"]["frames"] == 16000
    assert rendered["summary"]["sample_rate"] == 8000
    assert rendered["summary"]["master"]["peak"] > 0
    assert rendered["summary"]["mix"]["reconstruction"]["passed"] is True
    assert rendered["written"]["master"] == str(rendered_wav)
    assert rendered["written"]["bytes"] == rendered_wav.stat().st_size
    assert rendered_wav.read_bytes()[:4] == b"RIFF"
    digest = hashlib.sha256(rendered_wav.read_bytes()).hexdigest()
    assert rendered["written"]["checksum"] == digest
    # Stable timing-stripped CLI JSON and byte-identical audio on repeat.
    second = _run(["render", "--plan", str(plan_path), "--output", str(rendered_wav)])
    assert _stable(rendered) == _stable(second)
    assert hashlib.sha256(rendered_wav.read_bytes()).hexdigest() == digest

    flac_path = tmp_path / "render.flac"
    flac_rendered = _run(
        [
            "render",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--format",
            "flac",
            "--output",
            str(flac_path),
        ]
    )
    assert flac_rendered["command"] == "render"
    assert flac_path.read_bytes()[:4] == b"fLaC"

    out_dir = tmp_path / "delivery"
    delivered = _run(
        [
            "render",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--output-dir",
            str(out_dir),
            "--base-name",
            "cue",
            "--format",
            "wav",
        ]
    )
    assert delivered["written"]["master"] == "cue.wav"
    assert delivered["written"]["manifest"] == "cue.session.json"
    assert delivered["written"]["directory"] == str(out_dir)
    assert delivered["report"]["master_file"] == "cue.wav"
    assert delivered["report"]["reconstruction"]["passed"] is True
    for name in (
        "cue.wav",
        "cue.dry.wav",
        "cue.wet.wav",
        "cue.session.json",
        "cue.mid",
        "cue.musicxml",
    ):
        assert (out_dir / name).is_file(), name
    manifest = json.loads((out_dir / "cue.session.json").read_text(encoding="utf8"))
    assert manifest["format"] == "openscissors.scoring.session_manifest/1"
    assert manifest["score"]["id"] == "exercise-dry-piano"
    assert manifest["render"]["mix"]["reconstruction"]["passed"] is True

    stems_dir = tmp_path / "stems"
    stems = _run(
        [
            "stems",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--output-dir",
            str(stems_dir),
            "--base-name",
            "split",
            "--format",
            "flac",
        ]
    )
    assert stems["command"] == "stems"
    assert stems["written"]["master"] == "split.flac"
    assert stems["stems"]["reconstruction"]["passed"] is True
    assert stems["stems"]["master"]["peak"] > 0
    assert stems["stems"]["dry"]["peak"] > 0
    assert [item["kind"] for item in stems["stems"]["plan_stems"]] == ["master", "dry", "wet"]
    assert (stems_dir / "split.flac").read_bytes()[:4] == b"fLaC"
    assert (stems_dir / "split.dry.flac").is_file()
    assert (stems_dir / "split.wet.flac").is_file()
    assert (stems_dir / "split.session.json").is_file()

    session_dir = tmp_path / "session"
    session = _run(
        [
            "session",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--output-dir",
            str(session_dir),
            "--base-name",
            "manifest-cue",
        ]
    )
    assert session["command"] == "session"
    assert session["session"]["id"]
    assert session["report"]["manifest_file"] == "manifest-cue.session.json"
    verified = _run(["session", "--manifest", str(session_dir / "manifest-cue.session.json")])
    assert verified["all_files_ok"] is True
    assert verified["format"] == "openscissors.scoring.session_manifest/1"
    assert verified["score_id"] == "exercise-dry-piano"
    assert len(verified["stems"]) == 3
    assert len(verified["checks"]) == 3
    # Tampering with a delivered stem is detected.
    (session_dir / "manifest-cue.dry.wav").write_bytes(b"tampered")
    tampered = _run(
        ["session", "--manifest", str(session_dir / "manifest-cue.session.json")]
    )
    assert tampered["all_files_ok"] is False
    bad = next(item for item in tampered["checks"] if item["file"] == "manifest-cue.dry.wav")
    assert bad["exists"] is True
    assert bad["ok"] is False
    assert bad["checksum"] != bad["expected"]

    data_session = _run(
        [
            "session",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--no-worker",
        ]
    )
    assert data_session["session"]["buses"]
    assert data_session["worker"]["present"] is False
    assert data_session["stems"]
    assert data_session["written"] is None

    worker = _run(
        [
            "worker",
            "--exercise",
            "dry-piano",
            "--sample-rate",
            "8000",
            "--start-sample",
            "0",
            "--end-sample",
            "1000",
            "--block-size",
            "256",
        ]
    )
    assert worker["command"] == "worker"
    assert worker["blocks"] >= 4
    assert worker["summary"]["samples_served"] == 1000
    assert worker["first"]["frames"] == 256
    assert worker["first"]["start_sample"] == 0
    assert worker["summary"]["deterministic"] is True
    assert _stable(worker) == _stable(
        _run(
            [
                "worker",
                "--exercise",
                "dry-piano",
                "--sample-rate",
                "8000",
                "--start-sample",
                "0",
                "--end-sample",
                "1000",
                "--block-size",
                "256",
            ]
        )
    )
    with pytest.raises(ValueError):
        _run(
            [
                "worker",
                "--exercise",
                "dry-piano",
                "--sample-rate",
                "8000",
                "--start-sample",
                "500",
                "--end-sample",
                "500",
            ]
        )

    with pytest.raises(ValueError):
        _run(["render"])
    with pytest.raises(ValueError):
        _run(["render-plan"])
    with pytest.raises(ValueError):
        _run(
            [
                "render",
                "--exercise",
                "dry-piano",
                "--sample-rate",
                "8000",
                "--start-sample",
                "1000",
                "--end-sample",
                "100",
            ]
        )
    with pytest.raises(SystemExit):
        _run(["render", "--exercise", "dry-piano", "--format", "mp3"])


def test_cli_midi_musicxml_roundtrip(tmp_path) -> None:
    _write_fixtures(tmp_path)
    midi_path = tmp_path / "export.mid"
    midi_export = _run(
        [
            "midi",
            "--exercise",
            "dry-piano",
            "--ticks-per-quarter",
            "480",
            "--format",
            "1",
            "--output",
            str(midi_path),
        ]
    )
    assert midi_export["command"] == "midi"
    assert midi_export["operation"] == "export"
    assert midi_export["bytes"] == midi_path.stat().st_size
    assert midi_path.read_bytes()[:4] == b"MThd"
    assert midi_export["checksum"] == hashlib.sha256(midi_path.read_bytes()).hexdigest()
    assert midi_export["loss_summary"]["source_format"] == "midi"
    assert midi_export["written"] == str(midi_path)

    score_out = tmp_path / "imported-score.json"
    perf_out = tmp_path / "imported-perf.json"
    midi_import = _run(
        [
            "midi",
            "--import-midi",
            str(midi_path),
            "--score-id",
            "cli-midi",
            "--title",
            "Imported MIDI",
            "--score-output",
            str(score_out),
            "--performance-output",
            str(perf_out),
        ]
    )
    assert midi_import["operation"] == "import"
    assert midi_import["score"]["id"] == "cli-midi"
    assert midi_import["score"]["title"] == "Imported MIDI"
    assert midi_import["performance"]["score_id"] == "cli-midi"
    assert midi_import["loss_summary"]["source_format"] == "midi"
    assert Score.model_validate_json(score_out.read_text(encoding="utf8")).id == "cli-midi"
    assert perf_out.is_file()
    assert midi_import["written"]["score"] == str(score_out)

    encoded = _run(["midi", "--exercise", "drum-pattern", "--format", "0"])
    assert encoded["bytes"] > 0
    assert base64.b64decode(encoded["midi_base64"])[:4] == b"MThd"
    assert "written" not in encoded

    xml_path = tmp_path / "export.musicxml"
    xml_export = _run(
        [
            "musicxml",
            "--score",
            str(tmp_path / "score.json"),
            "--output",
            str(xml_path),
        ]
    )
    assert xml_export["command"] == "musicxml"
    assert xml_export["operation"] == "export"
    assert xml_path.read_bytes().lstrip().startswith(b"<?xml")
    assert ET.fromstring(xml_path.read_text(encoding="utf8")).tag == "score-partwise"
    assert xml_export["checksum"] == hashlib.sha256(xml_path.read_bytes()).hexdigest()
    assert xml_export["loss_summary"]["source_format"] == "musicxml"
    xml_import = _run(
        [
            "musicxml",
            "--import-musicxml",
            str(xml_path),
            "--score-id",
            "cli-xml",
            "--title",
            "Imported XML",
        ]
    )
    assert xml_import["operation"] == "import"
    assert xml_import["score"]["id"] == "cli-xml"
    assert xml_import["performance"]["score_id"] == "cli-xml"
    assert xml_import["score"]["voices"]
    assert xml_import["loss_summary"]["source_format"] == "musicxml"
    assert "musicxml_base64" in _run(["musicxml", "--exercise", "string-phrase"])
    with pytest.raises(ValueError):
        _run(["midi", "--import-midi", str(tmp_path / "missing.mid")])
    with pytest.raises(ValueError):
        _run(["musicxml", "--import-musicxml", str(tmp_path / "missing.xml")])
    with pytest.raises(SystemExit):
        _run(["midi", "--exercise", "dry-piano", "--format", "2"])


def test_cli_one_clock_exercises_and_error_paths(tmp_path) -> None:
    evidence = _run(["one-clock"])
    assert evidence["command"] == "one-clock"
    assert evidence["format"] == "openscissors.scoring.one_clock/1"
    assert evidence["original"]["bar9_frame"] == 480
    assert evidence["original"]["bar9_sample"] == 768000
    assert evidence["cut_move"]["new_hit_sample"] == 787200
    assert evidence["cut_move"]["endpoint_sample"] == 1536000
    comparison = evidence["comparison"]
    assert comparison["tempo_change"]["apply"]["applied"] is True
    assert comparison["tempo_change"]["preserved"]["dynamics_preserved"] is True
    assert comparison["manual_animation_curve_unchanged"] is True
    assert comparison["microphone_timing_unchanged"] is True
    assert comparison["pickup_rewrite"]["strict_apply"]["rejected"] is True
    assert "conflicting anchors" in comparison["pickup_rewrite"]["strict_apply"]["error"]
    assert evidence["conflicting_anchors"]
    assert "audio_structures" not in evidence
    with_audio = _run(["one-clock", "--audio"])
    assert with_audio["audio_structures"] == {
        "pedal_held": 1,
        "reverb_tail_samples": 96000,
    }
    assert _stable(evidence) == _stable(_run(["one-clock"]))
    assert _stable(with_audio) == _stable(_run(["one-clock", "--audio"]))

    catalog = _run(["exercises"])
    assert catalog["command"] == "exercises"
    assert set(catalog["exercises"]) == {
        "dry-piano",
        "string-phrase",
        "drum-pattern",
        "click",
        "loop-bars",
    }
    run_dir = tmp_path / "exercise"
    click = _run(
        [
            "exercises",
            "run",
            "click",
            "--sample-rate",
            "8000",
            "--output-dir",
            str(run_dir),
            "--format",
            "wav",
        ]
    )
    assert click["action"] == "run"
    assert click["result"]["exercise"] == "click"
    assert click["result"]["clicks"] == 4
    assert click["result"]["written"].endswith("click.wav")
    assert (run_dir / "click.wav").read_bytes()[:4] == b"RIFF"
    strings = _run(
        [
            "exercises",
            "run",
            "string-phrase",
            "--sample-rate",
            "8000",
            "--output-dir",
            str(tmp_path / "strings"),
            "--format",
            "flac",
        ]
    )
    assert strings["result"]["title"] == "String phrase"
    assert strings["result"]["frames"] > 0
    assert len(strings["result"]["checksum"]) == 64
    assert (tmp_path / "strings" / "string-phrase.flac").read_bytes()[:4] == b"fLaC"
    with pytest.raises(ValueError):
        _run(["exercises", "run"])
    with pytest.raises(ValueError):
        _run(["exercises", "run", "unknown"])
    with pytest.raises(SystemExit):
        _run(["score", "--exercise", "click"])

    # Input validation and mismatch errors are surfaced as ValueError.
    score_path, performance_path, _, _ = _write_fixtures(tmp_path)
    with pytest.raises(ValueError):
        _run(
            [
                "render",
                "--exercise",
                "dry-piano",
                "--performance",
                str(tmp_path / "other-perf.json"),
                "--sample-rate",
                "8000",
                "--output",
                str(tmp_path / "bad.wav"),
            ]
        )
    with pytest.raises(ValueError):
        _run(["clock", "--meter", "0/4"])
    with pytest.raises(ValueError):
        scoring_cli.execute(None, argparse.Namespace(scoring_action=None))
    with pytest.raises(ValueError):
        scoring_cli.execute(None, argparse.Namespace(scoring_action="missing"))


def test_cli_edit_control_preserves_explicit_controller_zero() -> None:
    parser = _parser()
    args = parser.parse_args(
        [
            "scoring",
            "edit-control",
            "--exercise",
            "dry-piano",
            "--operation",
            "set-expression",
            "--at",
            "1",
            "--value",
            "7.25",
            "--controller",
            "0",
        ]
    )
    assert args.controller == 0
    explicit = scoring_cli.execute(None, args)
    explicit_controllers = explicit["document"]["performance"]["controllers"]
    explicit_added = next(
        item for item in explicit_controllers if float(item["value"]) == 7.25
    )
    assert explicit_added["controller"] == 0

    default = _run(
        [
            "edit-control",
            "--exercise",
            "dry-piano",
            "--operation",
            "set-expression",
            "--at",
            "1",
            "--value",
            "9.75",
        ]
    )
    default_controllers = default["document"]["performance"]["controllers"]
    default_added = next(
        item for item in default_controllers if float(item["value"]) == 9.75
    )
    assert default_added["controller"] == 11
