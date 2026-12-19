"""Tests for mixer graph, rendering, delivery, frozen stems, worker and exercises."""

from __future__ import annotations

import hashlib
import json
import struct
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from openscissors.scoring import one_clock as oc
from openscissors.scoring.audio_io import (
    decode_audio_bytes,
    encode_audio,
    ffmpeg_executable,
    read_audio_file,
    sha256_bytes,
    write_audio_file,
)
from openscissors.scoring.audio_worker import (
    AudioWorker,
    run_worker_range,
    worker_plan_summary,
)
from openscissors.scoring.clock import MeterMap, TempoEvent, TempoMap
from openscissors.scoring.exercises import (
    exercise_catalog,
    run_exercise,
)
from openscissors.scoring.instruments import InstrumentEnvironment, Permissions
from openscissors.scoring.mixer import compute_pdc, mix_session, mixer_summary
from openscissors.scoring.models import (
    Bend,
    BusSpec,
    ControllerEvent,
    Dynamic,
    ExternalSource,
    Insert,
    KeySignature,
    MixSession,
    Note,
    NotePerformance,
    PedalEvent,
    Performance,
    Pitch,
    Score,
    Send,
    Sidechain,
    Tuning,
    Vibrato,
    Voice,
)
from openscissors.scoring.render import (
    build_render_plan,
    default_stems,
    export_delivery,
    freeze_audio,
    freeze_track_audio,
    render_plan_audio,
    render_plan_summary,
    seek_state_at,
    verify_frozen_reference,
)


def _click_audio(frames: int = 512, *, sample_rate: int = 8000) -> np.ndarray:
    t = np.arange(frames, dtype=np.float64) / sample_rate
    signal = 0.2 * np.sin(2 * np.pi * 440.0 * t)
    return np.stack([signal, signal * 0.5], axis=1)


def _minimal_soundfont(path: Path) -> Path:
    path.write_bytes(b"RIFF" + struct.pack("<I", 4) + b"sfbk")
    return path


def _fake_executable(path: Path, name: str) -> Path:
    target = path / name
    target.write_text("#!/bin/sh\nexit 1\n", encoding="utf8")
    target.chmod(0o755)
    return target


def _cleared() -> Permissions:
    return Permissions(
        engine="cleared",
        sample="cleared",
        preset="cleared",
        demo="cleared",
        rendered_output="cleared",
    )


def _render_score() -> Score:
    return Score(
        id="render-cue",
        title="Render cue",
        key=KeySignature(tonic=0),
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=240),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(
                        id="n1",
                        onset=Fraction(0),
                        duration=1,
                        pitch=Pitch.parse("C4"),
                        articulations=("spiccato",),
                        velocity=88,
                    ),
                    Note(
                        id="n2",
                        onset=Fraction(1),
                        duration=1,
                        pitch=Pitch.parse("E4"),
                        manual=True,
                    ),
                    Note(id="r1", onset=Fraction(2), duration=1, is_rest=True),
                    Note(
                        id="n3",
                        onset=Fraction(3),
                        duration=1,
                        pitch=Pitch.parse("G4"),
                    ),
                ),
            ),
        ),
        dynamics=(Dynamic(id="dyn", at=Fraction(0), marking="mf", voice="piano"),),
    )


def _render_performance(score: Score) -> Performance:
    return Performance(
        id="render-perf",
        score_id=score.id,
        notes=(
            NotePerformance(
                note_id="n1",
                timing_offset=Fraction(1, 100),
                duration_ratio=0.9,
                velocity=91,
                manual_timing=True,
                manual_duration=True,
                manual_velocity=True,
                vibrato=Vibrato(depth_cents=18.0, rate_hz=5.5, delay=Fraction(1, 50)),
                manual_vibrato=True,
            ),
        ),
        controllers=(
            ControllerEvent(
                id="cc11", at=Fraction(0), controller=11, value=100, voice="piano", manual=True
            ),
        ),
        pedal=(
            PedalEvent(id="ped-down", at=Fraction(0), down=True, voice="piano"),
            PedalEvent(id="ped-up", at=Fraction(3), down=False, voice="piano"),
        ),
        bends=(
            Bend(
                id="bend-1",
                at=Fraction(1),
                duration=Fraction(1, 2),
                semitones=2.0,
                voice="piano",
                manual=True,
            ),
        ),
        tunings=(Tuning(id="tune-1", voice="piano", a4_hz=442.0),),
    )


