"""Tests for scoring records, the one clock, locks, reflow and beat origins."""

from __future__ import annotations

from fractions import Fraction

import pytest

from openscissors.model import Asset, Clip, Observation, Project, Sequence, Track
from openscissors.scoring import one_clock as oc
from openscissors.scoring.beats import (
    AuthoredBeat,
    ObservedBeat,
    authored_beat_grid,
    authored_beat_location,
    compare_beat_grids,
    observed_beat_location,
)
from openscissors.scoring.clock import (
    MusicalClock,
    TempoEvent,
    TempoMap,
)
from openscissors.scoring.models import (
    Note,
    NotePerformance,
    Performance,
    Pitch,
    Score,
    Voice,
    expand_repeats,
)
from openscissors.scoring.reflow import (
    Lock,
    PictureMove,
    apply_picture_moves,
    apply_reflow,
    evaluate_reflow_candidate,
    resolve_locks,
)
from openscissors.timing import FrameRange


def test_score_performance_roundtrip_and_strictness() -> None:
    score, performance = oc.build_original_score(), Performance(
        id="perf-roundtrip",
        score_id="one-clock-cue",
        notes=(
            NotePerformance(
                note_id="grid-1",
                timing_offset=Fraction(-1, 240),
                duration_ratio=1.02,
                velocity=82,
                vibrato=None,
                manual_timing=True,
            ),
        ),
    )
    score_json = score.model_dump_json()
    performance_json = performance.model_dump_json()
    restored_score = Score.model_validate_json(score_json)
    restored_performance = Performance.model_validate_json(performance_json)
    assert restored_score == score
    assert restored_performance == performance
    assert restored_score.tempo == score.tempo
    assert restored_score.meter == score.meter
    assert restored_score.voices[0].notes[0].onset == Fraction(0)
    with pytest.raises(ValueError):
        Score.model_validate({**score.model_dump(), "unknown": 1})
    with pytest.raises(ValueError):
        Pitch(step="C", octave=4, cents=float("nan"))
    with pytest.raises(ValueError):
        Voice(id="v", notes=(Note(id="n", onset=0, duration=0, pitch=Pitch.parse("C4")),))
    with pytest.raises(ValueError):
        Note(id="bad", onset=0, duration=1, pitch=Pitch.parse("C4"), is_rest=True)
    with pytest.raises(ValueError):
        Performance(id="p", score_id="one-clock-cue", notes=(
            NotePerformance(note_id="grid-1"),
            NotePerformance(note_id="grid-1"),
        ))


def test_original_sixteen_bar_one_clock_exact_values() -> None:
    score = oc.build_original_score()
    clock = oc.original_clock()
    assert len(score.meter.bars_until(score.length)) == 16
    assert score.length == Fraction(64)
    bar9 = clock.bar_time_point(9)
    assert bar9.start_position == Fraction(32)
    assert bar9.start_seconds == Fraction(16)
    assert bar9.start_frame == 480
    assert bar9.start_sample == 768000
    ending = clock.position_time_point(Fraction(64))
    assert ending.seconds == Fraction(32)
    assert ending.frame == 960
    assert ending.sample == 1536000
    assert ending.frame == 32 * 30
    assert ending.sample == 32 * 48000
    assert clock.position_sample(Fraction(32)) == 768000
    assert clock.position_frame(Fraction(32)) == 480
    # Grid expansion and string entrance are bound to the same bar-9 clock point.
    assert score.voices[0].notes[8].id == "grid-expansion"
    assert score.voices[0].notes[8].onset == Fraction(32)
    assert score.voices[1].notes[0].id == "string-entrance"
    assert score.voices[1].notes[0].onset == Fraction(32)
    assert clock.position_sample(score.voices[1].notes[0].onset) == 768000


