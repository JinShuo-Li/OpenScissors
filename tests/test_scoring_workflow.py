"""Tests for R6 scoring workflows: auditions, edit-to-picture, listening, delivery.

Adapter tests use generated self-authored fixtures and small deterministic
protocol-stub executables.  Real FluidSynth/sfizz binary measurements are
recorded separately in docs/SCORING.md because they depend on host binaries.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from openscissors.scoring import cli as scoring_cli
from openscissors.scoring.audition_inventory import (
    classify_auditions,
    measure_audition,
)
from openscissors.scoring.clock import MeterMap, MusicalClock, TempoEvent, TempoMap
from openscissors.scoring.edit_to_picture import (
    apply_hit_refit_choice,
    apply_lock_resolution,
    build_edit_view,
    refit_hit_plan,
    revise_bars_preserving_hand_played,
    score_performance_stem_link,
    set_articulation,
    set_expression_point,
    set_sustain_point,
    set_sustain_span,
    set_velocity,
)
from openscissors.scoring.external_render import _midi_stream
from openscissors.scoring.instruments import (
    InstrumentEnvironment,
    PackManifest,
    Permissions,
    build_default_index,
    scan_local_packs,
    validate_soundfont_file,
)
from openscissors.scoring.listen import (
    SCENARIOS,
    BlindPreferenceBallot,
    deliver_scenario,
    load_ballots,
    preference_protocol_note,
    record_ballot,
    reopen_freeze_package,
    run_scenario,
    summarize_ballots,
)
from openscissors.scoring.midi import import_midi
from openscissors.scoring.models import (
    Note,
    NotePerformance,
    Performance,
    Pitch,
    Repeat,
    Score,
    Voice,
)
from openscissors.scoring.performance import generate_performance
from openscissors.scoring.reflow import Lock
from openscissors.scoring.render import build_render_plan, render_plan_audio
from openscissors.scoring.session import (
    add_hand_played_phrase,
    create_document,
    redo,
    undo,
)
from openscissors.scoring.sf2 import write_original_soundfont


def _cleared() -> Permissions:
    return Permissions(
        engine="cleared",
        sample="cleared",
        preset="cleared",
        demo="cleared",
        rendered_output="cleared",
    )


def _original() -> Permissions:
    return Permissions(
        engine="original",
        sample="original",
        preset="original",
        demo="not_applicable",
        rendered_output="original",
    )


def _write_wav(path: Path, *, sample_rate: int = 8000, frames: int = 800) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray()
    for index in range(frames):
        value = int(12000 * np.sin(2 * np.pi * 330.0 * index / sample_rate))
        data.extend(int(value).to_bytes(2, "little", signed=True) * 2)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(bytes(data))
    return path


def _protocol_stub(path: Path) -> Path:
    """Deterministic fake adapter executable (tests command protocol only)."""
    script = f"""#!{sys.executable}
import math, sys, wave
args = sys.argv[1:]
out = None
rate = 8000
gain = 0.5
for flag in ("-F", "--wav"):
    if flag in args:
        out = args[args.index(flag) + 1]
if "-r" in args:
    rate = int(args[args.index("-r") + 1])
if "--samplerate" in args:
    rate = int(args[args.index("--samplerate") + 1])
for flag in ("-g", "--gain"):
    if flag in args:
        gain = float(args[args.index(flag) + 1])
if not out:
    raise SystemExit(2)
frames = max(1, int(rate * 0.75))
amplitude = abs(gain) if gain else 0.5
data = bytearray()
for index in range(frames):
    sample = int(32767 * 0.5 * amplitude
                 * math.sin(2 * math.pi * 440.0 * index / rate)
                 * math.exp(-3.0 * index / frames))
    data.extend(sample.to_bytes(2, "little", signed=True) * 2)
with wave.open(out, "wb") as handle:
    handle.setnchannels(2)
    handle.setsampwidth(2)
    handle.setframerate(rate)
    handle.writeframes(bytes(data))
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf8")
    path.chmod(0o755)
    return path


def _sf2_env(tmp_path: Path) -> tuple[InstrumentEnvironment, Path]:
    bank = tmp_path / "original.sf2"
    write_original_soundfont(bank)
    fluid = _protocol_stub(tmp_path / "fake-fluidsynth")
    env = InstrumentEnvironment(
        fluid_executable=str(fluid),
        soundfont_path=str(bank),
        soundfont_permissions=_original(),
    )
    return env, bank