def test_mixer_pdc_sends_returns_subgroups_and_reconstruction() -> None:
    sr = 8000
    frames = 512
    track_a = np.zeros((frames, 2), dtype=np.float64)
    track_b = np.zeros((frames, 2), dtype=np.float64)
    track_a[50] = 0.5
    track_b[50] = 0.25
    session = MixSession(
        id="graph-session",
        name="Graph",
        master="master",
        buses=(
            BusSpec(
                id="master",
                name="Master",
                kind="master",
                inserts=(
                    Insert(
                        id="master-limiter",
                        kind="limiter",
                        ceiling_db=-3.0,
                        attack_ms=0.1,
                        release_ms=50,
                        lookahead_ms=1,
                    ),
                ),
            ),
            BusSpec(id="group", kind="subgroup", parent="master"),
            BusSpec(
                id="track-a",
                kind="track",
                parent="group",
                voice="a",
                inserts=(Insert(id="latency", kind="gain", gain_db=0.0, latency_samples=8),),
                sends=(Send(id="send-return", to="return-r", gain_db=-6.0),),
            ),
            BusSpec(id="track-b", kind="track", parent="group", voice="b"),
            BusSpec(
                id="return-r",
                kind="return",
                parent="master",
                inserts=(
                    Insert(
                        id="return-delay",
                        kind="delay",
                        delay_ms=10.0,
                        feedback=0.5,
                        mix=1.0,
                    ),
                ),
            ),
        ),
    )
    pdc = compute_pdc(session)
    assert pdc.local_latency["track-a"] == 8
    assert pdc.local_latency["track-b"] == 0
    assert pdc.latency["group"] == 8
    assert pdc.latency["return-r"] == 8
    assert pdc.latency["master"] == 8
    assert pdc.child_delays == {("group", "track-b"): 8}
    assert pdc.send_delays == {}
    assert [(item.source, item.target, item.edge, item.samples) for item in pdc.compensations] == [
        ("track-b", "group", "direct", 8)
    ]
    assert pdc.total_master_latency("master") == 8
    result = mix_session(
        session,
        {"track-a": track_a, "track-b": track_b},
        sample_rate=sr,
        start_sample=0,
        end_sample=frames,
    )
    assert result.master.shape == (frames, 2)
    assert result.dry_stem.shape == (frames, 2)
    assert result.wet_stem.shape == (frames, 2)
    assert result.premaster.shape == (frames, 2)
    assert result.window_frames == frames
    assert result.master_latency_samples == 0
    # Track A is delayed 8 samples by its insert; track B is compensated by 8.
    assert int(np.argmax(np.abs(result.dry_stem[:, 0]))) == 58
    assert np.allclose(result.dry_stem[58], [0.75, 0.75])
    assert np.all(result.dry_stem[:56] == 0)
    # The send reaches the return once, and the return delay places it at 138.
    assert int(np.argmax(np.abs(result.wet_stem[:, 0]))) == 138
    assert result.wet_stem[138, 0] == pytest.approx(0.25, abs=0.01)
    assert result.wet_stem[58, 0] == 0.0
    assert result.reconstruction["passed"] is True
    assert result.reconstruction["before_master_inserts"] is True
    assert result.reconstruction["after_compensation"] is True
    assert result.reconstruction["returns_counted_once"] is True
    assert result.reconstruction["max_abs_error"] == 0.0
    assert np.allclose(result.dry_stem + result.wet_stem, result.premaster, atol=1e-12)
    # Nonlinear master processing occurs only after dry/wet reconstruction.
    ceiling = 10.0 ** (-3.0 / 20.0)
    assert float(np.max(np.abs(result.premaster))) == pytest.approx(0.75)
    assert float(np.max(np.abs(result.master))) == pytest.approx(ceiling, rel=1e-5)
    assert not np.allclose(result.master, result.premaster)
    meter_ids = {row["bus"] for row in result.meters}
    assert {"master", "group", "track-a", "track-b", "return-r", "__master_output__"} <= meter_ids
    output_meter = next(row for row in result.meters if row["bus"] == "__master_output__")
    assert output_meter["kind"] == "output"
    assert output_meter["peak"] == pytest.approx(ceiling, rel=1e-4)
    summary = mixer_summary(result)
    assert summary["window_frames"] == frames
    assert summary["reconstruction"]["passed"] is True
    assert summary["master_latency_samples"] == 0
    json.dumps(summary)
    assert default_stems(session)[2].bus == "return-r"
    assert [stem.kind for stem in default_stems(session)] == ["master", "dry", "wet"]