def test_tempo_change_vs_pickup_rewrite_and_preservation() -> None:
    result = oc.compare_tempo_and_pickup()
    tempo = result["tempo_change"]
    pickup = result["pickup_rewrite"]
    assert tempo["valid"] is True
    assert tempo["conflicts"] == []
    assert tempo["metrics"]["hit_frame"] == oc.NEW_HIT_FRAME == 492
    assert tempo["metrics"]["hit_sample"] == oc.NEW_HIT_SAMPLE == 787200
    assert tempo["metrics"]["endpoint_frame"] == oc.ENDPOINT_FRAME == 960
    assert tempo["metrics"]["endpoint_sample"] == oc.ENDPOINT_SAMPLE == 1536000
    assert tempo["metrics"]["first_half_seconds"] == "82/5"
    assert tempo["metrics"]["second_half_seconds"] == "78/5"
    clock = oc.tempo_candidate_clock()
    assert clock.seconds_at(Fraction(32)) == Fraction(82, 5)
    assert clock.seconds_at(Fraction(64)) == Fraction(32)
    assert clock.position_frame(Fraction(32)) == 492
    assert clock.position_sample(Fraction(32)) == 787200
    assert clock.position_frame(Fraction(64)) == 960
    assert clock.position_sample(Fraction(64)) == 1536000
    # The new hit is 12 frames / 19200 samples later than the original.
    assert 492 - 480 == 12
    assert 787200 - 768000 == 12 * 1600
    # Preserved manual and musical objects.
    assert tempo["preserved"]["dynamics_preserved"] is True
    assert [row["marking"] for row in tempo["preserved"]["violin_dynamics"]] == ["p", "f"]
    assert [row["position"] for row in tempo["preserved"]["violin_dynamics"]] == ["32", "48"]
    assert result["manual_animation_curve_unchanged"] is True
    assert result["microphone_timing_unchanged"] is True
    assert tempo["apply"]["applied"] is True
    # Pickup rewrite keeps the bar-relative content and moves the hit too, but
    # it also moves the content endpoint unless the ending is left conflicting.
    assert pickup["valid"] is False
    assert pickup["metrics"]["hit_frame"] == 492
    assert pickup["metrics"]["hit_sample"] == 787200
    assert pickup["metrics"]["endpoint_sample"] == 1555200
    assert pickup["metrics"]["pickup"] == "4/5"
    assert any(conflict["kind"] == "dual_anchor" for conflict in pickup["conflicts"])
    assert pickup["strict_apply"]["rejected"] is True
    assert pickup["unresolved_apply"]["applied"] is True
    assert set(pickup["unresolved_apply"]["locks_marked_unresolved"]) == {
        "lock-ending",
        "lock-ending-picture",
    }
    # Preview against the old clock exposes the link mismatch before applying.
    preview = result["old_clock_preview"]
    assert preview["valid"] is False
    assert any(conflict["kind"] == "link_mismatch" for conflict in preview["conflicts"])
    assert preview["conflicts"][0]["resolution"] == "follow_picture"
    assert preview["preserved"]["manual_animation_curve"] == [
        oc.manual_curve().model_dump(mode="json")
    ]
    assert result["preserved_objects"]["manual_curve"]["keys"][2]["frame"] == 492
    assert result["preserved_objects"]["microphone_timing"]["timeline_start_frame"] == 0


def test_locks_resolution_conflicts_and_unresolved_application() -> None:
    origin = oc.original_clock()
    baseline = resolve_locks(oc.base_locks(), origin)
    assert baseline.valid is True
    assert not baseline.conflicts
    moved = oc.moved_cut_locks()
    assert next(lock for lock in moved if lock.id == "lock-cut").frame == 492
    assert next(lock for lock in oc.base_locks() if lock.id == "lock-cut").frame == 480
    old = resolve_locks(moved, origin)
    assert not old.valid
    conflict = old.conflicts[0]
    assert conflict.kind == "link_mismatch"
    assert conflict.object == "string_entrance"
    assert conflict.follow == "picture"
    assert conflict.proposed is not None
    assert conflict.proposed.frame == 492
    candidate = evaluate_reflow_candidate(
        "old-clock",
        "conflicting link",
        origin,
        moved,
        score=oc.build_original_score(),
        source_score=oc.build_original_score(),
        baseline=baseline,
        manual_curves=(oc.manual_curve(),),
        microphone_timing=(oc.microphone_timing(),),
    )
    assert candidate.valid is False
    with pytest.raises(ValueError):
        apply_reflow(candidate)
    application = apply_reflow(candidate, allow_unresolved=True)
    assert application.applied is True
    assert len(application.unresolved) == 1
    assert next(lock for lock in application.locks if lock.id == "lock-string").unresolved is True
    assert candidate.preserved.dynamics_preserved is True
    assert candidate.preserved.manual_animation_curve == (oc.manual_curve(),)
    assert candidate.preserved.microphone_timing == (oc.microphone_timing(),)
    # Dual anchors on the same object conflict and stay unresolved.
    demo = oc.conflicting_anchor_demo()
    assert demo["valid"] is False
    assert demo["conflicts"][0]["kind"] == "dual_anchor"
    assert demo["unresolved_count"] == 1
    assert set(demo["unresolved_lock_ids"]) == {
        "lock-hit-picture",
        "lock-hit-musical",
    }
    assert demo["strict_error"]
    # Picture moves are pure and reject missing objects.
    with pytest.raises(ValueError):
        apply_picture_moves(oc.base_locks(), (PictureMove(object="missing", delta_frames=1),))