def _sfz_fixture(tmp_path: Path) -> tuple[InstrumentEnvironment, object]:
    packs_dir = tmp_path / "local-packs"
    pack_dir = packs_dir / "strings"
    _write_wav(pack_dir / "samples" / "tone.wav", sample_rate=8000, frames=400)
    patch = pack_dir / "patch.sfz"
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(
        "<control>\ndefault_path=samples/\n<group>\n"
        "lokey=48\nhikey=84\n<region>\nsample=tone.wav\n"
        "pitch_keycenter=60\nloop_mode=no_loop\n",
        encoding="utf8",
    )
    manifest = PackManifest(
        id="local-strings",
        name="Local Strings",
        version="1.0",
        kind="sfz",
        engine="sfizz",
        path="strings/patch.sfz",
        instrument_id="local.strings",
        family="strings",
        permissions=_cleared(),
        description="Generated original protocol-test SFZ patch",
    )
    (packs_dir / "local-strings.json").write_text(
        manifest.model_dump_json(), encoding="utf8"
    )
    scanned = scan_local_packs(packs_dir)
    assert scanned.entries
    sfizz = _protocol_stub(tmp_path / "fake-sfizz")
    env = InstrumentEnvironment(
        sfizz_executable=str(sfizz),
        packs=scanned.packs,
        sfz_permissions=_cleared(),
    )
    index = build_default_index(scanned.entries)
    return env, index


def _workflow_score() -> Score:
    return Score(
        id="workflow-score",
        title="Workflow score",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),)),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(id="p1", onset=0, duration=1, pitch=Pitch.parse("C4"), velocity=90),
                    Note(id="p2", onset=1, duration=1, pitch=Pitch.parse("D4"), velocity=88),
                    Note(id="p3", onset=2, duration=1, pitch=Pitch.parse("E4"), velocity=92),
                    Note(id="p4", onset=3, duration=1, pitch=Pitch.parse("F4"), velocity=94),
                    Note(id="p5", onset=4, duration=1, pitch=Pitch.parse("G4"), velocity=90),
                    Note(id="p6", onset=5, duration=1, pitch=Pitch.parse("A4"), velocity=88),
                ),
            ),
            Voice(
                id="keys",
                instrument="gm.program.0",
                notes=(
                    Note(id="k1", onset=4, duration=2, pitch=Pitch.parse("C3"), velocity=80),
                    Note(id="k2", onset=6, duration=2, pitch=Pitch.parse("G3"), velocity=78),
                ),
            ),
        ),
    )


def _workflow_document():
    score = _workflow_score()
    performance = generate_performance(score, seed=3, timing=0.01, velocity=0.04)
    performance = add_hand_played_phrase(
        performance,
        phrase_id="hand-1",
        voice="piano",
        start=Fraction(0),
        end=Fraction(4),
        label="Hand-played opening",
    )
    document = create_document(score, performance)
    document = set_velocity(document, "p1", 111)
    document = set_articulation(document, "p1", "accent")
    document = set_expression_point(
        document, at=Fraction(1), value=90.0, voice="piano"
    )
    document = set_sustain_span(
        document, voice="piano", start=Fraction(0), end=Fraction(2)
    )
    return document