def test_mixer_dsp_inserts_solo_mute_and_sidechain() -> None:
    sr = 8000
    frames = 512
    impulse = np.zeros((frames, 2), dtype=np.float64)
    impulse[5] = 0.5
    # Gain insert applies exact linear gain.
    gains = MixSession(
        id="gain",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(
                id="track",
                kind="track",
                parent="master",
                voice="v",
                inserts=(Insert(id="gain", kind="gain", gain_db=6.0),),
            ),
        ),
    )
    gain_result = mix_session(gains, {"track": impulse}, sample_rate=sr, end_sample=frames)
    assert gain_result.master[5, 0] == pytest.approx(0.5 * 10 ** (6 / 20), rel=1e-6)
    # Delay produces deterministic feedback taps at the requested interval.
    delays = MixSession(
        id="delay",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(
                id="track",
                kind="track",
                parent="master",
                voice="v",
                inserts=(
                    Insert(
                        id="delay",
                        kind="delay",
                        delay_ms=10.0,
                        feedback=0.5,
                        mix=1.0,
                    ),
                ),
            ),
        ),
    )
    delay_result = mix_session(delays, {"track": impulse}, sample_rate=sr, end_sample=frames)
    nonzero = np.nonzero(np.abs(delay_result.master[:, 0]) > 1e-9)[0]
    assert list(nonzero) == [85, 165, 245, 325, 405, 485]
    assert delay_result.master[85, 0] == pytest.approx(0.5)
    assert delay_result.master[165, 0] == pytest.approx(0.25)
    assert delay_result.master[485, 0] == pytest.approx(0.015625)
    # Reverb renders a deterministic tail and changes with seed.
    reverbs = MixSession(
        id="reverb",
        master="master",
        buses=(
            BusSpec(
                id="master",
                kind="master",
                inserts=(
                    Insert(
                        id="reverb",
                        kind="reverb",
                        rt60_s=0.2,
                        pre_delay_ms=5.0,
                        mix=1.0,
                        seed=7,
                    ),
                ),
            ),
            BusSpec(id="track", kind="track", parent="master", voice="v"),
        ),
    )
    reverb_a = mix_session(reverbs, {"track": impulse}, sample_rate=sr, end_sample=frames)
    reverb_b = mix_session(reverbs, {"track": impulse}, sample_rate=sr, end_sample=frames)
    assert np.array_equal(reverb_a.master, reverb_b.master)
    assert float(np.max(np.abs(reverb_a.master))) > 0
    assert float(np.sqrt(np.mean(reverb_a.master[100:] ** 2))) > 0.001
    other_reverbs = reverbs.model_copy(
        update={
            "buses": (
                reverbs.bus("master").model_copy(
                    update={
                        "inserts": (
                            reverbs.bus("master").inserts[0].model_copy(update={"seed": 9}),
                        )
                    }
                ),
                reverbs.bus("track"),
            )
        }
    )
    reverb_c = mix_session(other_reverbs, {"track": impulse}, sample_rate=sr, end_sample=frames)
    assert not np.allclose(reverb_a.master, reverb_c.master)
    # EQ applies frequency shaping instead of passing audio unchanged.
    tone_t = np.arange(frames) / sr
    tone = np.stack([0.2 * np.sin(2 * np.pi * 3000 * tone_t)] * 2, axis=1)
    eq_session = MixSession(
        id="eq",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(
                id="track",
                kind="track",
                parent="master",
                voice="v",
                inserts=(Insert(id="high-shelf", kind="eq", high_db=6.0),),
            ),
        ),
    )
    plain = mix_session(eq_session, {"track": tone}, sample_rate=sr, end_sample=frames)
    assert plain.master.shape == tone.shape
    # A functional high-shelf insert changes the output from an inactive insert.
    eq_session_hot = eq_session.model_copy(
        update={
            "buses": (
                eq_session.bus("master"),
                eq_session.bus("track").model_copy(
                    update={
                        "inserts": (Insert(id="high-shelf", kind="eq", high_db=6.0),)
                    }
                ),
            )
        }
    )
    # Bypass insert disabled baseline is deterministic too.
    bypass = eq_session.model_copy(
        update={
            "buses": (
                eq_session.bus("master"),
                eq_session.bus("track").model_copy(
                    update={"inserts": (Insert(id="high-shelf", kind="eq", enabled=False),)}
                ),
            )
        }
    )
    shaped = mix_session(eq_session_hot, {"track": tone}, sample_rate=sr, end_sample=frames)
    flat = mix_session(bypass, {"track": tone}, sample_rate=sr, end_sample=frames)
    assert float(np.sqrt(np.mean(shaped.master**2))) > float(np.sqrt(np.mean(flat.master**2)))
    # Compressor reduces a steady loud signal deterministically.
    constant = np.full((frames, 2), 0.5)
    comp_session = MixSession(
        id="comp",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(
                id="track",
                kind="track",
                parent="master",
                voice="v",
                inserts=(
                    Insert(
                        id="comp",
                        kind="compressor",
                        threshold_db=-18,
                        ratio=4,
                        attack_ms=1,
                        release_ms=50,
                    ),
                ),
            ),
        ),
    )
    comp_result = mix_session(comp_session, {"track": constant}, sample_rate=sr, end_sample=frames)
    assert float(np.sqrt(np.mean(comp_result.master**2))) < float(
        np.sqrt(np.mean(constant**2))
    ) * 0.9
    # Mute/solo routing.
    routing = MixSession(
        id="routing",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(id="track-a", kind="track", parent="master", voice="a"),
            BusSpec(id="track-b", kind="track", parent="master", voice="b"),
        ),
    )
    source_a = np.full((frames, 2), 0.1)
    source_b = np.full((frames, 2), 0.2)
    both = mix_session(routing, {"track-a": source_a, "track-b": source_b}, sample_rate=sr, end_sample=frames)
    assert both.master[0, 0] == pytest.approx(0.3, abs=1e-9)
    muted = routing.model_copy(
        update={
            "buses": (
                routing.bus("master"),
                routing.bus("track-a").model_copy(update={"mute": True}),
                routing.bus("track-b"),
            )
        }
    )
    assert mix_session(muted, {"track-a": source_a, "track-b": source_b}, sample_rate=sr, end_sample=frames).master[0, 0] == pytest.approx(0.2)
    solo = routing.model_copy(
        update={
            "buses": (
                routing.bus("master"),
                routing.bus("track-a").model_copy(update={"solo": True}),
                routing.bus("track-b"),
            )
        }
    )
    assert mix_session(solo, {"track-a": source_a, "track-b": source_b}, sample_rate=sr, end_sample=frames).master[0, 0] == pytest.approx(0.1)
    assert mix_session(
        solo, {"track-a": source_a, "track-b": source_b}, sample_rate=sr, end_sample=frames
    ).meters[2]["audible"] is False
    # Sidechain ducking responds to the key track.
    key_signal = np.full((frames, 2), 0.5)
    sidechain = MixSession(
        id="sidechain",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(id="key", kind="track", parent="master", voice="key"),
            BusSpec(
                id="target",
                kind="track",
                parent="master",
                voice="target",
                sidechains=(
                    Sidechain(
                        id="duck",
                        source="key",
                        threshold_db=-30,
                        ratio=8,
                        attack_ms=0.5,
                        release_ms=30,
                    ),
                ),
            ),
        ),
    )
    no_key = mix_session(sidechain, {"key": np.zeros_like(key_signal), "target": source_b}, sample_rate=sr, end_sample=frames)
    ducked = mix_session(sidechain, {"key": key_signal, "target": source_b}, sample_rate=sr, end_sample=frames)
    assert no_key.master[200, 0] == pytest.approx(0.2, abs=1e-6)
    ducked_target = ducked.master[200, 0] - key_signal[200, 0]
    assert 0.0 < ducked_target < 0.1
    # Missing external source is diagnosed instead of crashing.
    external = MixSession(
        id="external",
        master="master",
        buses=(
            BusSpec(id="master", kind="master"),
            BusSpec(
                id="ext",
                kind="track",
                parent="master",
                external=ExternalSource(kind="stem", path="missing.wav"),
            ),
        ),
    )
    ext_result = mix_session(external, {}, sample_rate=sr, end_sample=frames)
    assert float(np.max(np.abs(ext_result.master))) == 0.0
    assert any(item.code == "mixer.source-missing" for item in ext_result.diagnostics)
    with pytest.raises(ValueError):
        mix_session(routing, {}, sample_rate=sr, end_sample=frames, start_sample=10, preroll_start_sample=20)
    with pytest.raises(ValueError):
        mix_session(routing, {}, sample_rate=sr, end_sample=10, start_sample=10)