def test_two_way_linked_lock_and_offset_seconds() -> None:
    clock = MusicalClock(fps=Fraction(30), sample_rate=48000)
    locks = (
        Lock.picture("p-cut", "cut", 60),
        Lock.linked(
            "follows-musical",
            "voiceover",
            Fraction(3),
            frame=60,
            follow="musical",
            offset_seconds=Fraction(1, 1),
        ),
    )
    # Picture 2s; musical 3 quarters = 1.5s + offset 1s = 2.5s -> mismatch.
    analysis = resolve_locks(locks, clock)
    assert len(analysis.conflicts) == 1
    assert analysis.conflicts[0].follow == "musical"
    assert analysis.conflicts[0].proposed is not None
    assert analysis.conflicts[0].proposed.anchor == "musical"
    # A matching offset resolves without conflict.
    matched = (
        Lock.picture("p-cut", "cut", 60),
        Lock.linked(
            "follows-musical",
            "voiceover",
            Fraction(6),
            frame=60,
            follow="musical",
            offset_seconds=Fraction(1, 1),
        ),
    )
    resolved = resolve_locks(matched, clock)
    assert resolved.valid
    assert resolved.resolutions[1].anchor.seconds == Fraction(3)


def test_seven_eight_pickup_repeat_and_ntsc_rounding() -> None:
    case = oc.meter_repeat_pickup_case()
    score = case["score"]
    clock = case["clock"]
    assert clock.fps == Fraction(30000, 1001)
    assert score.meter.pickup == Fraction(1, 2)
    assert score.meter.changes[0].numerator == 7
    assert score.meter.changes[0].denominator == 8
    points = {point.bar: point for point in case["bar_points"]}
    assert points[0].pickup is True
    assert points[0].start_position == 0
    assert points[0].end_position == Fraction(1, 2)
    assert points[1].start_position == Fraction(1, 2)
    assert points[2].start_position == Fraction(4)
    assert points[3].start_position == Fraction(15, 2)
    assert points[4].start_position == Fraction(11)
    # 30000/1001 fps and exact boundary rounding to the nearest frame/sample,
    # with no drift accumulated across bars.
    clock_ntsc = MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=Fraction(30000, 1001),
        sample_rate=48000,
    )
    seconds = Fraction(4) * 60 / 120  # bar 2 start at 2 seconds
    assert clock_ntsc.bar_start_seconds(2) == seconds
    assert clock_ntsc.bar_start_frame(2) == round(seconds * Fraction(30000, 1001))
    assert clock_ntsc.bar_start_frame(2) == 60
    assert clock_ntsc.bar_start_sample(2) == 96000
    assert points[2].start_sample == 96000
    assert case["expansion"].length == Fraction(43, 2)
    assert case["expanded_seconds"] == Fraction(43, 4)
    assert case["expanded_frame"] == round(Fraction(43, 4) * Fraction(30000, 1001))
    # Exact repeat expansion repeats the two-bar segment.
    expanded = expand_repeats(score)
    ids = [note.id for note in expanded.notes]
    assert len(ids) == len(set(ids))
    assert len([item for item in expanded.notes if not item.is_rest]) == 6
    assert expanded.length == Fraction(43, 2)
    # Authored beats are labeled with authored provenance and exact positions.
    authored = case["authored_beats"]
    assert all(item["kind"] == "authored" for item in authored)
    assert authored[0]["bar"] == 0
    assert authored[0]["position"] == "0"
    assert authored[1]["bar"] == 1
    assert authored[1]["position"] == "1/2"
    half = Fraction(1, 2) * 60 / 120
    assert round(half * Fraction(30000, 1001)) == authored[1]["frame"]