def test_sf2_fixture_and_audition_classification_with_adapter_protocol(tmp_path) -> None:
    bank = tmp_path / "audition.sf2"
    info = write_original_soundfont(bank)
    assert bank.read_bytes()[:4] == b"RIFF"
    assert bank.read_bytes()[8:12] == b"sfbk"
    assert info.bytes == bank.stat().st_size and info.bytes > 10000
    assert len(info.checksum) == 64
    assert [item.program for item in info.presets] == [0, 40, 46, 48]
    assert "original" in info.license
    assert validate_soundfont_file(bank)[0] is True
    second = write_original_soundfont(tmp_path / "audition2.sf2")
    assert second.checksum == info.checksum
    with pytest.raises(ValueError, match="unique"):
        write_original_soundfont(
            tmp_path / "duplicate.sf2",
            presets=(info.presets[0], info.presets[0]),
        )
    with pytest.raises(ValueError, match="sample rate"):
        write_original_soundfont(tmp_path / "bad.sf2", sample_rate=100)

    default = classify_auditions()
    assert len(default.factory) == 4
    assert len(default.installed) == 0
    assert len(default.missing) == 4
    assert len(default.substitutes) == 4
    assert {item.requested for item in default.factory} == {
        "osc.piano",
        "osc.harp",
        "osc.violin",
        "osc.strings",
    }
    assert default.environment_available["fluidsynth-executable"] is False
    assert default.environment_available["soundfont-cleared"] is False
    for candidate in default.substitutes:
        assert candidate.playable is True
        assert candidate.fallback_differences
        assert any(
            item.startswith("missing:") for item in candidate.fallback_differences
        )
    assert any(item.requested == "gm.program.40" for item in default.missing)
    unknown = classify_auditions(["does.not.exist"])
    assert len(unknown.missing) == 1 and len(unknown.substitutes) == 1
    assert unknown.substitutes[0].instrument == "osc.piano"
    assert any(item.code == "instrument.unknown" for item in unknown.diagnostics)
    with pytest.raises(ValueError, match="Duplicate"):
        classify_auditions(["osc.piano", "osc.piano"])

    env, _bank = _sf2_env(tmp_path)
    inventory = classify_auditions(
        ["osc.piano", "osc.harp", "osc.violin", "osc.strings", "gm.program.0", "gm.program.40", "gm.program.46", "gm.program.48"],
        environment=env,
        measure=True,
    )
    assert len(inventory.factory) == 4
    assert len(inventory.installed) == 4
    assert inventory.missing == () and inventory.substitutes == ()
    assert inventory.measured is True
    for candidate in inventory.installed:
        assert candidate.playable is True
        assert candidate.bank_hash == info.checksum
        assert candidate.bank_bytes == info.bytes
        assert candidate.adapter == "fluidsynth"
        assert "original" in candidate.license
        assert candidate.load_time_ms is not None and candidate.load_time_ms >= 0
        assert candidate.estimated_memory_bytes > 0
        assert candidate.voices >= 1
    measurement = measure_audition(
        "gm.program.0", sample_rate=8000, environment=env
    )
    assert measurement.category == "installed"
    assert measurement.external_engine is True
    assert measurement.original_synthesis is False
    assert measurement.adapter == "fluidsynth"
    assert measurement.bank_hash == info.checksum
    assert measurement.frames == 6000 and measurement.peak > 0
    assert len(measurement.checksum) == 64
    assert measurement.load_time_ms is not None and measurement.load_time_ms >= 0
    # Bank path without cleared permissions or without executable is missing, not installed.
    permission_blocked = classify_auditions(
        ["gm.program.0"],
        environment=InstrumentEnvironment(
            fluid_executable=env.fluid_executable,
            soundfont_path=env.soundfont_path,
        ),
    )
    assert len(permission_blocked.installed) == 0
    assert len(permission_blocked.missing) == 1
    assert "dependency-review" in permission_blocked.missing[0].missing_dependencies

    # External SoundFont rendering of a plan voice uses the adapter and reports load time.
    score = Score(
        id="external-sf2",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),)),
        length=Fraction(1),
        voices=(
            Voice(
                id="piano",
                instrument="gm.program.0",
                notes=(Note(id="n1", onset=0, duration=Fraction(1, 2), pitch=Pitch.parse("C4")),),
            ),
        ),
    )
    plan = build_render_plan(
        score, sample_rate=8000, environment=env, include_worker=False
    )
    assert plan.instruments[0].source == "engine"
    assert plan.instruments[0].bank == 0 and plan.instruments[0].program == 0
    rendered = render_plan_audio(plan, environment=env, seed=1)
    assert rendered.stats["external_voices"]
    assert rendered.stats["external_voices"]["piano"]["adapter"] == "fluidsynth"
    assert rendered.stats["external_voices"]["piano"]["notes_rendered"] == 1
    assert rendered.stats["external_load_ms"] >= 0
    assert float(np.max(np.abs(rendered.master))) > 0
    assert not any(
        item.code in ("instrument.external-render-failed", "instrument.external-render-unavailable")
        for item in rendered.diagnostics
    )

    # SFZ/sfizz protocol stub follows the same explicit installed path.
    sfz_env, sfz_index = _sfz_fixture(tmp_path)
    sfz_inventory = classify_auditions(
        ["local.strings"], index=sfz_index, environment=sfz_env
    )
    assert len(sfz_inventory.installed) == 1
    sfz_candidate = sfz_inventory.installed[0]
    assert sfz_candidate.engine == "sfizz"
    assert sfz_candidate.adapter == "sfizz"
    assert sfz_candidate.bank_hash is not None
    sfz_measurement = measure_audition(
        "local.strings", sample_rate=8000, index=sfz_index, environment=sfz_env
    )
    assert sfz_measurement.adapter == "sfizz"
    assert sfz_measurement.external_engine is True
    assert sfz_measurement.frames == 6000 and sfz_measurement.peak > 0
    assert sfz_measurement.load_time_ms is not None and sfz_measurement.load_time_ms >= 0