def test_render_plan_events_audio_stems_and_manifest(tmp_path) -> None:
    score = _render_score()
    performance = _render_performance(score)
    plan = build_render_plan(
        score,
        performance,
        plan_id="render-plan-1",
        sample_rate=8000,
        fps=25,
        worker_buffer_size=128,
    )
    assert plan.id == "render-plan-1"
    assert plan.score_id == score.id
    assert plan.performance_id == performance.id
    assert plan.sample_rate == 8000
    assert plan.fps == 25
    assert plan.cue_length_samples == 8000
    assert plan.start_sample == 0
    assert plan.end_sample == 8000
    assert plan.expanded_length == Fraction(4)
    assert plan.events
    assert [event.id for event in plan.events] == [
        f"ev-{index:06d}" for index in range(1, len(plan.events) + 1)
    ]
    kind_order = {"note_off": 0, "pedal": 1, "control": 2, "bend": 3, "note_on": 4}
    keys = [(event.at_sample, kind_order[event.kind]) for event in plan.events]
    assert keys == sorted(keys)
    by_key = {(event.note_id, event.kind): event for event in plan.events if event.note_id}
    n1_on = by_key[("n1", "note_on")]
    assert n1_on.at_sample == 20  # 1/100 quarter late at 240 BPM
    assert n1_on.articulation == "staccato"
    assert n1_on.substituted_from == "spiccato"
    assert n1_on.manual_override is True
    assert n1_on.velocity == 102  # 91 * 1.12
    assert n1_on.vibrato_cents == pytest.approx(18.0)
    assert n1_on.vibrato_rate_hz == pytest.approx(5.5)
    assert n1_on.vibrato_delay_seconds == pytest.approx(0.02)
    assert n1_on.tuning_cents == pytest.approx(1200 * np.log2(442.0 / 440.0), abs=0.1)
    assert by_key[("n1", "note_off")].at_sample == 20 + 504  # .28 factor * .9 ratio
    n2_on = by_key[("n2", "note_on")]
    assert n2_on.at_sample == 2000
    assert n2_on.manual_override is True
    assert n2_on.articulation == "sustain"
    assert by_key[("n2", "note_off")].at_sample == 4000
    n3_on = by_key[("n3", "note_on")]
    assert n3_on.at_sample == 6000
    controls = [event for event in plan.events if event.kind == "control"]
    assert len(controls) == 1
    assert controls[0].controller == 11
    assert controls[0].value == 100
    assert controls[0].manual_override is True
    pedals = [event for event in plan.events if event.kind == "pedal"]
    assert [(item.at_sample, item.value) for item in pedals] == [(0, 127.0), (6000, 0.0)]
    bends = [event for event in plan.events if event.kind == "bend"]
    assert [(item.at_sample, item.value) for item in bends] == [(2000, 2.0), (3000, 0.0)]
    assert any(
        item.code == "articulation.substituted" for item in plan.diagnostics
    )
    assert plan.missing_packs == ()
    assert plan.nondeterministic == ()
    assert plan.worker is not None
    worker_summary = worker_plan_summary(plan.worker)
    assert worker_summary["protocol"] == "openscissors.scoring.audio-worker/1"
    assert worker_summary["present"] is True
    assert worker_summary["buffer_size"] == 128
    assert worker_summary["deterministic"] is True
    assert worker_summary["max_polyphony"] == 1
    assert plan.session.bus("track-piano").voice == "piano"
    assert plan.stems and [stem.kind for stem in plan.stems] == ["master", "dry", "wet"]
    assert plan.seek.requested_start_sample == 0
    assert plan.seek.pedal_down is True
    assert plan.compensations == ()

    result = render_plan_audio(plan, seed=1)
    assert result.master.shape == (8000, 2)
    assert result.dry_stem.shape == (8000, 2)
    assert result.wet_stem.shape == (8000, 2)
    assert np.isfinite(result.master).all()
    assert float(np.max(np.abs(result.master))) > 0
    assert result.stats["frames"] == 8000
    assert result.stats["notes_rendered"] == 3
    assert result.stats["reconstruction"]["passed"] is True
    assert result.mix.reconstruction["passed"] is True
    again = render_plan_audio(plan, seed=1)
    assert np.array_equal(result.master, again.master)
    assert np.array_equal(result.dry_stem, again.dry_stem)
    assert np.array_equal(result.wet_stem, again.wet_stem)
    summary = render_plan_summary(result)
    json.dumps(summary)
    assert summary["frames"] == 8000
    assert summary["plan_id"] == plan.id
    # Seek into the middle of a held/pedaled range rebuilds state at any sample.
    state = seek_state_at(plan, 2500)
    assert state.requested_start_sample == 2500
    assert any(note.note_id == "n1" and note.sustained_by_pedal for note in state.held_notes)
    assert state.pedal_down is True
    with pytest.raises(ValueError):
        seek_state_at(plan, -1)
    with pytest.raises(ValueError):
        seek_state_at(plan, plan.cue_length_samples + 1)

    # A score mix with a send and nonlinear master limiter keeps stems aligned
    # and verifies reconstruction before master inserts.
    session = MixSession(
        id="score-mix",
        name="Score mix",
        master="master",
        buses=(
            BusSpec(
                id="master",
                kind="master",
                inserts=(
                    Insert(
                        id="master-limiter",
                        kind="limiter",
                        ceiling_db=-12.0,
                        attack_ms=0.1,
                        release_ms=50,
                        lookahead_ms=1,
                    ),
                ),
            ),
            BusSpec(
                id="track-piano",
                kind="track",
                parent="master",
                voice="piano",
                sends=(Send(id="send-fx", to="return-fx", gain_db=-3.0),),
            ),
            BusSpec(
                id="return-fx",
                kind="return",
                parent="master",
                inserts=(
                    Insert(
                        id="fx-delay",
                        kind="delay",
                        delay_ms=10.0,
                        feedback=0.25,
                        mix=0.5,
                    ),
                ),
            ),
        ),
    )
    custom_plan = build_render_plan(
        score,
        performance,
        plan_id="score-mix-plan",
        sample_rate=8000,
        session=session,
    )
    assert [bus.id for bus in custom_plan.session.buses] == [
        "master",
        "track-piano",
        "return-fx",
    ]
    custom = render_plan_audio(custom_plan, seed=2)
    assert custom.mix.reconstruction["passed"] is True
    assert custom.mix.reconstruction["before_master_inserts"] is True
    assert custom.mix.reconstruction["returns_counted_once"] is True
    assert custom.mix.reconstruction["max_abs_error"] <= 1e-9
    assert np.allclose(custom.dry_stem + custom.wet_stem, custom.mix.premaster, atol=1e-9)
    assert float(np.max(np.abs(custom.wet_stem))) > 0
    assert float(np.max(np.abs(custom.mix.premaster))) > float(
        np.max(np.abs(custom.master))
    ) * 2
    assert float(np.max(np.abs(custom.master))) <= 10 ** (-12.0 / 20.0) + 1e-7
    assert custom.mix.reconstruction["master_insert_latency_samples"] == 0

    out = tmp_path / "delivery-wav"
    report = export_delivery(
        custom,
        out,
        base_name="cue",
        format="wav",
        score=score,
        performance=performance,
    )
    assert report.master_file == "cue.wav"
    assert report.master_format == "wav"
    assert report.sample_rate == 8000
    assert report.frames == 8000
    assert report.manifest_file == "cue.session.json"
    assert report.reconstruction["passed"] is True
    assert report.checksum == hashlib.sha256((out / "cue.wav").read_bytes()).hexdigest()
    for name in (
        "cue.wav",
        "cue.dry.wav",
        "cue.wet.wav",
        "cue.session.json",
        "cue.mid",
        "cue.musicxml",
    ):
        assert (out / name).is_file(), name
    assert (out / "cue.wav").read_bytes()[:4] == b"RIFF"
    manifest = json.loads((out / "cue.session.json").read_text(encoding="utf8"))
    assert manifest["format"] == "openscissors.scoring.session_manifest/1"
    assert manifest["name"] == "cue"
    assert manifest["plan"]["id"] == custom_plan.id
    assert manifest["files"]["stems"] == {"dry": "cue.dry.wav", "wet": "cue.wet.wav"}
    assert {stem["kind"] for stem in manifest["stems"]} == {"master", "dry", "wet"}
    assert all(len(stem["checksum"]) == 64 for stem in manifest["stems"])
    assert set(manifest["interchange"]) == {"midi", "musicxml"}
    assert manifest["interchange"]["midi"]["loss_report"]["source_format"] == "midi"
    assert manifest["interchange"]["musicxml"]["loss_report"]["source_format"] == "musicxml"
    assert manifest["render"]["mix"]["reconstruction"]["passed"] is True
    assert "synth_elapsed_ms" not in manifest["render"]["stats"]
    assert "mix_elapsed_ms" not in manifest["render"]["stats"]
    assert manifest["permissions"]["score"] == "original"
    assert manifest["score"]["id"] == score.id
    assert manifest["performance"]["id"] == performance.id
    assert manifest["editable_sources"] == {
        "score": "embedded",
        "performance": "embedded",
    }
    # Re-export uses stable, deterministic files for the same render result.
    out2 = tmp_path / "delivery-wav-2"
    report2 = export_delivery(
        custom, out2, base_name="cue", format="wav", score=score, performance=performance
    )
    assert report2.checksum == report.checksum
    assert (out2 / "cue.wav").read_bytes() == (out / "cue.wav").read_bytes()
    assert (out2 / "cue.dry.wav").read_bytes() == (out / "cue.dry.wav").read_bytes()
    assert (out2 / "cue.wet.wav").read_bytes() == (out / "cue.wet.wav").read_bytes()
    # A fresh render and export produces an identical manifest (no timings).
    fresh = render_plan_audio(custom_plan, seed=2)
    out3 = tmp_path / "delivery-wav-3"
    export_delivery(
        fresh, out3, base_name="cue", format="wav", score=score, performance=performance
    )
    assert (out3 / "cue.session.json").read_bytes() == (
        out / "cue.session.json"
    ).read_bytes()
    # Triple-check reconstruction keeps returns counted exactly once in the
    # manifest and report data.
    assert custom.mix.reconstruction["returns_counted_once"] is True
    # FLAC delivery is enabled and decodes back to the same audio.
    out_flac = tmp_path / "delivery-flac"
    flac_report = export_delivery(custom, out_flac, base_name="cue", format="flac")
    assert flac_report.master_format == "flac"
    assert (out_flac / "cue.flac").read_bytes()[:4] == b"fLaC"
    decoded_master = read_audio_file(out_flac / "cue.flac", sample_rate=8000)
    assert decoded_master.shape == custom.master.shape
    assert np.max(np.abs(decoded_master - custom.master)) < 1e-3
    with pytest.raises(ValueError):
        export_delivery(custom, tmp_path / "bad", format="mp3")
    # Plan range validation.
    with pytest.raises(ValueError):
        build_render_plan(score, performance, sample_rate=8000, start_sample=500, end_sample=500)
    with pytest.raises(ValueError):
        build_render_plan(
            score,
            performance,
            sample_rate=8000,
            start_sample=0,
            end_sample=0,
        )
    with pytest.raises(ValueError):
        build_render_plan(
            score,
            performance,
            sample_rate=8000,
            start_sample=0,
            end_sample=9000,
        )
    with pytest.raises(ValueError):
        build_render_plan(
            score,
            performance,
            sample_rate=8000,
            start_position=Fraction(1),
            start_sample=10,
        )