def test_authored_and_observed_beats_stay_distinct() -> None:
    clock = MusicalClock()
    authored = AuthoredBeat(position=Fraction(1), bar=1, beat=2, label="bar 1 beat 2")
    location = authored_beat_location(authored, clock)
    assert location.kind == "authored"
    assert location.position == Fraction(1)
    assert location.frame == 15
    assert location.sample == 24000
    assert location.asset is None
    asset = Asset(id="beat-rec", path="beat.wav", duration=Fraction(4), streams=("audio",))
    clip = Clip(id="clip-beat", asset="beat-rec", span=FrameRange(start=0, end=120), source_in=Fraction(0))
    track = Track(id="audio-1", kind="audio", clips=(clip,))
    sequence = Sequence(id="main", fps=Fraction(30), sample_rate=48000, tracks=(track,))
    observation = Observation(
        id="obs-beat", kind="beat", asset="beat-rec", start=Fraction(14, 30)
    )
    project = Project(
        assets=(asset,), sequences=(sequence,), observations=(observation,)
    )
    observed = ObservedBeat.from_observation(observation)
    observed_location = observed_beat_location(project, observed)
    assert observed_location.kind == "observed"
    assert observed_location.position is None
    assert observed_location.bar is None
    assert observed_location.frame == 14
    assert observed_location.sample == 22400
    assert observed_location.asset == "beat-rec"
    with pytest.raises(ValueError):
        authored_beat_location(observed, clock)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        observed_beat_location(project, authored)  # type: ignore[arg-type]
    comparison = compare_beat_grids(
        authored_beat_grid(clock.meter, Fraction(4))[:2],
        (observed,),
        project,
        tolerance_seconds=Fraction(1, 20),
    )
    assert comparison["observed_remains_source_bound"] is True
    assert comparison["authored_count"] == 2
    assert comparison["observed_count"] == 1
    rows = comparison["rows"]
    assert rows[1]["drift_seconds"] == "-1/30"
    assert rows[1]["drift_samples"] == -1600
    assert rows[1]["within_tolerance"] is True
    assert rows[1]["nearest_observed"]["position"] is None


def test_tempo_ramp_exact_integration_and_one_clock_evidence_json() -> None:
    from openscissors.scoring.clock import TempoRamp

    tempo = TempoMap(
        events=(
            TempoEvent(at=0, bpm=120, ramp=TempoRamp(end_at=4, end_bpm=60)),
        )
    )
    # Linear seconds-per-quarter from 0.5 to 1.0 over 4 quarters -> 3 seconds.
    assert tempo.seconds_at(Fraction(4)) == Fraction(3)
    recovered = tempo.position_at_seconds(tempo.seconds_at(Fraction(5, 2)))
    assert abs(float(recovered) - 2.5) < 0.01
    assert abs(float(tempo.seconds_at(recovered)) - float(tempo.seconds_at(Fraction(5, 2)))) < 0.01
    midpoint = tempo.position_at_seconds(Fraction(3, 2))
    assert abs(float(midpoint) - 2.3245553203) < 0.01
    evidence = oc.one_clock_evidence()
    assert evidence["original"]["bar9_frame"] == 480
    assert evidence["original"]["bar9_sample"] == 768000
    assert evidence["original"]["cue_length_samples"] == 1536000
    assert evidence["cut_move"]["new_hit_sample"] == 787200
    assert evidence["cut_move"]["endpoint_sample"] == 1536000
    assert evidence["comparison"]["tempo_change"]["valid"] is True
    assert evidence["comparison"]["pickup_rewrite"]["valid"] is False
    assert evidence["conflicting_anchors"]["unresolved_count"] == 1
    assert evidence["seven_eight_pickup"]["expanded_length"] == "43/2"
    import json

    assert json.loads(json.dumps(evidence)) == evidence
