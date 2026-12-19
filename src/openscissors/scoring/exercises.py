"""Focused original exercises: dry piano, string phrase, drums, click, loops."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from .audio_io import write_audio_file
from .clock import MeterMap, TempoEvent, TempoMap
from .models import (
    Dynamic,
    Note,
    Performance,
    Pitch,
    Repeat,
    Score,
    Voice,
    expand_repeats,
)
from .performance import generate_performance
from .render import (
    build_render_plan,
    default_mix_session,
    export_delivery,
    render_plan_audio,
)
from .synth import DEFAULT_SAMPLE_RATE, render_click

__all__ = [
    "ExerciseResult",
    "build_click_exercise",
    "build_dry_piano_cue",
    "build_drum_pattern",
    "build_loop_bars",
    "build_string_phrase",
    "exercise_catalog",
    "run_exercise",
]


@dataclass(frozen=True)
class ExerciseResult:
    name: str
    score: Score | None
    performance: Performance | None
    plan: Any
    result: Any
    summary: dict[str, Any]


def _pitch(step: str, octave: int) -> Pitch:
    return Pitch(step=step, octave=octave)


def build_dry_piano_cue() -> tuple[Score, Performance]:
    """One bar of dry piano: C major arpeggio over a held chord."""
    score = Score(
        id="exercise-dry-piano",
        title="Dry piano cue",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=Fraction(120)),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="piano",
                name="Piano",
                instrument="osc.piano",
                clef="treble",
                notes=(
                    Note(id="p-c4", onset=Fraction(0), duration=Fraction(4), pitch=_pitch("C", 4), velocity=72),
                    Note(id="p-e4", onset=Fraction(0), duration=Fraction(4), pitch=_pitch("E", 4), velocity=68),
                    Note(id="p-g4", onset=Fraction(0), duration=Fraction(4), pitch=_pitch("G", 4), velocity=68),
                    Note(id="p-mel-a", onset=Fraction(0), duration=Fraction(1), pitch=_pitch("C", 5), velocity=92),
                    Note(id="p-mel-b", onset=Fraction(1), duration=Fraction(1), pitch=_pitch("E", 5), velocity=86),
                    Note(id="p-mel-c", onset=Fraction(2), duration=Fraction(1), pitch=_pitch("D", 5), velocity=82),
                    Note(id="p-mel-d", onset=Fraction(3), duration=Fraction(1), pitch=_pitch("C", 5), velocity=90),
                ),
            ),
        ),
        dynamics=(
            Dynamic(id="piano-mf", at=Fraction(0), marking="mf", voice="piano"),
            Dynamic(id="piano-mp", at=Fraction(2), marking="mp", voice="piano"),
        ),
    )
    performance = generate_performance(
        score,
        performance_id="perf-dry-piano",
        seed=11,
        timing=Fraction(0),
        velocity=0.02,
        duration=0.02,
        expression=True,
    )
    return score, performance


def build_string_phrase() -> tuple[Score, Performance]:
    """Two bars of legato strings with vibrato and a dynamic hairpin."""
    score = Score(
        id="exercise-string-phrase",
        title="String phrase",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=Fraction(96)),)),
        length=Fraction(8),
        voices=(
            Voice(
                id="strings",
                name="Strings",
                instrument="osc.strings",
                clef="treble",
                notes=(
                    Note(
                        id="str-a",
                        onset=Fraction(0),
                        duration=Fraction(4),
                        pitch=_pitch("A", 4),
                        velocity=86,
                        articulations=("legato",),
                    ),
                    Note(
                        id="str-b",
                        onset=Fraction(4),
                        duration=Fraction(4),
                        pitch=_pitch("C", 5),
                        velocity=92,
                        articulations=("legato",),
                    ),
                ),
            ),
        ),
        dynamics=(
            Dynamic(id="str-cresc", at=Fraction(0), marking="mp", voice="strings", shape="crescendo", end=Fraction(4)),
            Dynamic(id="str-f", at=Fraction(4), marking="f", voice="strings"),
        ),
    )
    performance = generate_performance(
        score,
        performance_id="perf-string-phrase",
        seed=23,
        timing=Fraction(0),
        velocity=0.02,
        duration=0.03,
        vibrato_voices=("strings",),
        vibrato_depth_cents=14,
        expression=True,
    )
    return score, performance


def build_drum_pattern() -> tuple[Score, Performance]:
    """One bar of standard kit kick, snare and hats."""
    notes: list[Note] = []
    # Kick on beats 1 and 3, snare on 2 and 4, hats every eighth.
    rows = [
        ("kick-1", Fraction(0), 36, 116),
        ("kick-3", Fraction(2), 36, 108),
        ("snare-2", Fraction(1), 38, 96),
        ("snare-4", Fraction(3), 38, 100),
        ("snare-ghost", Fraction(15, 4), 38, 54),
        ("snare-ghost2", Fraction(7, 2), 38, 48),
    ]
    for idx in range(8):
        rows.append((f"hat-{idx + 1}", Fraction(idx, 2), 42 if idx % 2 == 0 else 46, 74 if idx % 2 == 0 else 62))
    rows.sort(key=lambda row: (row[1], row[0]))
    for note_id, onset, midi, velocity in rows:
        notes.append(
            Note(
                id=note_id,
                onset=onset,
                duration=Fraction(1, 4),
                pitch=Pitch.from_midi(midi),
                velocity=velocity,
            )
        )
    score = Score(
        id="exercise-drum-pattern",
        title="Drum pattern",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=Fraction(120)),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="drums",
                name="Standard kit",
                instrument="osc.drums",
                clef="percussion",
                percussion=True,
                drum_kit="standard",
                notes=tuple(notes),
            ),
        ),
    )
    performance = generate_performance(
        score,
        performance_id="perf-drum-pattern",
        seed=5,
        timing=Fraction(0),
        velocity=0.05,
        duration=0.0,
        expression=False,
    )
    return score, performance


def build_loop_bars() -> tuple[Score, Performance]:
    """A one-bar piano loop repeated three times via a score repeat marker."""
    notes = tuple(
        Note(
            id=f"loop-note-{idx + 1}",
            onset=Fraction(idx, 2),
            duration=Fraction(1, 2),
            pitch=_pitch(("C", "E", "G", "A", "G", "E", "D", "C")[idx], 4),
            velocity=76,
        )
        for idx in range(8)
    )
    score = Score(
        id="exercise-loop-bars",
        title="Loop bars",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=Fraction(0), bpm=Fraction(120)),)),
        length=Fraction(4),
        voices=(
            Voice(
                id="piano",
                name="Loop piano",
                instrument="osc.piano",
                clef="treble",
                notes=notes,
            ),
        ),
        repeats=(Repeat(id="loop-bar", start=Fraction(0), end=Fraction(4), times=3),),
    )
    performance = generate_performance(
        score,
        performance_id="perf-loop-bars",
        seed=3,
        timing=Fraction(0),
        velocity=0.02,
        duration=0.02,
        expression=True,
    )
    return score, performance


def build_click_exercise(
    *,
    bars: int = 1,
    bpm: Fraction = Fraction(120),
    beats_per_bar: int = 4,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 1,
) -> tuple[np.ndarray, list[int]]:
    """Click track rendered from the original click synth recipe."""
    if bars < 1:
        raise ValueError("bars must be positive")
    beat_seconds = 60 / bpm
    beats = bars * beats_per_bar
    frames = int(round(float(bars * beats_per_bar * beat_seconds) * sample_rate))
    audio = np.zeros((frames, 2), dtype=np.float64)
    click_samples: list[int] = []
    for beat in range(beats):
        start = int(round(float(beat * beat_seconds) * sample_rate))
        click_samples.append(start)
        accent = beat % beats_per_bar == 0
        hit = render_click(
            accent=accent,
            sample_rate=sample_rate,
            velocity=110 if accent else 86,
            seed=seed + beat,
        )
        copy = min(len(hit), frames - start)
        if copy > 0:
            audio[start : start + copy] += hit[:copy]
    return audio, click_samples


def _build_exercise(
    name: str, *, sample_rate: int
) -> tuple[Score | None, Performance | None, Any]:
    normalized = name.strip().lower()
    if normalized in ("dry-piano", "dry-piano-cue"):
        score, performance = build_dry_piano_cue()
    elif normalized in ("string-phrase", "strings"):
        score, performance = build_string_phrase()
    elif normalized in ("drum-pattern", "drums"):
        score, performance = build_drum_pattern()
    elif normalized in ("loop-bars", "loop"):
        score, performance = build_loop_bars()
    elif normalized in ("click", "click-track"):
        return None, None, None
    else:
        raise ValueError(f"Unknown exercise: {name}")
    plan = build_render_plan(
        score,
        performance,
        plan_id=f"plan-{score.id}",
        sample_rate=sample_rate,
        session=default_mix_session(
            [voice.id for voice in score.voices],
            session_id=f"session-{score.id}",
        ),
    )
    return score, performance, plan


def run_exercise(
    name: str,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    dsl: Any | None = None,
    output_dir: str | Path | None = None,
    output_format: str = "wav",
) -> ExerciseResult:
    """Render one focused exercise and return the audio plus a JSON summary."""
    _ = dsl
    normalized = name.strip().lower()
    if normalized in ("click", "click-track"):
        audio, click_samples = build_click_exercise(
            bars=1, sample_rate=sample_rate
        )
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        rms = float(np.sqrt(np.mean(audio * audio))) if audio.size else 0.0
        written: str | None = None
        if output_dir is not None:
            target = Path(output_dir) / "click.wav"
            if output_format == "flac":
                target = Path(output_dir) / "click.flac"
            write_audio_file(
                target, audio, format=output_format, sample_rate=sample_rate
            )
            written = str(target)
        summary: dict[str, Any] = {
            "exercise": "click",
            "title": "Click track",
            "sample_rate": sample_rate,
            "frames": int(audio.shape[0]),
            "seconds": str(Fraction(audio.shape[0], sample_rate)),
            "clicks": len(click_samples),
            "click_samples": click_samples,
            "peak": peak,
            "rms": rms,
            "deterministic": True,
            "written": written,
        }
        return ExerciseResult("click", None, None, None, audio, summary)

    score, performance, plan = _build_exercise(normalized, sample_rate=sample_rate)
    assert score is not None and performance is not None and plan is not None
    result = render_plan_audio(plan, seed=1)
    stats = result.stats
    written: dict[str, str] = {}
    report = None
    if output_dir is not None:
        report = export_delivery(
            result,
            output_dir,
            base_name=score.id.replace("exercise-", ""),
            format=output_format,
            score=score,
            performance=performance,
        )
        written = {
            "master": report.master_file,
            "manifest": report.manifest_file or "",
        }
    expanded = expand_repeats(score)
    summary = {
        "exercise": normalized,
        "title": score.title,
        "score_id": score.id,
        "performance_id": performance.id,
        "plan_id": plan.id,
        "bpm": [str(plan.tempo.events[0].bpm)] if plan.tempo.events else [],
        "bars": len(plan.meter.bars_until(plan.expanded_length)),
        "expanded_length": str(plan.expanded_length),
        "expanded_notes": len(expanded.notes),
        "cue_length_samples": plan.cue_length_samples,
        "frames": int(result.master.shape[0]),
        "sample_rate": plan.sample_rate,
        "seconds": str(Fraction(result.master.shape[0], plan.sample_rate)),
        "peak": float(np.max(np.abs(result.master))) if result.master.size else 0.0,
        "rms": float(np.sqrt(np.mean(result.master * result.master)))
        if result.master.size
        else 0.0,
        "stats": dict(stats),
        "instruments": [
            {
                "voice": item.voice,
                "instrument": item.instrument,
                "engine": item.engine,
                "source": item.source,
                "available": item.available,
            }
            for item in plan.instruments
        ],
        "diagnostics": [item.model_dump(mode="json") for item in plan.diagnostics],
        "missing_packs": list(plan.missing_packs),
        "substitutions": [item.model_dump(mode="json") for item in plan.substitutions],
        "reconstruction": dict(result.mix.reconstruction),
        "output": written,
        "checksum": report.checksum if report is not None else None,
    }
    return ExerciseResult(normalized, score, performance, plan, result, summary)


def exercise_catalog() -> dict[str, dict[str, Any]]:
    return {
        "dry-piano": {
            "title": "Dry piano cue",
            "description": "One bar of dry piano arpeggio over a held C major chord.",
            "tests": ["synthesis", "dynamics", "deterministic render", "midi/musicxml"],
        },
        "string-phrase": {
            "title": "String phrase",
            "description": "Two bars of legato strings with vibrato and a crescendo.",
            "tests": ["vibrato", "articulations", "dynamic hairpin", "reverb-ready"],
        },
        "drum-pattern": {
            "title": "Drum pattern",
            "description": "One bar standard-kit kick, snare, ghosts and eighth hats.",
            "tests": ["percussion recipes", "GM drum mapping", "velocity"],
        },
        "click": {
            "title": "Click track",
            "description": "One bar of accented and unaccented click synthesizer hits.",
            "tests": ["click synth", "sample-accurate beat placement"],
        },
        "loop-bars": {
            "title": "Loop bars",
            "description": "One-bar piano figure repeated three times by a repeat marker.",
            "tests": ["repeat expansion", "one-clock timing", "loop render"],
        },
    }