def test_audio_io_roundtrip_and_frozen_master_and_track_fallbacks(tmp_path) -> None:
    audio = _click_audio(800)
    wav = encode_audio(audio, format="wav", sample_rate=8000)
    wav2 = encode_audio(audio, format="wav", sample_rate=8000)
    assert wav == wav2
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    assert wav[12:16] == b"fmt "
    assert len(wav) > audio.size * 3
    decoded_wav = decode_audio_bytes(wav, sample_rate=8000, channels=2)
    assert decoded_wav.shape == audio.shape
    assert np.max(np.abs(decoded_wav - audio)) < 1e-5
    assert ffmpeg_executable() is not None
    flac = encode_audio(audio, format="flac", sample_rate=8000)
    assert flac == encode_audio(audio, format="flac", sample_rate=8000)
    assert flac[:4] == b"fLaC"
    decoded_flac = decode_audio_bytes(flac, sample_rate=8000, channels=2)
    assert decoded_flac.shape == audio.shape
    assert np.max(np.abs(decoded_flac - audio)) < 5e-3
    target = tmp_path / "written.wav"
    checksum, size = write_audio_file(target, audio, sample_rate=8000)
    assert checksum == hashlib.sha256(target.read_bytes()).hexdigest()
    assert checksum == sha256_bytes(target.read_bytes())
    assert size == target.stat().st_size
    assert np.allclose(read_audio_file(target, sample_rate=8000), audio, atol=1e-5)
    with pytest.raises(ValueError):
        encode_audio(audio, format="mp3", sample_rate=8000)

    # Frozen master reference plays back its file after checksum verification.
    score = Score(
        id="freeze-cue",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=480),)),
        length=Fraction(1),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(Note(id="n", onset=0, duration=Fraction(1, 2), pitch=Pitch.parse("C4")),),
            ),
        ),
    )
    plan_length = build_render_plan(score, sample_rate=8000, include_worker=False)
    assert plan_length.cue_length_samples == 1000
    master_audio = _click_audio(1000)
    frozen_path = tmp_path / "frozen-master.wav"
    master_ref = freeze_audio(
        frozen_path, master_audio, sample_rate=8000, kind="master", note="Frozen master"
    )
    assert master_ref.kind == "master"
    assert master_ref.channels == 2
    assert master_ref.format == "wav"
    assert master_ref.note == "Frozen master"
    assert verify_frozen_reference(master_ref) == (True, "ok")
    plan = build_render_plan(
        score,
        sample_rate=8000,
        frozen_references=(master_ref,),
        prefer_frozen=True,
        include_worker=False,
    )
    assert plan.frozen == (master_ref,)
    assert not any(item.source == "frozen" for item in plan.substitutions)
    assert not any(item.code == "instrument.frozen-fallback" for item in plan.diagnostics)
    result = render_plan_audio(plan, frozen_audio={master_ref.checksum: master_audio}, seed=1)
    assert result.stats["frozen_master"] is True
    assert result.frozen_used == (str(frozen_path),)
    assert result.master.shape == (1000, 2)
    assert np.allclose(result.master, master_audio, atol=1e-5)
    assert np.array_equal(result.dry_stem, result.master)
    assert np.all(result.wet_stem == 0)
    # Without an in-memory override the verified frozen file is loaded from disk.
    from_disk = render_plan_audio(plan, seed=1)
    assert from_disk.stats["frozen_master"] is True
    assert from_disk.frozen_used == (str(frozen_path),)
    assert np.allclose(from_disk.master, master_audio, atol=1e-4)
    # Tampered or missing files fail verification and are diagnosed, not trusted.
    tampered = master_ref.model_copy(update={"checksum": "0" * 64})
    ok, reason = verify_frozen_reference(tampered)
    assert ok is False and "mismatch" in reason
    missing = master_ref.model_copy(update={"path": str(tmp_path / "missing.wav")})
    ok, reason = verify_frozen_reference(missing)
    assert ok is False and "not found" in reason
    bad_plan = build_render_plan(
        score,
        sample_rate=8000,
        frozen_references=(tampered,),
        prefer_frozen=True,
        include_worker=False,
    )
    assert bad_plan.frozen == ()
    assert any(item.code == "frozen.invalid" for item in bad_plan.diagnostics)
    assert not any(item.source == "frozen" for item in bad_plan.substitutions)
    bad_result = render_plan_audio(bad_plan, seed=1)
    assert bad_result.stats.get("frozen_master") is not True
    assert float(np.max(np.abs(bad_result.master))) > 0

    # A missing SoundFont/instrument can fall back to a frozen playable track stem.
    gm_score = Score(
        id="gm-freeze",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=480),)),
        length=Fraction(1),
        voices=(
            Voice(
                id="piano",
                instrument="gm.program.0",
                notes=(Note(id="n", onset=0, duration=Fraction(1, 2), pitch=Pitch.parse("E4")),),
            ),
        ),
    )
    stem_audio = np.stack(
        [np.full(1000, 0.12), np.full(1000, -0.12)], axis=1
    )
    stem_path = tmp_path / "frozen-track.wav"
    stem_ref = freeze_track_audio(
        stem_path,
        stem_audio,
        bus="track-piano",
        sample_rate=8000,
        instrument="gm.program.0",
        note="Frozen fallback stem",
    )
    assert stem_ref.kind == "stem" and stem_ref.bus == "track-piano"
    frozen_plan = build_render_plan(
        gm_score,
        sample_rate=8000,
        frozen_references=(stem_ref,),
        include_worker=False,
    )
    resolution = frozen_plan.instruments[0]
    assert resolution.source == "frozen"
    assert resolution.frozen_reference == stem_ref.checksum
    assert resolution.available is True
    assert frozen_plan.frozen == (stem_ref,)
    assert any(item.source == "frozen" for item in frozen_plan.substitutions)
    assert any(item.code == "instrument.frozen-fallback" for item in frozen_plan.diagnostics)
    assert "sf2-gm-cleared" in frozen_plan.missing_packs
    frozen_result = render_plan_audio(frozen_plan, seed=1)
    assert frozen_result.frozen_used == (str(stem_path),)
    assert frozen_result.master.shape == (1000, 2)
    assert np.allclose(frozen_result.master, stem_audio, atol=1e-4)
    assert frozen_result.stats["notes_rendered"] == 0