def test_edit_view_controls_revision_preservation_and_hit_refit() -> None:
    document = _workflow_document()
    view = build_edit_view(
        document.score, document.performance, bars=(1, 2), fps=30, sample_rate=8000
    )
    assert view.model_validate_json(view.model_dump_json()) == view
    assert view.bars == (1, 2)
    assert view.meter_lane[0].numerator == 4 and view.meter_lane[1].bar == 2
    assert view.tempo_lane[0].bpm == 120 and view.tempo_lane[0].frame == 0
    assert len(view.piano_roll) == 8 and len(view.notation) == 8
    assert len(view.velocity_lane) == 8 and len(view.articulation_lane) == 8
    assert len(view.sustain_lane) == 2 and any(
        item.source == "controller" and item.value == 90.0
        for item in view.expression_lane
    )
    p1 = next(item for item in view.piano_roll if item.note_id == "p1")
    assert p1.velocity == 90 and p1.effective_velocity == 111
    assert p1.manual_velocity is True
    assert p1.resolved_articulation == "accent"
    assert p1.start_frame == 0 and p1.start_sample == 0
    notation_p1 = next(item for item in view.notation if item.note_id == "p1")
    assert notation_p1.step == "C" and notation_p1.octave == 4
    assert notation_p1.duration_name == "quarter" and notation_p1.bar == 1
    assert view.links.score_id == document.score.id
    assert view.links.performance_id == document.performance.id
    assert view.links.voices[0].bus == "track-piano"
    assert "stem-master" in view.links.voices[0].stem_ids
    linked_plan = build_render_plan(
        document.score,
        document.performance,
        plan_id="plan-workflow-score",
        fps=30,
        sample_rate=8000,
        include_worker=False,
    )
    assert view.links.plan_id == linked_plan.id
    with pytest.raises(ValueError, match="stale"):
        set_velocity_doc = set_velocity(document, "p2", 70)
        score_performance_stem_link(
            set_velocity_doc.score, set_velocity_doc.performance, linked_plan
        )
    # Undo/redo round-trips performance controls and JSON stays strict.
    before_velocity = document.performance.note_map()["p1"].velocity
    changed = set_velocity(document, "p1", 100)
    assert changed.revision == document.revision + 1
    assert undo(changed).performance.note_map()["p1"].velocity == before_velocity
    assert redo(undo(changed)).performance.note_map()["p1"].velocity == 100
    cleared = set_articulation(changed, "p1", None)
    assert "p1" not in {
        item.note_id
        for item in cleared.performance.notes
        if item.articulations
    }
    expression = set_expression_point(
        changed, at=Fraction(1), value=72.0, voice="piano", event_id="expr-custom"
    )
    assert any(
        item.id == "expr-custom" and item.value == 72.0
        for item in expression.performance.controllers
    )
    expression_updated = set_expression_point(
        expression, at=Fraction(1), value=50.0, voice="piano", event_id="expr-custom"
    )
    assert next(
        item for item in expression_updated.performance.controllers if item.id == "expr-custom"
    ).value == 50.0
    # Updates match by controller/voice/position when event_id is omitted.
    replaced = set_expression_point(expression, at=Fraction(1), value=44.0, voice="piano")
    custom = [item for item in replaced.performance.controllers if item.id == "expr-custom"]
    assert len(custom) == 1 and custom[0].value == 44.0
    single_pedal = set_sustain_point(
        changed, at=Fraction(3), down=True, voice="piano", event_id="pedal-test"
    )
    assert any(item.id == "pedal-test" and item.down for item in single_pedal.performance.pedal)
    span = set_sustain_span(changed, voice="piano", start=Fraction(0), end=Fraction(3))
    span_events = [item for item in span.performance.pedal if item.voice == "piano"]
    assert len(span_events) == 2
    assert span_events[0].at == Fraction(0) and span_events[0].down is True
    assert span_events[1].at == Fraction(3) and span_events[1].down is False
    with pytest.raises(ValueError):
        set_velocity(changed, "p1", 0)
    with pytest.raises(ValueError):
        set_expression_point(changed, at=Fraction(-1), value=50.0)
    with pytest.raises(ValueError):
        set_sustain_span(changed, voice="piano", start=Fraction(2), end=Fraction(1))

    # Revise two bars while preserving the hand-played phrase exactly.
    revision = revise_bars_preserving_hand_played(
        document,
        bars=(1, 2),
        transpose_semitones=2,
        seed=17,
        fps=30,
        sample_rate=8000,
    )
    assert revision.model_validate_json(revision.model_dump_json()) == revision
    assert revision.bars == (1, 2)
    assert set(revision.transposed_note_ids) == {"p5", "p6", "k1", "k2"}
    assert revision.preserved_phrases[0].phrase_id == "hand-1"
    assert revision.preserved_phrases[0].score_unchanged is True
    assert revision.preserved_phrases[0].performance_unchanged is True
    assert revision.preserved_phrases[0].note_ids == ("p1", "p2", "p3", "p4")
    assert revision.document.score.note("p1")[1].pitch.midi == 60
    assert revision.document.score.note("p5")[1].pitch.midi == 69
    assert revision.document.performance.note_map()["p1"] == document.performance.note_map()["p1"]
    assert revision.document.performance.note_map()["p1"].velocity == 111
    assert revision.document.performance.note_map()["p1"].articulations == ("accent",)
    assert revision.links.plan_id.startswith(f"plan-{document.score.id}-r")
    assert revision.document.revision > document.revision

    # Refit a hit with a deliberate ending lock conflict.
    locks = (
        Lock(id="ending-pic", object="ending", kind="picture_time", frame=100),
        Lock(id="ending-mus", object="ending", kind="musical_position", position=Fraction(8)),
    )
    plan = refit_hit_plan(
        revision.document.score,
        revision.document.performance,
        hit_frame=45,
        ending_frame=120,
        note_id="k1",
        locks=locks,
        fps=30,
        sample_rate=8000,
    )
    assert plan.model_validate_json(plan.model_dump_json()) == plan
    assert plan.current_ending_frame == 120
    assert str(plan.current_ending_seconds) == "4"
    assert plan.ending_preserved is True
    assert [item.object for item in plan.conflicts] == ["ending"]
    resolutions = {item.resolution: item for item in plan.lock_choices}
    assert set(resolutions) == {"follow_picture", "follow_musical", "unresolved"}
    assert resolutions["follow_picture"].changes_ending is True
    assert resolutions["follow_picture"].ending_preserved is False
    assert resolutions["follow_musical"].ending_preserved is True
    choice_ids = {item.id for item in plan.choices}
    assert {"snap_exact", "snap_previous_downbeat", "snap_next_downbeat", "snap_nearest_beat", "tempo_refit"} <= choice_ids
    assert plan.recommended == "tempo_refit"
    tempo_choice = next(item for item in plan.choices if item.id == "tempo_refit")
    assert tempo_choice.ending_preserved is True
    assert tempo_choice.hit_error_samples == 0
    assert tempo_choice.requires_conflict_resolution is True
    refitted = apply_hit_refit_choice(revision.document, plan, "tempo_refit")
    refit_clock = MusicalClock(
        meter=refitted.score.meter,
        tempo=refitted.score.tempo,
        fps=Fraction(30),
        sample_rate=8000,
    )
    assert refit_clock.seconds_at(refitted.score.length) == Fraction(4)
    assert refit_clock.seconds_to_frame(Fraction(4)) == 120
    assert refit_clock.seconds_at(refitted.score.note("k1")[1].onset) == Fraction(3, 2)
    assert refit_clock.seconds_to_frame(Fraction(3, 2)) == 45
    assert len(refitted.score.tempo.events) == 2
    snap = apply_hit_refit_choice(revision.document, plan, "snap_exact")
    assert snap.score.note("k1")[1].onset == Fraction(3)
    assert snap.score.tempo.events == revision.document.score.tempo.events
    with pytest.raises(ValueError, match="ending"):
        refit_hit_plan(
            revision.document.score,
            hit_frame=45,
            ending_frame=119,
            note_id="k1",
            fps=30,
            sample_rate=8000,
        )
    # Lock conflict resolutions update anchors and ending preservation truthfully.
    clock = MusicalClock(
        meter=revision.document.score.meter,
        tempo=revision.document.score.tempo,
        fps=Fraction(30),
        sample_rate=8000,
    )
    follow_music = apply_lock_resolution(
        locks, clock, object_name="ending", resolution="follow_musical"
    )
    assert follow_music.analysis_after.valid is True
    assert next(lock for lock in follow_music.locks if lock.id == "ending-pic").frame == 120
    follow_picture = apply_lock_resolution(
        locks, clock, object_name="ending", resolution="follow_picture"
    )
    assert follow_picture.analysis_after.valid is True
    assert next(lock for lock in follow_picture.locks if lock.id == "ending-mus").position == Fraction(20, 3)
    unresolved = apply_lock_resolution(
        locks, clock, object_name="ending", resolution="unresolved"
    )
    assert len(unresolved.analysis_after.conflicts) == 1
    assert all(lock.unresolved for lock in unresolved.locks)
    link_locks = (
        Lock(id="cue-pic", object="cue-hit", kind="picture_time", frame=15),
        Lock(
            id="cue-link",
            object="cue-hit",
            kind="link",
            position=Fraction(5),
            picture_lock="cue-pic",
            offset_seconds=Fraction(0),
            follow="musical",
        ),
    )
    link_fixed = apply_lock_resolution(
        link_locks, clock, object_name="cue-hit", resolution="follow_musical"
    )
    assert link_fixed.analysis_after.valid is True
    assert next(lock for lock in link_fixed.locks if lock.id == "cue-link").frame == 75


