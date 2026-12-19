"""One-clock acceptance scenario for scoring-to-picture.

The cue model uses rational quarter-note positions, a meter map and a tempo
map.  Both the authored musical grid and the picture timeline are expressed on
that single clock; frames and samples are rounded only at output boundaries.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from .beats import authored_beat_grid, authored_beat_location
from .clock import (
    BarTimePoint,
    MeterChange,
    MeterMap,
    MusicalClock,
    TempoEvent,
    TempoMap,
)
from .models import (
    BusSpec,
    Dynamic,
    Insert,
    MixSession,
    Note,
    PedalEvent,
    Performance,
    Pitch,
    Repeat,
    Score,
    Section,
    Voice,
    expand_repeats,
)
from .reflow import (
    Lock,
    LockAnalysis,
    ManualCurve,
    ManualCurveKey,
    MicrophoneTiming,
    PictureMove,
    ReflowCandidate,
    apply_picture_moves,
    apply_reflow,
    evaluate_reflow_candidate,
    resolve_locks,
)
from .render import build_render_plan, render_plan_audio

__all__ = [
    "BAR9_FRAME",
    "BAR9_POSITION",
    "BAR9_SAMPLE",
    "BAR_SECONDS",
    "CUE_SECONDS",
    "CUT_SHIFT_FRAMES",
    "ENDPOINT_FRAME",
    "ENDPOINT_SAMPLE",
    "ENDPOINT_SECONDS",
    "FIRST_HALF_SECONDS",
    "NEW_HIT_FRAME",
    "NEW_HIT_SAMPLE",
    "NEW_HIT_SECONDS",
    "SECOND_HALF_SECONDS",
    "base_locks",
    "build_original_score",
    "build_pickup_candidate",
    "build_tempo_candidate",
    "compare_tempo_and_pickup",
    "conflicting_anchor_demo",
    "manual_curve",
    "meter_repeat_pickup_case",
    "microphone_timing",
    "moved_cut_locks",
    "one_clock_evidence",
    "original_clock",
    "reverb_tail_case",
    "sustained_pedal_case",
    "tempo_candidate_clock",
]

ORIGINAL_BARS = 16
FPS = Fraction(30)
SAMPLE_RATE = 48000
BPM = Fraction(120)
BAR_QUARTERS = Fraction(4)
BAR_SECONDS = Fraction(2)
BAR9_POSITION = Fraction(32)
BAR9_FRAME = 480
BAR9_SAMPLE = 768000
CUT_SHIFT_FRAMES = 12
FIRST_HALF_SECONDS = Fraction(164, 10)  # 16.4
SECOND_HALF_SECONDS = Fraction(156, 10)  # 15.6
NEW_HIT_SECONDS = FIRST_HALF_SECONDS
NEW_HIT_FRAME = 492  # 16.4 * 30
NEW_HIT_SAMPLE = 787200  # 16.4 * 48000
CUE_SECONDS = Fraction(32)
ENDPOINT_SECONDS = CUE_SECONDS
ENDPOINT_FRAME = 960
ENDPOINT_SAMPLE = 1536000
FIRST_HALF_BPM = Fraction(4800, 41)
SECOND_HALF_BPM = Fraction(1600, 13)


def build_original_score() -> Score:
    """16 bars of 4/4 at 120 BPM from frame 0 (32 seconds)."""
    grid_notes: list[Note] = []
    for bar in range(1, ORIGINAL_BARS + 1):
        onset = Fraction((bar - 1) * 4)
        note_id = "grid-expansion" if bar == 9 else f"grid-{bar}"
        step = "C" if bar % 2 else "G"
        grid_notes.append(
            Note(
                id=note_id,
                onset=onset,
                duration=Fraction(1),
                pitch=Pitch(step=step, octave=3),
                velocity=80,
            )
        )
    strings = Voice(
        id="strings",
        name="Strings",
        instrument="osc.strings",
        clef="treble",
        notes=(
            Note(
                id="string-entrance",
                onset=BAR9_POSITION,
                duration=Fraction(32),
                pitch=Pitch(step="C", octave=5),
                velocity=90,
                articulations=("sustain",),
            ),
        ),
    )
    violin = Voice(
        id="violin",
        name="Violin",
        instrument="osc.violin",
        clef="treble",
        notes=(
            Note(
                id="violin-a",
                onset=Fraction(32),
                duration=Fraction(16),
                pitch=Pitch(step="E", octave=5),
                velocity=84,
            ),
            Note(
                id="violin-b",
                onset=Fraction(48),
                duration=Fraction(16),
                pitch=Pitch(step="G", octave=5),
                velocity=94,
            ),
        ),
    )
    return Score(
        id="one-clock-cue",
        title="One clock cue",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=BPM),)),
        length=Fraction(64),
        voices=(
            Voice(
                id="grid",
                name="Grid expansion",
                instrument="osc.piano",
                clef="treble",
                notes=tuple(grid_notes),
            ),
            strings,
            violin,
        ),
        dynamics=(
            Dynamic(id="dyn-violin-p", at=Fraction(32), marking="p", voice="violin"),
            Dynamic(id="dyn-violin-f", at=Fraction(48), marking="f", voice="violin"),
        ),
        sections=(
            Section(id="first-half", name="First half", start_bar=1, end_bar=9),
            Section(id="second-half", name="Second half", start_bar=9, end_bar=17),
        ),
    )


def original_clock() -> MusicalClock:
    return MusicalClock(
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=BPM),)),
        fps=FPS,
        sample_rate=SAMPLE_RATE,
    )


def tempo_candidate_clock() -> MusicalClock:
    """Clock refitting tempo around bar 9 while keeping the ending fixed."""
    return MusicalClock(
        meter=MeterMap(),
        tempo=TempoMap(
            events=(
                TempoEvent(at=Fraction(0), bpm=FIRST_HALF_BPM),
                TempoEvent(at=BAR9_POSITION, bpm=SECOND_HALF_BPM),
            )
        ),
        fps=FPS,
        sample_rate=SAMPLE_RATE,
    )


def build_tempo_candidate() -> Score:
    original = build_original_score()
    clock = tempo_candidate_clock()
    return original.model_copy(
        update={
            "tempo": clock.tempo,
            "source": original.source.model_copy(update={"kind": "edited"}),
        }
    )


def build_pickup_candidate() -> Score:
    """Rewrite pickup by 0.8 quarter (12 frames at 120 BPM, bar-relative kept)."""
    from .reflow import rewrite_pickup

    return rewrite_pickup(build_original_score(), Fraction(4, 5))


def pickup_candidate_clock() -> MusicalClock:
    score = build_pickup_candidate()
    return MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=FPS,
        sample_rate=SAMPLE_RATE,
    )


def base_locks() -> tuple[Lock, ...]:
    return (
        Lock.picture("lock-cut", "cut", BAR9_FRAME, name="Picture cut"),
        Lock.musical(
            "lock-grid",
            "grid_expansion",
            BAR9_POSITION,
            name="Grid expansion at bar 9",
        ),
        Lock.linked(
            "lock-string",
            "string_entrance",
            BAR9_POSITION,
            picture_lock="lock-cut",
            follow="picture",
            name="String entrance follows the picture cut",
        ),
        Lock.musical("lock-ending", "ending", Fraction(64), name="Cue ending"),
        Lock.picture("lock-ending-picture", "ending", ENDPOINT_FRAME, name="Ending frame"),
    )


def moved_cut_locks() -> tuple[Lock, ...]:
    return apply_picture_moves(
        base_locks(),
        (PictureMove(object="cut", delta_frames=CUT_SHIFT_FRAMES),),
    )


def pickup_moved_locks() -> tuple[Lock, ...]:
    """Moved cut plus content-relative locks shifted by the pickup delta."""
    delta = Fraction(4, 5)
    result: list[Lock] = []
    for lock in moved_cut_locks():
        if lock.kind == "musical_position" and lock.position is not None:
            result.append(lock.model_copy(update={"position": lock.position + delta}))
        elif lock.kind == "link" and lock.position is not None:
            result.append(lock.model_copy(update={"position": lock.position + delta}))
        else:
            result.append(lock)
    return tuple(result)


def manual_curve() -> ManualCurve:
    return ManualCurve(
        id="curve-camera",
        object="camera_zoom",
        label="Hand keyed camera zoom",
        keys=(
            ManualCurveKey(frame=0, value=1.0),
            ManualCurveKey(frame=240, value=1.12),
            ManualCurveKey(frame=NEW_HIT_FRAME, value=1.35),
            ManualCurveKey(frame=ENDPOINT_FRAME, value=1.0),
        ),
    )


def microphone_timing() -> MicrophoneTiming:
    return MicrophoneTiming(
        id="mic-vo",
        track="vo-main",
        timeline_start_frame=0,
        source_in_seconds=Fraction(1, 10),
        offset_seconds=Fraction(0),
        manual=True,
        label="Manual hand-synced microphone take",
    )


def _anchor_payload(analysis: LockAnalysis) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in analysis.resolutions:
        rows.append(
            {
                "lock": item.lock,
                "object": item.object,
                "kind": item.kind,
                "status": item.status,
                "unresolved": item.unresolved,
                "anchor": item.anchor.model_dump(mode="json"),
            }
        )
    return rows


def _conflict_payload(candidate: ReflowCandidate) -> list[dict[str, Any]]:
    return [conflict.summary() for conflict in candidate.conflicts]


def _candidate_metrics(candidate: ReflowCandidate) -> dict[str, Any]:
    metrics = dict(candidate.metrics)
    metrics["valid"] = candidate.valid
    metrics["changes"] = [item.model_dump(mode="json") for item in candidate.changes]
    return metrics


def compare_tempo_and_pickup() -> dict[str, Any]:
    """Preview tempo-refit and pickup-rewrite candidates after the 12-frame cut move."""
    original = build_original_score()
    origin_clock = original_clock()
    baseline = resolve_locks(base_locks(), origin_clock)
    curves = (manual_curve(),)
    mics = (microphone_timing(),)
    moved = moved_cut_locks()

    # Preview with the old clock still in force: the link conflict is visible.
    old_clock_preview = evaluate_reflow_candidate(
        "old-clock-preview",
        "Moved cut evaluated against the original 120 BPM clock",
        origin_clock,
        moved,
        score=original,
        source_score=original,
        baseline=baseline,
        manual_curves=curves,
        microphone_timing=mics,
        metrics={"candidate_kind": "preview"},
    )

    tempo_clock = tempo_candidate_clock()
    tempo_score = build_tempo_candidate()
    tempo_candidate = evaluate_reflow_candidate(
        "tempo-refit",
        "Refit tempo at bar 9: first 8 bars 16.4s, last 8 bars 15.6s, ending fixed",
        tempo_clock,
        moved,
        score=tempo_score,
        source_score=original,
        baseline=baseline,
        manual_curves=curves,
        microphone_timing=mics,
        metrics={
            "candidate_kind": "tempo_change",
            "first_half_seconds": str(FIRST_HALF_SECONDS),
            "second_half_seconds": str(SECOND_HALF_SECONDS),
            "hit_frame": tempo_clock.position_frame(BAR9_POSITION),
            "hit_sample": tempo_clock.position_sample(BAR9_POSITION),
            "endpoint_frame": tempo_clock.position_frame(Fraction(64)),
            "endpoint_sample": tempo_clock.position_sample(Fraction(64)),
        },
    )

    pickup_clock = pickup_candidate_clock()
    pickup_score = build_pickup_candidate()
    pickup_candidate = evaluate_reflow_candidate(
        "pickup-rewrite",
        "Rewrite pickup by 0.8 quarter; hit moves 12 frames but ending also shifts",
        pickup_clock,
        pickup_moved_locks(),
        score=pickup_score,
        source_score=original,
        baseline=baseline,
        manual_curves=curves,
        microphone_timing=mics,
        metrics={
            "candidate_kind": "pickup_rewrite",
            "pickup": str(pickup_score.meter.pickup),
            "hit_frame": pickup_clock.bar_start_frame(9),
            "hit_sample": pickup_clock.bar_start_sample(9),
            "endpoint_frame": pickup_clock.position_frame(pickup_score.length),
            "endpoint_sample": pickup_clock.position_sample(pickup_score.length),
            "content_endpoint_position": str(pickup_score.length),
        },
    )

    tempo_apply = apply_reflow(tempo_candidate)
    pickup_rejected: dict[str, Any]
    try:
        apply_reflow(pickup_candidate)
        pickup_rejected = {"rejected": False, "error": ""}
    except ValueError as error:
        pickup_rejected = {"rejected": True, "error": str(error)}
    pickup_unresolved = apply_reflow(pickup_candidate, allow_unresolved=True)

    return {
        "baseline": _anchor_payload(baseline),
        "old_clock_preview": {
            "valid": old_clock_preview.valid,
            "conflicts": _conflict_payload(old_clock_preview),
            "resolutions": _anchor_payload(
                LockAnalysis(
                    resolutions=old_clock_preview.resolutions,
                    conflicts=old_clock_preview.conflicts,
                )
            ),
            "preserved": old_clock_preview.preserved.model_dump(mode="json"),
        },
        "tempo_change": {
            "candidate": "tempo-refit",
            "valid": tempo_candidate.valid,
            "conflicts": _conflict_payload(tempo_candidate),
            "metrics": _candidate_metrics(tempo_candidate),
            "preserved": tempo_candidate.preserved.model_dump(mode="json"),
            "apply": {
                "candidate": tempo_apply.candidate,
                "applied": tempo_apply.applied,
                "unresolved": [item.summary() for item in tempo_apply.unresolved],
            },
        },
        "pickup_rewrite": {
            "candidate": "pickup-rewrite",
            "valid": pickup_candidate.valid,
            "conflicts": _conflict_payload(pickup_candidate),
            "metrics": _candidate_metrics(pickup_candidate),
            "preserved": pickup_candidate.preserved.model_dump(mode="json"),
            "strict_apply": pickup_rejected,
            "unresolved_apply": {
                "candidate": pickup_unresolved.candidate,
                "applied": pickup_unresolved.applied,
                "unresolved": [item.summary() for item in pickup_unresolved.unresolved],
                "locks_marked_unresolved": [
                    lock.id for lock in pickup_unresolved.locks if lock.unresolved
                ],
            },
        },
        "preserved_objects": {
            "violin_dynamics": [item.id for item in original.dynamics],
            "manual_curve": manual_curve().model_dump(mode="json"),
            "microphone_timing": microphone_timing().model_dump(mode="json"),
        },
        "manual_animation_curve_unchanged": list(
            tempo_candidate.preserved.manual_animation_curve
        )
        == [manual_curve()],
        "microphone_timing_unchanged": list(
            tempo_candidate.preserved.microphone_timing
        )
        == [microphone_timing()],
    }


def conflicting_anchor_demo() -> dict[str, Any]:
    """Dual picture/musical anchors on one object produce an unresolved conflict."""
    origin = original_clock()
    locks = (
        Lock.picture("lock-hit-picture", "hit", NEW_HIT_FRAME),
        Lock.musical("lock-hit-musical", "hit", BAR9_POSITION),
    )
    analysis = resolve_locks(locks, origin)
    candidate = evaluate_reflow_candidate(
        "conflicting-anchors",
        "Picture frame 492 and musical bar 9 at original tempo disagree",
        origin,
        locks,
        score=build_original_score(),
        source_score=build_original_score(),
        baseline=analysis,
    )
    strict_error = ""
    try:
        apply_reflow(candidate)
    except ValueError as error:
        strict_error = str(error)
    application = apply_reflow(candidate, allow_unresolved=True)
    return {
        "analysis": analysis.model_dump(mode="json"),
        "conflicts": _conflict_payload(candidate),
        "valid": candidate.valid,
        "strict_error": strict_error,
        "unresolved_allowed": application.model_dump(mode="json"),
        "unresolved_count": len(application.unresolved),
        "unresolved_lock_ids": [
            lock.id for lock in application.locks if lock.unresolved
        ],
    }


def meter_repeat_pickup_case() -> dict[str, Any]:
    """7/8 meter with a pickup, a repeat, and 30000/1001 fps boundary rounding."""
    meter = MeterMap(
        changes=(MeterChange(at=Fraction(0), numerator=7, denominator=8),),
        pickup=Fraction(1, 2),
    )
    tempo = TempoMap(events=(TempoEvent(at=Fraction(0), bpm=BPM),))
    score = Score(
        id="seven-eight-pickup",
        title="7/8 pickup with repeat",
        meter=meter,
        tempo=tempo,
        length=Fraction(29, 2),
        voices=(
            Voice(
                id="lead",
                instrument="osc.piano",
                notes=(
                    Note(
                        id="pickup-note",
                        onset=Fraction(0),
                        duration=Fraction(1, 2),
                        pitch=Pitch(step="G", octave=4),
                    ),
                    Note(
                        id="repeat-note-a",
                        onset=Fraction(4),
                        duration=Fraction(7, 2),
                        pitch=Pitch(step="C", octave=5),
                    ),
                    Note(
                        id="repeat-note-b",
                        onset=Fraction(15, 2),
                        duration=Fraction(7, 2),
                        pitch=Pitch(step="E", octave=5),
                    ),
                    Note(
                        id="last-note",
                        onset=Fraction(11),
                        duration=Fraction(7, 2),
                        pitch=Pitch(step="G", octave=5),
                    ),
                ),
            ),
        ),
        repeats=(Repeat(id="repeat-a", start=Fraction(4), end=Fraction(11), times=2),),
    )
    clock = MusicalClock(
        meter=meter,
        tempo=tempo,
        fps=Fraction(30000, 1001),
        sample_rate=SAMPLE_RATE,
    )
    expansion = expand_repeats(score)
    bar_points: list[BarTimePoint] = [
        clock.bar_time_point(bar) for bar in range(0, score.meter.bar_count(score.length))
    ]
    authored = authored_beat_grid(score.meter, score.length)[:7]
    authored_locations = [authored_beat_location(beat, clock).model_dump(mode="json") for beat in authored]
    expanded_length = expansion.length
    return {
        "score": score,
        "clock": clock,
        "expansion": expansion,
        "expanded_length": expanded_length,
        "expanded_seconds": clock.seconds_at(expanded_length),
        "expanded_frame": clock.position_frame(expanded_length),
        "expanded_sample": clock.position_sample(expanded_length),
        "bar_points": bar_points,
        "authored_beats": authored_locations,
        "fps": str(clock.fps),
    }


def sustained_pedal_case() -> dict[str, Any]:
    """A piano note released before the moved cut but held by sustain pedal across it."""
    score = Score(
        id="pedal-cut-cue",
        title="Sustained pedal across cut",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=BPM),)),
        length=Fraction(64),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(
                        id="held-across-cut",
                        onset=Fraction(30),
                        duration=Fraction(1, 4),
                        pitch=Pitch(step="C", octave=4),
                    ),
                ),
            ),
        ),
    )
    performance = Performance(
        id="perf-pedal-cut",
        score_id=score.id,
        pedal=(
            PedalEvent(id="pedal-down", at=Fraction(0), down=True, voice="piano"),
            PedalEvent(id="pedal-up", at=Fraction(34), down=False, voice="piano"),
        ),
    )
    plan = build_render_plan(
        score,
        performance,
        plan_id="pedal-cut-plan",
        start_sample=NEW_HIT_SAMPLE,
        end_sample=840000,
        preroll_samples=48000,
    )
    result = render_plan_audio(plan)
    return {
        "plan": plan,
        "result": result,
        "seek": plan.seek,
        "note_off_sample": 726000,
        "pedal_up_sample": 816000,
        "start_sample": NEW_HIT_SAMPLE,
    }


def reverb_tail_case() -> dict[str, Any]:
    """Seek after the note ended while the master reverb tail is still ringing."""
    score = Score(
        id="reverb-tail-cue",
        title="Seek into reverb tail",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=BPM),)),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(
                        id="short-note",
                        onset=Fraction(0),
                        duration=Fraction(1, 2),
                        pitch=Pitch(step="A", octave=4),
                    ),
                ),
            ),
        ),
    )
    session = MixSession(
        id="reverb-tail-session",
        name="Reverb tail",
        master="master",
        buses=(
            BusSpec(
                id="master",
                name="Master",
                kind="master",
                inserts=(
                    Insert(
                        id="master-reverb",
                        kind="reverb",
                        rt60_s=2.0,
                        pre_delay_ms=0,
                        mix=1.0,
                        gain_db=0,
                    ),
                ),
            ),
            BusSpec(
                id="track-piano",
                name="Piano",
                kind="track",
                parent="master",
                voice="piano",
            ),
        ),
    )
    plan = build_render_plan(
        score,
        plan_id="reverb-tail-plan",
        start_sample=48000,
        end_sample=60000,
        preroll_samples=48000,
        session=session,
    )
    result = render_plan_audio(plan)
    return {
        "plan": plan,
        "result": result,
        "seek": plan.seek,
        "tail_samples": plan.seek.tail_samples,
        "requested_start_sample": 48000,
    }


def one_clock_evidence(*, include_audio: bool = False) -> dict[str, Any]:
    """Return JSON-safe evidence for every one-clock acceptance criterion."""
    original = build_original_score()
    clock = original_clock()
    bar9 = clock.bar_time_point(9)
    ending = clock.position_time_point(Fraction(64))
    score_clock_summary = original.clock_summary(fps=FPS, sample_rate=SAMPLE_RATE)
    comparison = compare_tempo_and_pickup()
    conflict = conflicting_anchor_demo()
    seven = meter_repeat_pickup_case()
    evidence: dict[str, Any] = {
        "format": "openscissors.scoring.one_clock/1",
        "original": {
            "bars": ORIGINAL_BARS,
            "meter": "4/4",
            "bpm": str(BPM),
            "length_position": str(original.length),
            "cue_seconds": str(CUE_SECONDS),
            "cue_length_seconds": str(score_clock_summary["length_seconds"]),
            "cue_length_samples": score_clock_summary["length_samples"],
            "bar9": bar9.model_dump(mode="json"),
            "ending": ending.model_dump(mode="json"),
            "bar9_frame": bar9.start_frame,
            "bar9_sample": bar9.start_sample,
            "grid_expansion": {
                "position": str(BAR9_POSITION),
                "frame": clock.position_frame(BAR9_POSITION),
                "sample": clock.position_sample(BAR9_POSITION),
            },
            "string_entrance": {
                "position": str(BAR9_POSITION),
                "frame": clock.position_frame(BAR9_POSITION),
                "sample": clock.position_sample(BAR9_POSITION),
            },
            "frame": bar9.start_frame,
            "sample": bar9.start_sample,
        },
        "cut_move": {
            "delta_frames": CUT_SHIFT_FRAMES,
            "new_hit_frame": NEW_HIT_FRAME,
            "new_hit_seconds": str(NEW_HIT_SECONDS),
            "new_hit_sample": NEW_HIT_SAMPLE,
            "endpoint_frame": ENDPOINT_FRAME,
            "endpoint_sample": ENDPOINT_SAMPLE,
            "ending_kept": True,
        },
        "comparison": comparison,
        "conflicting_anchors": conflict,
        "seven_eight_pickup": {
            "meter": "7/8",
            "pickup": str(seven["score"].meter.pickup),
            "fps": seven["fps"],
            "expanded_length": str(seven["expanded_length"]),
            "expanded_seconds": str(seven["expanded_seconds"]),
            "expanded_frame": seven["expanded_frame"],
            "expanded_sample": seven["expanded_sample"],
            "bars": [item.model_dump(mode="json") for item in seven["bar_points"]],
            "authored_beats": seven["authored_beats"],
        },
    }
    if include_audio:
        pedal = sustained_pedal_case()
        reverb = reverb_tail_case()
        evidence["sustained_pedal_across_cut"] = {
            "start_sample": pedal["start_sample"],
            "note_off_sample": pedal["note_off_sample"],
            "pedal_up_sample": pedal["pedal_up_sample"],
            "held_notes": [
                item.model_dump(mode="json") for item in pedal["plan"].seek.held_notes
            ],
            "pedal_down": pedal["plan"].seek.pedal_down,
            "rendered_peak": float(abs(pedal["result"].master).max()),
            "rendered_rms": float(
                (pedal["result"].master**2).mean() ** 0.5
            ),
        }
        evidence["seek_into_reverb_tail"] = {
            "requested_start_sample": reverb["requested_start_sample"],
            "tail_samples": reverb["tail_samples"],
            "held_notes": len(reverb["plan"].seek.held_notes),
            "rendered_peak": float(abs(reverb["result"].master).max()),
            "rendered_rms": float(
                (reverb["result"].master**2).mean() ** 0.5
            ),
        }
    return evidence