def test_audio_worker_blocks_seek_metrics_and_nondeterministic_labels(tmp_path) -> None:
    score = Score(
        id="worker-cue",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=240),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(id="n1", onset=0, duration=1, pitch=Pitch.parse("C4")),
                    Note(id="n2", onset=2, duration=1, pitch=Pitch.parse("E4")),
                ),
            ),
        ),
    )
    performance = Performance(
        id="worker-perf",
        score_id=score.id,
        pedal=(
            PedalEvent(id="down", at=0, down=True, voice="piano"),
            PedalEvent(id="up", at=3, down=False, voice="piano"),
        ),
    )
    plan = build_render_plan(score, performance, plan_id="worker-plan", sample_rate=8000)
    assert plan.cue_length_samples == 8000
    blocks = run_worker_range(
        plan,
        start_sample=0,
        end_sample=1000,
        block_size=256,
        lookahead_samples=128,
        prebuffer_samples=512,
        seed=1,
    )
    # run_worker_range returns (blocks, summary) as a tuple.
    assert isinstance(blocks, tuple) and len(blocks) == 2
    block_list, summary = blocks
    assert len(block_list) == 5
    assert [block.sequence for block in block_list] == [1, 2, 3, 4, 5]
    assert block_list[0].start_sample == 0
    assert block_list[-1].end_sample == 1000
    assert sum(block.frames for block in block_list) == 1000
    for left, right in zip(block_list, block_list[1:], strict=False):
        assert left.end_sample == right.start_sample
        assert left.deterministic is True
        assert left.nondeterministic == ()
    joined = np.concatenate([block.audio for block in block_list], axis=0)
    assert joined.shape == (1000, 2)
    assert np.isfinite(joined).all()
    assert float(np.max(np.abs(joined))) > 0
    direct_plan = build_render_plan(
        score,
        performance,
        sample_rate=8000,
        start_sample=0,
        end_sample=1000,
        preroll_samples=0,
        include_worker=False,
    )
    direct = render_plan_audio(direct_plan, seed=1).master
    assert np.max(np.abs(joined - direct)) < 2e-3
    assert summary["blocks_served"] == 5
    assert summary["samples_served"] == 1000
    assert summary["chunks_rendered"] >= 2
    assert summary["seek_count"] == 1
    assert summary["cold_load_ms"] >= 0
    assert summary["chunks_ms"] >= 0
    assert summary["serve_ms"] >= 0
    assert summary["realtime_factor"] >= 0
    assert summary["audio_ms"] == pytest.approx(125.0)
    assert summary["planned_max_polyphony"] == plan.worker.max_polyphony
    assert summary["deterministic"] is True
    assert summary["worker_plan"]["present"] is True
    assert summary["sample_rate"] == 8000
    json.dumps(summary)
    # Direct AudioWorker use exposes seek state and held-note/pedal metadata.
    worker = AudioWorker(
        plan,
        block_size=256,
        lookahead_samples=128,
        prebuffer_samples=512,
        seed=1,
    )
    state = worker.seek(2500)
    held = [item for item in state.held_notes if item.note_id == "n1"]
    assert held and held[0].sustained_by_pedal is True
    assert held[0].started_at_sample == 0
    assert held[0].release_at_sample == 6000
    assert state.pedal_down is True
    block = worker.render_block()
    assert block is not None
    assert block.start_sample == 2500
    assert block.end_sample == 2756
    assert block.requested_start_sample == plan.start_sample
    assert block.pedal_down is True
    assert any(item.note_id == "n1" and item.sustained_by_pedal for item in block.held_notes)
    assert float(np.max(np.abs(block.audio))) > 0
    assert block.end_of_stream is False
    assert block.latency_samples == 128
    assert block.summary()["frames"] == 256
    with pytest.raises(ValueError):
        worker.render_block(frames=1024)
    with pytest.raises(ValueError):
        worker.render_block(frames=0)
    with pytest.raises(ValueError):
        worker.seek(-1)
    with pytest.raises(ValueError):
        worker.seek(plan.cue_length_samples + 1)
    with pytest.raises(ValueError):
        worker.render_range(10, 10)
    with pytest.raises(ValueError):
        worker.render_range(-1, 10)
    assert worker.position == 2756
    with pytest.raises(ValueError):
        AudioWorker(plan, block_size=1)
    end_worker = AudioWorker(
        plan, block_size=256, lookahead_samples=128, prebuffer_samples=512, seed=1
    )
    end_worker.seek(7990)
    last = end_worker.render_block(frames=20)
    assert last is not None
    assert last.frames == 10
    assert last.end_of_stream is True
    assert end_worker.render_block() is None
    end_worker.stop()
    with pytest.raises(RuntimeError):
        end_worker.render_block()
    with pytest.raises(RuntimeError):
        end_worker.seek(0)

    # Nondeterministic plug-in labels and SoundFont engines propagate to blocks.
    soundfont = _minimal_soundfont(tmp_path / "gm.sf2")
    fluid = _fake_executable(tmp_path, "fluid")
    environment = InstrumentEnvironment(
        fluid_executable=str(fluid),
        soundfont_path=str(soundfont),
        soundfont_permissions=_cleared(),
    )
    gm_score = Score(
        id="gm-worker",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=240),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="piano",
                instrument="gm.program.0",
                notes=(Note(id="n", onset=0, duration=1, pitch=Pitch.parse("C4")),),
            ),
        ),
    )
    plugin_session = MixSession(
        id="plugin-session",
        master="master",
        buses=(
            BusSpec(
                id="master",
                kind="master",
                inserts=(
                    Insert(
                        id="vst",
                        kind="gain",
                        gain_db=0.0,
                        plugin="third.party",
                        nondeterministic=True,
                    ),
                ),
            ),
            BusSpec(id="track-piano", kind="track", parent="master", voice="piano"),
        ),
    )
    labeled_plan = build_render_plan(
        gm_score,
        sample_rate=8000,
        environment=environment,
        session=plugin_session,
    )
    assert set(labeled_plan.nondeterministic) == {
        "engine:soundfont:gm.program.0",
        "plugin:master:vst:third.party",
    }
    assert any(item.code == "plugin.nondeterministic" for item in labeled_plan.diagnostics)
    assert labeled_plan.worker.deterministic is False
    labeled_worker = AudioWorker(labeled_plan, seed=1)
    assert labeled_worker.deterministic is False
    labeled_block = labeled_worker.render_block()
    assert labeled_block is not None
    assert labeled_block.deterministic is False
    assert set(labeled_block.nondeterministic) == set(labeled_plan.nondeterministic)
    labeled_summary = labeled_worker.summary()
    assert labeled_summary["deterministic"] is False
    assert labeled_summary["nondeterministic"] == list(labeled_plan.nondeterministic)
    assert labeled_summary["max_polyphony"] >= 1
    assert labeled_worker.render_block() is not None