def test_listen_proxy_scenarios_and_blind_ballot_protocol(tmp_path) -> None:
    reports = {}
    for name in SCENARIOS:
        render = run_scenario(name, sample_rate=8000, fps=30)
        report = render.report
        assert report.model_validate_json(report.model_dump_json()) == report
        assert report.scenario == name
        assert report.proxy_only is True
        assert report.human_listening == "not_performed"
        assert report.frames > 0 and report.peak > 0 and report.rms > 0
        assert report.proxies
        for metric in report.proxies:
            assert metric.kind == "proxy"
            assert metric.definition and metric.method
            assert np.isfinite(metric.value)
        assert any("No human blind listening" in note for note in report.proxy_notes)
        reports[name] = report
    dry = {item.name: item for item in reports["dry_duet"].proxies}
    assert dry["pedal_tail_extension_ms"].value > 0
    assert dry["pedal_tail_energy_db_delta"].value > 0
    assert dry["scheduled_attacks_detected"].value > 0
    lyrical = {item.name: item for item in reports["lyrical_violin"].proxies}
    assert 0 < lyrical["sustain_continuity_ratio"].value <= 1
    assert lyrical["dynamic_range_db"].value > 0
    repeated = {item.name: item for item in reports["fast_repeated_bows"].proxies}
    assert repeated["scheduled_repetitions"].value == 16
    assert repeated["detected_attacks"].value == 16
    assert repeated["scheduled_attacks_detected"].value == 16
    assert repeated["mean_repeated_note_peak_to_dip_db"].value > 0
    assert repeated["min_detected_attack_gap_ms"].value > 0
    cue = {item.name: item for item in reports["cue_under_speech"].proxies}
    assert 0 < cue["speech_active_ratio"].value < 1
    assert cue["speech_band_cue_reduction_db"].value > 0
    assert cue["ducking_depth_db"].value > 0
    assert cue["speech_band_snr_ducked_db"].value > cue["speech_band_snr_unducked_db"].value
    cue_report = reports["cue_under_speech"]
    assert any(item["fallback_of"] == "gm.program.0" for item in cue_report.instruments)
    assert any(
        item["source"] == "fallback" and item["instrument"] == "osc.piano"
        for item in cue_report.instruments
    )
    assert any("gm.program.0 -> osc.piano" in note for note in cue_report.notes)
    # Reports are bit-deterministic for fixed inputs.
    again = run_scenario("fast_repeated_bows", sample_rate=8000, fps=30)
    assert again.report.model_dump_json() == reports["fast_repeated_bows"].model_dump_json()

    # Local blind preference records never fabricate human evidence.
    ballot_path = tmp_path / "ballots.json"
    assert load_ballots(ballot_path) == ()
    first = BlindPreferenceBallot(
        listener_id="fixture-listener-1",
        role="musician",
        scenario="lyrical_violin",
        pair="dry-vs-revised",
        choice="a",
        confidence=0.7,
        notes="Protocol fixture only",
        source="synthetic_fixture",
    )
    second = BlindPreferenceBallot(
        listener_id="fixture-listener-2",
        role="editor",
        scenario="lyrical_violin",
        pair="dry-vs-revised",
        choice="b",
        confidence=0.5,
        source="synthetic_fixture",
    )
    record_ballot(ballot_path, first)
    record_ballot(ballot_path, second)
    loaded = load_ballots(ballot_path)
    assert loaded == (first, second)
    summary = summarize_ballots(loaded)
    assert summary.ballot_count == 2
    assert summary.human_ballots == 0
    assert summary.synthetic_fixture_ballots == 2
    assert summary.human_votes_available is False
    assert summary.pairs[0].a_votes == 1 and summary.pairs[0].b_votes == 1
    assert summary.pairs[0].synthetic_fixture_votes == 2
    assert any("No human ballots" in note for note in summary.notes)
    assert "no human listening" in preference_protocol_note.lower()
    with pytest.raises(ValidationError):
        BlindPreferenceBallot(
            listener_id="x",
            scenario="dry_duet",
            pair="p",
            choice="a",
            confidence=1.5,
        )


def test_listen_delivery_export_and_freeze_reopen_fallback(tmp_path) -> None:
    render = run_scenario("cue_under_speech", sample_rate=8000, fps=30)
    out = tmp_path / "cue-delivery"
    delivery = deliver_scenario(render, out, base_name="cue")
    assert delivery.model_validate_json(delivery.model_dump_json()) == delivery
    expected_files = {
        "master",
        "dry",
        "wet",
        "midi",
        "musicxml",
        "manifest",
        "loss_report",
        "report",
        "freeze_package",
        "frozen_master",
        "frozen_track_cue",
        "speech",
    }
    assert expected_files <= set(delivery.files)
    for role, name in delivery.files.items():
        assert (out / name).is_file(), role
    manifest = json.loads((out / delivery.manifest_file).read_text(encoding="utf8"))
    assert manifest["format"] == "openscissors.scoring.session_manifest/1"
    assert manifest["files"]["midi"].endswith(".mid")
    assert manifest["files"]["musicxml"].endswith(".musicxml")
    assert manifest["interchange"]["midi"]["loss_report"]["source_format"] == "midi"
    assert manifest["interchange"]["musicxml"]["loss_report"]["source_format"] == "musicxml"
    loss = json.loads((out / delivery.loss_report_file).read_text(encoding="utf8"))
    assert loss["format"] == "openscissors.scoring.delivery_loss_report/1"
    assert loss["midi"]["source_format"] == "midi"
    assert loss["musicxml"]["source_format"] == "musicxml"
    assert any("not audio quality" in note for note in loss["notes"])
    report_file = json.loads((out / delivery.report_file).read_text(encoding="utf8"))
    assert report_file["proxy_only"] is True
    assert report_file["human_listening"] == "not_performed"
    assert delivery.master_checksum == delivery.render_report.checksum
    assert delivery.links.voices[0].performance_note_count == len(
        render.performance.notes
    )
    assert next(
        item for item in delivery.frozen_references if item.kind == "master"
    ).checksum == delivery.master_checksum
    package_path = out / delivery.freeze_package_file
    reopened = reopen_freeze_package(package_path, environment=None)
    assert reopened.reopen_mode == "frozen_master"
    assert reopened.all_checks_ok is True
    assert reopened.master_checksum_matches_package is True
    assert reopened.fallback_used is False
    assert reopened.environment_bank_available is False
    assert reopened.peak == render.report.peak
    assert reopened.links.plan_id == delivery.links.plan_id
    assert (out / (reopened.reopened_file or "")).is_file()
    assert reopened.reopened_checksum == delivery.master_checksum
    assert reopened.resolution_sources.get("cue") == "frozen"

    # Tampering with the master freeze is detected and track stems take over.
    checks = {item.kind: item for item in reopened.checks}
    master_file = out / checks["master"].path
    original_bytes = master_file.read_bytes()
    tampered = bytearray(original_bytes)
    tampered[-12] ^= 0xFF
    master_file.write_bytes(bytes(tampered))
    fallback_tracks = reopen_freeze_package(
        package_path, environment=None, write_output=False
    )
    assert fallback_tracks.reopen_mode == "frozen_tracks"
    assert fallback_tracks.all_checks_ok is False
    assert fallback_tracks.master_checksum_matches_package is False
    assert fallback_tracks.fallback_used is True
    assert fallback_tracks.peak > 0
    assert any(item.code == "frozen.invalid" for item in fallback_tracks.diagnostics)
    # Tampering with the remaining frozen track forces deterministic rebuild.
    for check in fallback_tracks.checks:
        if check.kind == "stem":
            stem_file = out / check.path
            stem_bytes = bytearray(stem_file.read_bytes())
            stem_bytes[-12] ^= 0x55
            stem_file.write_bytes(bytes(stem_bytes))
    rebuilt = reopen_freeze_package(
        package_path, environment=None, write_output=False
    )
    assert rebuilt.reopen_mode == "rebuilt_fallback"
    assert rebuilt.all_checks_ok is False
    assert rebuilt.fallback_used is True
    assert rebuilt.peak > 0
    assert any(item.code == "frozen.invalid" for item in rebuilt.diagnostics)
    assert rebuilt.resolution_sources.get("cue") == "fallback"
    # Single-voice scenario: master and track checksums can be identical, yet
    # the master freeze must still be selected after reopen.
    solo = run_scenario("fast_repeated_bows", sample_rate=8000, fps=30)
    solo_out = tmp_path / "solo-delivery"
    solo_delivery = deliver_scenario(solo, solo_out, base_name="solo")
    solo_checksums = {
        item.kind: item.checksum for item in solo_delivery.frozen_references
    }
    assert solo_checksums["master"] == solo_checksums["stem"]
    solo_reopened = reopen_freeze_package(
        solo_out / solo_delivery.freeze_package_file, environment=None, write_output=False
    )
    assert solo_reopened.reopen_mode == "frozen_master"
    assert solo_reopened.all_checks_ok is True
    assert solo_reopened.master_checksum_matches_package is True