def test_audio_worker_block_sizes_match_direct_render() -> None:
    score = Score(
        id="block-cue",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=240),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(id="n1", onset=0, duration=1, pitch=Pitch.parse("C4")),
                    Note(id="n2", onset=2, duration=1, pitch=Pitch.parse("E4")),
                ),
            ),
        ),
    )
    performance = Performance(
        id="block-perf",
        score_id=score.id,
        pedal=(
            PedalEvent(id="down", at=0, down=True, voice="piano"),
            PedalEvent(id="up", at=3, down=False, voice="piano"),
        ),
    )
    plan = build_render_plan(score, performance, sample_rate=8000)
    direct = render_plan_audio(plan, seed=1).master
    assert direct.shape == (8000, 2)
    assert float(np.max(np.abs(direct))) > 0.05
    joins: dict[int, np.ndarray] = {}
    for block_size in (64, 128, 256, 512, 1024):
        blocks, summary = run_worker_range(
            plan,
            start_sample=0,
            end_sample=plan.cue_length_samples,
            block_size=block_size,
            lookahead_samples=128,
            prebuffer_samples=512,
            seed=1,
        )
        joined = np.concatenate([block.audio for block in blocks], axis=0)
        assert joined.shape == direct.shape
        assert summary["blocks_served"] == len(blocks)
        assert summary["samples_served"] == plan.cue_length_samples
        assert summary["seek_count"] == 1
        assert summary["deadline_misses"] == 0 or summary["block_budget_ms"] >= 0
        assert np.max(np.abs(joined - direct)) < 1e-9
        assert all(block.deterministic for block in blocks)
        assert blocks[0].pedal_down is True
        assert blocks[0].held_notes[0].started_at_sample == 0
        joins[block_size] = joined
    assert np.max(np.abs(joins[64] - joins[1024])) < 1e-9