def test_freeze_package_rejects_unsafe_base_name_and_reference_paths(tmp_path) -> None:
    render = run_scenario("fast_repeated_bows", sample_rate=8000, fps=30)
    out = tmp_path / "package"
    delivery = deliver_scenario(render, out, base_name="safe")
    package_path = out / delivery.freeze_package_file
    original = json.loads(package_path.read_text(encoding="utf8"))
    crafted_path = out / "crafted.freeze.json"

    with pytest.raises(ValueError):
        deliver_scenario(render, tmp_path / "unsafe-delivery", base_name="../unsafe")
    assert not (tmp_path / "unsafe-delivery").exists()

    escape_outputs = (
        tmp_path / "outside.reopened.wav",
        tmp_path / "absolute.reopened.wav",
        out / "nested" / "dir.reopened.wav",
    )

    def reopen_crafted(payload: dict) -> None:
        crafted_path.write_text(
            json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf8"
        )
        with pytest.raises(ValueError):
            reopen_freeze_package(crafted_path, environment=None)
        for candidate in escape_outputs:
            assert not candidate.exists()

    for base_name in (
        "../outside",
        "..\\outside",
        str(tmp_path / "absolute"),
        "nested/dir",
        ".",
        "..",
        "",
    ):
        payload = json.loads(json.dumps(original))
        payload["base_name"] = base_name
        reopen_crafted(payload)

    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"outside package audio")
    outside_checksum = hashlib.sha256(outside.read_bytes()).hexdigest()
    for bad_path in (
        str(outside),
        "../outside.wav",
        "nested/../../outside.wav",
        "./safe.wav",
        "..\\outside.wav",
    ):
        payload = json.loads(json.dumps(original))
        payload["frozen_references"][0]["path"] = bad_path
        payload["frozen_references"][0]["checksum"] = outside_checksum
        reopen_crafted(payload)

    payload = json.loads(json.dumps(original))
    payload["session"]["buses"].append(
        {
            "id": "external",
            "name": "External",
            "kind": "track",
            "parent": "master",
            "external": {"kind": "stem", "path": "../outside.wav"},
        }
    )
    reopen_crafted(payload)

    assert reopen_freeze_package(
        package_path, environment=None, write_output=False
    ).reopen_mode == "frozen_master"


def test_external_render_midi_pairs_overlapping_repeat_occurrences() -> None:
    score = Score(
        id="repeat-overlap",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),)),
        length=Fraction(2),
        repeats=(Repeat(id="rep-1", start=Fraction(0), end=Fraction(1), times=2),),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(
                        id="n1",
                        onset=Fraction(0),
                        duration=Fraction(1),
                        pitch=Pitch.parse("C4"),
                    ),
                ),
            ),
        ),
    )
    performance = Performance(
        id="repeat-overlap-perf",
        score_id=score.id,
        notes=(NotePerformance(note_id="n1", duration_ratio=1.5),),
    )
    plan = build_render_plan(
        score, performance, sample_rate=8000, include_worker=False
    )
    events = [event for event in plan.events if event.voice == "piano"]
    midi_bytes, rendered_count = _midi_stream(
        plan,
        plan.instruments[0],
        events,
        index=build_default_index(),
    )
    assert rendered_count == 2
    imported, _performance, _loss = import_midi(midi_bytes)
    notes = imported.voices[0].notes
    assert len(notes) == 2
    assert [note.onset for note in notes] == [Fraction(0), Fraction(1)]
    assert [note.duration for note in notes] == [Fraction(3, 2), Fraction(3, 2)]
    assert {note.pitch.midi for note in notes} == {60}


def test_cli_workflow_commands_and_score_revision_example(tmp_path) -> None:
    def run_cli(argv: list[str]) -> dict:
        parser = argparse.ArgumentParser(prog="scoring-r6-test")
        commands = parser.add_subparsers(dest="command", required=True)
        scoring_cli.add_commands(commands)
        args = parser.parse_args(["scoring", *argv])
        return scoring_cli.execute(None, args)

    inventory = run_cli(["audition-inventory", "--sample-rate", "8000"])
    assert inventory["summary"]["counts"] == {
        "factory": 4,
        "installed": 0,
        "missing": 4,
        "substitute": 4,
    }
    view = run_cli(
        ["edit-view", "--exercise", "dry-piano", "--bars", "1", "--sample-rate", "8000"]
    )
    assert view["summary"]["piano_roll"] > 0
    assert view["view"]["links"]["voices"][0]["bus"] == "track-piano"
    edited = run_cli(
        [
            "edit-control",
            "--exercise",
            "dry-piano",
            "--operation",
            "set-velocity",
            "--note-id",
            "p-mel-a",
            "--velocity",
            "111",
        ]
    )
    assert edited["revision"] == 1
    revised = run_cli(
        [
            "revise-bars",
            "--exercise",
            "dry-piano",
            "--bars",
            "1",
            "--hand-phrase-start",
            "0",
            "--hand-phrase-end",
            "2",
            "--semitones",
            "1",
            "--sample-rate",
            "8000",
        ]
    )
    assert revised["result"]["preserved_phrases"][0]["performance_unchanged"] is True
    refit = run_cli(
        ["refit-hit", "--exercise", "dry-piano", "--hit-frame", "15", "--note-id", "p-mel-b"]
    )
    assert refit["recommended"] == "tempo_refit"
    listen = run_cli(
        [
            "listen-compare",
            "--scenario",
            "fast_repeated_bows",
            "--sample-rate",
            "8000",
            "--output-dir",
            str(tmp_path / "listen"),
        ]
    )
    entry = listen["scenarios"][0]
    assert entry["proxy_only"] is True
    assert entry["reopen"]["reopen_mode"] == "frozen_master"
    pkg = tmp_path / "listen" / "fast_repeated_bows.freeze.json"
    reopened = run_cli(["reopen-freeze", "--package", str(pkg), "--no-write"])
    assert reopened["result"]["all_checks_ok"] is True

    repository = Path(__file__).resolve().parents[1]
    example_dir = tmp_path / "example"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(repository / "src") + (
        os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else ""
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(repository / "examples" / "score_revision.py"),
            "--output-dir",
            str(example_dir),
            "--sample-rate",
            "8000",
        ],
        cwd=repository,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    summary = json.loads((example_dir / "summary.json").read_text(encoding="utf8"))
    assert summary["audition"]["default_counts"]["factory"] == 4
    assert summary["audition"]["default_counts"]["missing"] == 4
    assert summary["audition"]["bank_probe_missing_dependencies"]["gm.program.0"] == [
        "fluidsynth-executable"
    ]
    assert summary["revision"]["preserved_phrases"][0]["score_unchanged"] is True
    assert summary["revision"]["preserved_phrases"][0]["performance_unchanged"] is True
    assert summary["revision"]["transposed_note_ids"]
    assert summary["refit"]["ending_preserved"] is True
    assert summary["refit"]["refit_end_frame"] == 120
    assert summary["refit"]["refit_hit_frame"] == 45
    assert summary["refit"]["recommended"] == "tempo_refit"
    lock_choices = {
        item["resolution"]: item for item in summary["refit"]["lock_choices"]
    }
    assert lock_choices["follow_picture"]["ending_preserved"] is False
    assert lock_choices["follow_musical"]["ending_preserved"] is True
    assert summary["refit"]["lock_resolution"]["analysis_after_valid"] is True
    for key in (
        "master",
        "dry",
        "wet",
        "midi",
        "musicxml",
        "loss_report",
        "freeze_package",
        "frozen_master",
    ):
        assert key in summary["delivery"]["files"]
    delivery_dir = example_dir / "delivery"
    for name in summary["delivery"]["files"].values():
        assert (delivery_dir / name).is_file()
    reopen_summary = summary["freeze_reopen"]
    assert reopen_summary["reopen_mode"] == "frozen_master"
    assert reopen_summary["all_checks_ok"] is True
    assert reopen_summary["master_checksum_matches_package"] is True
    assert reopen_summary["environment_bank_available"] is False
    assert reopen_summary["resolution_sources"]["keys"] == "frozen"
    assert (delivery_dir / reopen_summary["reopened_file"]).is_file()