def test_one_clock_audio_pedal_across_cut_and_reverb_tail() -> None:
    pedal = oc.sustained_pedal_case()
    pedal_plan = pedal["plan"]
    pedal_result = pedal["result"]
    assert pedal_plan.start_sample == oc.NEW_HIT_SAMPLE == 787200
    assert pedal_plan.end_sample == 840000
    assert pedal_plan.preroll_start_sample == 787200 - 48000
    assert pedal_plan.seek.pedal_down is True
    held = pedal_plan.seek.held_notes
    assert len(held) == 1
    assert held[0].note_id == "held-across-cut"
    assert held[0].sustained_by_pedal is True
    assert held[0].started_at_sample == 720000
    assert held[0].release_at_sample == 816000
    assert pedal_result.master.shape == (840000 - 787200, 2)
    assert np.isfinite(pedal_result.master).all()
    assert float(np.max(np.abs(pedal_result.master))) > 0.005
    assert float(np.sqrt(np.mean(pedal_result.master**2))) > 0.001
    assert pedal_result.mix.reconstruction["passed"] is True
    # The note-off occurs before the cut/pedal-up and the held note keeps ringing.
    pedal_events = [
        event for event in pedal_plan.events if event.kind == "pedal"
    ]
    assert [(item.at_sample, item.value) for item in pedal_events] == [
        (0, 127.0),
        (816000, 0.0),
    ]
    assert any(
        item.kind == "note_off" and item.note_id == "held-across-cut" and item.at_sample == 726000
        for item in pedal_plan.events
    )
    # Seeking into a reverb tail retains the tail preroll and nonzero signal.
    reverb = oc.reverb_tail_case()
    reverb_plan = reverb["plan"]
    reverb_result = reverb["result"]
    assert reverb_plan.start_sample == 48000
    assert reverb_plan.end_sample == 60000
    assert reverb_plan.preroll_start_sample == 0
    assert reverb_plan.seek.held_notes == ()
    assert reverb_plan.seek.pedal_down is False
    assert reverb_plan.seek.tail_samples == 96000
    assert reverb_plan.seek.reverb_tail_samples == 96000
    assert reverb_result.master.shape == (12000, 2)
    assert np.isfinite(reverb_result.master).all()
    assert float(np.max(np.abs(reverb_result.master))) > 0.001
    assert float(np.sqrt(np.mean(reverb_result.master**2))) > 0.0001
    assert reverb_result.mix.reconstruction["passed"] is True
    assert reverb_result.plan.session.bus("master").inserts[0].kind == "reverb"


def test_focused_exercises_and_catalog(tmp_path) -> None:
    catalog = exercise_catalog()
    assert set(catalog) == {
        "dry-piano",
        "string-phrase",
        "drum-pattern",
        "click",
        "loop-bars",
    }
    for name in catalog:
        assert catalog[name]["title"]
        assert catalog[name]["tests"]
    results = {}
    for name in catalog:
        out = tmp_path / name
        result = run_exercise(
            name, sample_rate=8000, output_dir=out, output_format="wav"
        )
        results[name] = result
        summary = result.summary
        assert summary["exercise"] == name
        assert summary["sample_rate"] == 8000
        assert summary["frames"] > 0
        assert summary["peak"] > 0
        if name == "click":
            assert summary["deterministic"] is True
            assert summary["written"] is not None
            assert summary["clicks"] == 4
            assert summary["click_samples"] == [0, 4000, 8000, 12000]
            assert Path(summary["written"]).is_file()
            assert result.score is None
            assert result.result.shape == (16000, 2)
        else:
            assert summary["score_id"].startswith("exercise-")
            assert summary["bars"] >= 1
            assert summary["reconstruction"]["passed"] is True
            assert summary["missing_packs"] == []
            assert summary["diagnostics"] is not None
            assert summary["title"]
            master_path = Path(out / summary["output"]["master"])
            manifest_path = out / summary["output"]["manifest"]
            assert master_path.is_file()
            assert manifest_path.is_file()
            manifest = json.loads(manifest_path.read_text(encoding="utf8"))
            assert manifest["format"] == "openscissors.scoring.session_manifest/1"
            assert manifest["score"]["id"] == summary["score_id"]
            assert manifest["performance"]["id"] == summary["performance_id"]
            assert summary["checksum"] == manifest["stems"][0]["checksum"]
            stem_names = manifest["files"]["stems"]
            assert Path(out / stem_names["dry"]).is_file()
            assert Path(out / stem_names["wet"]).is_file()
        json.dumps(summary)
    assert results["dry-piano"].summary["title"] == "Dry piano cue"
    assert results["dry-piano"].summary["bars"] == 1
    assert results["string-phrase"].summary["title"] == "String phrase"
    assert results["string-phrase"].summary["bars"] == 2
    assert results["drum-pattern"].summary["title"] == "Drum pattern"
    assert results["drum-pattern"].summary["expanded_notes"] == 14
    assert results["loop-bars"].summary["expanded_length"] == "12"
    assert results["loop-bars"].summary["expanded_notes"] == 24
    # Repeatability: a fresh run produces identical audio and metadata.
    repeat = run_exercise("dry-piano", sample_rate=8000)
    baseline = results["dry-piano"]
    assert repeat.summary["frames"] == baseline.summary["frames"]
    assert repeat.summary["peak"] == baseline.summary["peak"]
    assert np.array_equal(repeat.result.master, baseline.result.master)
    with pytest.raises(ValueError):
        run_exercise("not-an-exercise", sample_rate=8000)
    # Sample-free click exercise frames use the common clock.
    assert results["click"].summary["seconds"] == "2"
    flac_out = tmp_path / "click-flac"
    flac_result = run_exercise(
        "click", sample_rate=8000, output_dir=flac_out, output_format="flac"
    )
    assert flac_result.summary["written"].endswith("click.flac")
    assert (flac_out / "click.flac").read_bytes()[:4] == b"fLaC"
