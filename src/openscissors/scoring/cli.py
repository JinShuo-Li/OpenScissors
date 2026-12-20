"""Argparse CLI registration and JSON command execution for scoring."""

from __future__ import annotations

import argparse
import base64
import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from .audio_io import sha256_bytes, sha256_file, write_audio_file
from .audio_worker import run_worker_range, worker_plan_summary
from .audition_inventory import (
    classify_auditions,
    measure_audition,
    measure_installed,
    render_audition,
)
from .clock import MeterChange, MeterMap, MusicalClock, TempoEvent, TempoMap
from .compose import (
    HitCue,
    add_motif,
    candidate_summary,
    capture_motif,
    composition_hints,
    develop_motif,
    fit_ending,
    materialize_candidate,
    orchestrate,
    reharmonize,
    spot_hits,
    voice_chords,
    write_counterline,
)
from .edit_to_picture import (
    apply_hit_refit_choice,
    apply_lock_resolution,
    build_edit_view,
    refit_hit_plan,
    revise_bars_preserving_hand_played,
    set_articulation,
    set_expression_point,
    set_sustain_point,
    set_sustain_span,
    set_velocity,
)
from .exercises import exercise_catalog, run_exercise
from .instruments import (
    InstrumentEnvironment,
    audition_plan,
    build_default_index,
    gm_coverage,
    instruction_map,
    unavailable_articulations,
)
from .listen import (
    SCENARIOS,
    deliver_scenario,
    reopen_freeze_package,
    run_scenario,
)
from .midi import export_midi, import_midi_file
from .models import (
    Performance,
    Permissions,
    RenderPlan,
    Score,
)
from .musicxml import export_musicxml, import_musicxml_file
from .one_clock import (
    build_original_score,
    compare_tempo_and_pickup,
    conflicting_anchor_demo,
    one_clock_evidence,
    original_clock,
    reverb_tail_case,
    sustained_pedal_case,
)
from .performance import (
    apply_groove,
    generate_performance,
    humanize_performance,
    performance_summary,
    quantize_performance,
    quantize_score,
    swing_performance,
)
from .reflow import Lock
from .render import (
    build_render_plan,
    export_delivery,
    render_plan_audio,
    render_plan_summary,
)
from .session import (
    add_hand_played_phrase,
    create_document,
    regenerate_performance,
    set_meter,
    set_pickup,
    set_tempo,
    transpose_notes,
)
from .synth import DEFAULT_SAMPLE_RATE

__all__ = ["add_commands", "execute"]

_ONE_CLOCK_EXERCISE = "one-clock"


# ---------------------------------------------------------------------------
# Parsing and JSON helpers
# ---------------------------------------------------------------------------


def _rational(value: Any, default: Fraction | None = None) -> Fraction:
    if value is None:
        if default is None:
            raise ValueError("Missing rational value")
        return default
    if isinstance(value, Fraction):
        return value
    try:
        return Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(f"Invalid rational value: {value!r}") from error


def _float_opt(args: argparse.Namespace, name: str, default: float) -> float:
    value = getattr(args, name, None)
    return default if value is None else float(value)


def _int_opt(args: argparse.Namespace, name: str, default: int) -> int:
    value = getattr(args, name, None)
    return default if value is None else int(value)


def _csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_bars(value: str | None) -> tuple[int, ...] | None:
    if not value:
        return None
    bars: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            left, right = part.split("-", 1)
            start, end = int(left.strip()), int(right.strip())
            if end < start:
                raise ValueError("Bar range end must not precede its start")
            bars.extend(range(start, end + 1))
        else:
            bars.append(int(part))
    return tuple(bars) if bars else None


def _require_input(path: str | Path, label: str) -> Path:
    target = Path(path)
    if not target.is_file():
        raise ValueError(f"{label} not found: {target}")
    return target


def _load_score(path: str | Path) -> Score:
    target = _require_input(path, "Score file")
    return Score.model_validate_json(target.read_text(encoding="utf8"))


def _load_performance(path: str | Path) -> Performance:
    target = _require_input(path, "Performance file")
    return Performance.model_validate_json(target.read_text(encoding="utf8"))


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not np.isfinite(value):
            return str(value)
        return value
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, np.generic):
        return _jsonable(value.item())
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "model_dump"):
        return _jsonable(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return str(value)


_NON_DETERMINISTIC_KEYS = frozenset(
    {
        "synth_elapsed_ms",
        "mix_elapsed_ms",
        "cold_load_ms",
        "chunks_ms",
        "serve_ms",
        "total_elapsed_ms",
        "avg_block_ms",
        "max_block_ms",
        "avg_chunk_ms",
        "max_chunk_ms",
        "realtime_factor",
        "synth_voice_stats",
        "deadline_misses",
        "load_time_ms",
        "external_load_ms",
    }
)


def _stable_json(value: Any) -> Any:
    """Drop measured timing fields so CLI JSON is bit-reproducible."""
    if isinstance(value, dict):
        return {
            key: _stable_json(item)
            for key, item in value.items()
            if key not in _NON_DETERMINISTIC_KEYS
        }
    if isinstance(value, list):
        return [_stable_json(item) for item in value]
    if isinstance(value, tuple):
        return [_stable_json(item) for item in value]
    return value


def _write_json(path: str | Path, payload: Any) -> str:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(_jsonable(payload), ensure_ascii=False, sort_keys=True, indent=2)
        + "\n",
        encoding="utf8",
    )
    return str(target)


def _add_source_options(parser: argparse.ArgumentParser, *, exercise: bool = True) -> None:
    if exercise:
        # "click" is a standalone exercise with no score record; it is rendered
        # through ``scoring exercises run click`` rather than score-based commands.
        source_exercises = sorted(
            name for name in exercise_catalog() if name != "click"
        )
        parser.add_argument(
            "--exercise",
            choices=source_exercises + [_ONE_CLOCK_EXERCISE],
            help="Use a built-in original exercise instead of a score file",
        )
    else:
        parser.add_argument("--exercise", help="Optional built-in exercise name")
    parser.add_argument("--score", "--input", dest="score", type=Path, help="Score JSON file")
    parser.add_argument(
        "--performance", type=Path, help="Linked performance JSON file"
    )


def _exercise_pair(name: str) -> tuple[Score, Performance]:
    normalized = name.strip().lower()
    if normalized == _ONE_CLOCK_EXERCISE:
        score = build_original_score()
        performance = generate_performance(score, performance_id="perf-one-clock")
        return score, performance
    from .exercises import (
        build_drum_pattern,
        build_dry_piano_cue,
        build_loop_bars,
        build_string_phrase,
    )

    mapping = {
        "dry-piano": build_dry_piano_cue,
        "dry-piano-cue": build_dry_piano_cue,
        "string-phrase": build_string_phrase,
        "drum-pattern": build_drum_pattern,
        "loop-bars": build_loop_bars,
    }
    if normalized not in mapping:
        raise ValueError(f"Unknown exercise: {name}")
    return mapping[normalized]()


def _source_score_performance(
    args: argparse.Namespace,
    *,
    default_exercise: str | None = None,
    generate_if_missing: bool = False,
) -> tuple[Score, Performance]:
    explicit_exercise = getattr(args, "exercise", None)
    score_path = getattr(args, "score", None)
    exercise = explicit_exercise or (default_exercise if score_path is None else None)
    if exercise:
        score, performance = _exercise_pair(exercise)
        performance_path = getattr(args, "performance", None)
        if performance_path is not None:
            performance = _load_performance(performance_path)
            if performance.score_id != score.id:
                raise ValueError("Performance score_id does not match exercise score")
        return score, performance
    if score_path is None:
        raise ValueError("Provide --score/--input or --exercise")
    score = _load_score(score_path)
    performance_path = getattr(args, "performance", None)
    if performance_path is not None:
        performance = _load_performance(performance_path)
        if performance.score_id != score.id:
            raise ValueError("Performance score_id does not match score")
        return score, performance
    if generate_if_missing:
        performance = generate_performance(
            score,
            seed=int(getattr(args, "seed", 1) or 1),
            timing=_rational(getattr(args, "timing", None), Fraction(0)),
            velocity=float(getattr(args, "velocity", 0.0) or 0.0),
            duration=float(getattr(args, "duration", 0.0) or 0.0),
        )
    else:
        performance = Performance(id=f"perf-{score.id}", score_id=score.id)
    return score, performance


def _build_environment(args: argparse.Namespace) -> InstrumentEnvironment:
    soundfont = getattr(args, "soundfont", None)
    permissions = None
    if soundfont and getattr(args, "soundfont_cleared", False):
        permissions = Permissions(
            engine="cleared", sample="cleared", preset="cleared", demo="cleared"
        )
    return InstrumentEnvironment(
        fluid_executable=getattr(args, "fluidsynth", None),
        soundfont_path=str(soundfont) if soundfont else None,
        soundfont_permissions=permissions,
        sfizz_executable=getattr(args, "sfizz", None),
    )


def _clock_from_score(score: Score, *, fps: Any = None, sample_rate: Any = None) -> MusicalClock:
    return MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=_rational(fps if fps is not None else 30),
        sample_rate=int(sample_rate if sample_rate is not None else 48000),
    )


def _build_plan_from_args(
    args: argparse.Namespace,
    *,
    default_exercise: str | None = None,
) -> tuple[RenderPlan, Score | None, Performance | None]:
    plan_path = getattr(args, "plan", None)
    if plan_path is not None:
        target = _require_input(plan_path, "Render plan file")
        plan = RenderPlan.model_validate_json(target.read_text(encoding="utf8"))
        return plan, None, None
    score, performance = _source_score_performance(
        args,
        default_exercise=default_exercise,
        generate_if_missing=getattr(args, "generate_performance", False),
    )
    fps = getattr(args, "fps", None)
    sample_rate = getattr(args, "sample_rate", None)
    environment = _build_environment(args)
    plan = build_render_plan(
        score,
        performance,
        plan_id=getattr(args, "plan_id", None) or f"plan-{score.id}",
        fps=_rational(fps) if fps is not None else None,
        sample_rate=int(sample_rate) if sample_rate is not None else None,
        start_sample=getattr(args, "start_sample", None),
        end_sample=getattr(args, "end_sample", None),
        start_position=_rational(getattr(args, "start_position", None))
        if getattr(args, "start_position", None) is not None
        else None,
        end_position=_rational(getattr(args, "end_position", None))
        if getattr(args, "end_position", None) is not None
        else None,
        preroll_samples=getattr(args, "preroll_samples", None),
        environment=environment,
        include_worker=not getattr(args, "no_worker", False),
        worker_buffer_size=int(getattr(args, "worker_buffer", 256) or 256),
    )
    return plan, score, performance


def _parse_hit(token: str) -> HitCue:
    token = token.strip()
    if token.startswith("{"):
        return HitCue.model_validate(json.loads(token))
    parts = token.split(":")
    if len(parts) >= 2:
        prefix, value = parts[0].strip().lower(), parts[1].strip()
        label = ":".join(parts[2:]).strip() if len(parts) > 2 else ""
        if prefix in ("frame", "f"):
            return HitCue(id=f"hit-{value}", frame=int(value), label=label)
        if prefix in ("position", "pos", "musical"):
            return HitCue(id=f"hit-pos-{value}", position=_rational(value), label=label)
        if prefix in ("seconds", "sec", "second", "time"):
            return HitCue(id=f"hit-sec-{value}", seconds=_rational(value), label=label)
    # Bare integer means a picture frame; decimal or fraction means seconds.
    try:
        frame = int(token)
    except ValueError:
        safe = "".join(
            char if char.isalnum() or char in "_-." else "_" for char in token
        ).strip(".")
        return HitCue(
            id=f"hit-sec-{safe or 'value'}", seconds=_rational(token), label=""
        )
    return HitCue(id=f"hit-{frame}", frame=frame, label="")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _cmd_score(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "one_clock", False):
        score = build_original_score()
    elif getattr(args, "score", None) is not None:
        score = _load_score(args.score)
    else:
        name = getattr(args, "exercise", None) or "dry-piano"
        score, _performance = _exercise_pair(name)
    clock_summary = score.clock_summary(
        fps=_rational(getattr(args, "fps", None) or 30),
        sample_rate=int(getattr(args, "sample_rate", None) or 48000),
    )
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, score.model_dump(mode="json"))
    return {
        "command": "score",
        "score_id": score.id,
        "title": score.title,
        "bars": clock_summary["bars"],
        "length": str(score.length),
        "summary": clock_summary,
        "written": written,
        "score": score.model_dump(mode="json"),
    }


def _cmd_perform(args: argparse.Namespace) -> dict[str, Any]:
    score, _existing = _source_score_performance(
        args, default_exercise="dry-piano"
    )
    seed = int(getattr(args, "seed", 1) or 0)
    performance = generate_performance(
        score,
        performance_id=getattr(args, "performance_id", None),
        seed=seed,
        timing=_rational(getattr(args, "timing", None), Fraction(2, 100)),
        velocity=float(getattr(args, "velocity", 0.04) or 0.0),
        duration=float(getattr(args, "duration", 0.02) or 0.0),
        articulation_alternates=tuple(_csv(getattr(args, "articulation_alternates", None))),
        articulation_probability=float(getattr(args, "articulation_probability", 0.0) or 0.0),
        vibrato_voices=tuple(_csv(getattr(args, "vibrato_voices", None))),
        vibrato_depth_cents=float(getattr(args, "vibrato_depth", 0.0) or 0.0),
        expression=not getattr(args, "no_expression", False),
        pedal=bool(getattr(args, "pedal", False)),
        variation=not getattr(args, "no_variation", False),
    )
    voices = tuple(_csv(getattr(args, "voices", None))) or None
    bars = _parse_bars(getattr(args, "bars", None))
    if getattr(args, "swing", None) is not None:
        performance = swing_performance(
            score,
            performance,
            amount=float(getattr(args, "swing", 0.66)),
            subdivision=_rational(getattr(args, "grid", None), Fraction(1, 2)),
            bars=bars,
            voices=voices,
        )
    if getattr(args, "groove", None) is not None:
        performance = apply_groove(
            score,
            performance,
            args.groove,
            strength=_float_opt(args, "strength", 1.0),
            bars=bars,
            voices=voices,
        )
    if getattr(args, "quantize", None) is not None:
        performance = quantize_performance(
            score,
            performance,
            grid=_rational(getattr(args, "quantize", None), Fraction(1, 4)),
            strength=_rational(getattr(args, "quantize_strength", None), Fraction(1)),
            bars=bars,
            voices=voices,
        )
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, performance.model_dump(mode="json"))
    return {
        "command": "perform",
        "performance": performance.model_dump(mode="json"),
        "summary": performance_summary(score, performance),
        "written": written,
    }


def _plan_summary(plan: RenderPlan) -> dict[str, Any]:
    return {
        "plan_id": plan.id,
        "score_id": plan.score_id,
        "performance_id": plan.performance_id,
        "sample_rate": plan.sample_rate,
        "fps": str(plan.fps),
        "cue_length_samples": plan.cue_length_samples,
        "start_sample": plan.start_sample,
        "end_sample": plan.end_sample,
        "preroll_start_sample": plan.preroll_start_sample,
        "expanded_length": str(plan.expanded_length),
        "events": len(plan.events),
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
        "seek": plan.seek.model_dump(mode="json"),
        "missing_packs": list(plan.missing_packs),
        "substitutions": [item.model_dump(mode="json") for item in plan.substitutions],
        "nondeterministic": list(plan.nondeterministic),
        "worker": worker_plan_summary(plan.worker),
        "diagnostics": [item.model_dump(mode="json") for item in plan.diagnostics],
        "session_buses": len(plan.session.buses),
        "stems": [item.model_dump(mode="json") for item in plan.stems],
        "bus_timing": [item.model_dump(mode="json") for item in plan.bus_timing],
        "compensations": [item.model_dump(mode="json") for item in plan.compensations],
    }


def _cmd_render_plan(args: argparse.Namespace) -> dict[str, Any]:
    plan, _score, _performance = _build_plan_from_args(
        args, default_exercise=None
    )
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, plan.model_dump(mode="json"))
    return {
        "command": "render-plan",
        "plan": plan.model_dump(mode="json"),
        "summary": _plan_summary(plan),
        "written": written,
    }


def _parse_meter(value: str) -> tuple[int, int]:
    text = value.strip().replace("/", ":")
    if ":" in text:
        left, right = text.split(":", 1)
        numerator, denominator = int(left), int(right)
    else:
        numerator, denominator = int(text), 4
    if numerator <= 0 or denominator <= 0:
        raise ValueError("Meter numerator and denominator must be positive")
    return numerator, denominator


def _cmd_clock(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "one_clock", False):
        return {
            "command": "clock",
            "one_clock": one_clock_evidence(include_audio=bool(getattr(args, "audio", False))),
        }
    score = None
    if getattr(args, "score", None) is not None:
        score = _load_score(args.score)
    elif getattr(args, "exercise", None) is not None:
        score, _performance = _exercise_pair(args.exercise)
        if args.exercise.strip().lower() == _ONE_CLOCK_EXERCISE:
            return {
                "command": "clock",
                "one_clock": one_clock_evidence(
                    include_audio=bool(getattr(args, "audio", False))
                ),
            }
    fps = _rational(getattr(args, "fps", None), Fraction(30))
    sample_rate = int(getattr(args, "sample_rate", None) or 48000)
    if score is not None:
        meter = score.meter
        tempo = score.tempo
    else:
        meter_text = getattr(args, "meter", None) or "4/4"
        numerator, denominator = _parse_meter(meter_text)
        pickup = _rational(getattr(args, "pickup", None), Fraction(0))
        meter = MeterMap(
            changes=(MeterChange(at=Fraction(0), numerator=numerator, denominator=denominator),),
            pickup=pickup,
        )
        tempo = TempoMap(
            events=(
                TempoEvent(
                    at=Fraction(0),
                    bpm=_rational(getattr(args, "bpm", None), Fraction(120)),
                ),
            )
        )
    clock = MusicalClock(meter=meter, tempo=tempo, fps=fps, sample_rate=sample_rate)
    result: dict[str, Any] = {
        "command": "clock",
        "fps": str(clock.fps),
        "sample_rate": clock.sample_rate,
        "meter": {
            "pickup": str(meter.pickup),
            "changes": [item.model_dump(mode="json") for item in meter.changes],
        },
        "tempo": [item.model_dump(mode="json") for item in tempo.events],
        "rounding": clock.rounding(),
    }
    if getattr(args, "bar", None) is not None:
        bar = int(args.bar)
        result["bar"] = clock.bar_time_point(bar).model_dump(mode="json")
        result["query"] = {
            "bar": bar,
            "start_frame": clock.bar_start_frame(bar),
            "start_sample": clock.bar_start_sample(bar),
            "start_seconds": str(clock.bar_start_seconds(bar)),
        }
    elif getattr(args, "position", None) is not None:
        position = _rational(args.position)
        result["point"] = clock.position_time_point(position).model_dump(mode="json")
        result["query"] = {
            "position": str(position),
            "bar": clock.meter.bar_for_position(position),
        }
    elif getattr(args, "seconds", None) is not None:
        seconds = _rational(args.seconds)
        position = clock.position_at_seconds(seconds)
        point = clock.position_time_point(position)
        result["input"] = {"seconds": str(seconds)}
        result["query"] = {
            "position": str(position),
            "bar": clock.meter.bar_for_position(position),
            "frame": point.frame,
            "sample": point.sample,
        }
    elif getattr(args, "frame", None) is not None:
        frame = int(args.frame)
        seconds = clock.frame_to_seconds(frame)
        position = clock.position_at_seconds(seconds)
        result["input"] = {"frame": frame}
        result["query"] = {
            "seconds": str(seconds),
            "sample": clock.seconds_to_sample(seconds),
            "position": str(position),
            "bar": clock.meter.bar_for_position(position),
        }
    elif getattr(args, "sample", None) is not None:
        sample = int(args.sample)
        seconds = clock.sample_to_seconds(sample)
        position = clock.position_at_seconds(seconds)
        result["input"] = {"sample": sample}
        result["query"] = {
            "seconds": str(seconds),
            "frame": clock.seconds_to_frame(seconds),
            "position": str(position),
            "bar": clock.meter.bar_for_position(position),
        }
    elif score is not None:
        result["summary"] = score.clock_summary(fps=fps, sample_rate=sample_rate)
        result["bars"] = [
            clock.bar_time_point(bar.number).model_dump(mode="json")
            for bar in meter.bars_until(score.length)
        ]
    else:
        first_bar = 0 if meter.pickup > 0 else 1
        result["bars"] = [
            clock.bar_time_point(bar).model_dump(mode="json")
            for bar in range(first_bar, first_bar + 4)
        ]
    return result


def _cmd_spot(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "score", None) is not None or getattr(args, "exercise", None) is not None:
        score, _performance = _source_score_performance(args, default_exercise="dry-piano")
        clock = _clock_from_score(
            score,
            fps=getattr(args, "fps", None),
            sample_rate=getattr(args, "sample_rate", None),
        )
    else:
        numerator, denominator = _parse_meter(getattr(args, "meter", None) or "4/4")
        meter = MeterMap(
            changes=(MeterChange(at=Fraction(0), numerator=numerator, denominator=denominator),),
            pickup=_rational(getattr(args, "pickup", None), Fraction(0)),
        )
        tempo = TempoMap(
            events=(
                TempoEvent(
                    at=Fraction(0),
                    bpm=_rational(getattr(args, "bpm", None), Fraction(120)),
                ),
            )
        )
        clock = MusicalClock(
            meter=meter,
            tempo=tempo,
            fps=_rational(getattr(args, "fps", None), Fraction(30)),
            sample_rate=int(getattr(args, "sample_rate", None) or 48000),
        )
    raw_cues: list[str] = list(getattr(args, "hit", None) or [])
    if getattr(args, "hits", None) is not None:
        parsed = json.loads(args.hits)
        if isinstance(parsed, dict):
            parsed = [parsed]
        raw_cues.extend(json.dumps(item) for item in parsed)
    if not raw_cues:
        raise ValueError("Provide --hit or --hits")
    cues = [_parse_hit(token) for token in raw_cues]
    result = spot_hits(
        clock,
        cues,
        beat_unit=_rational(getattr(args, "beat_unit", None))
        if getattr(args, "beat_unit", None) is not None
        else None,
    )
    result["command"] = "spot"
    return result


def _selected_note_ids(
    score: Score,
    note_ids: list[str],
    voices: tuple[str, ...] | None,
    bars: tuple[int, ...] | None,
) -> list[str]:
    if note_ids:
        return note_ids
    if voices is None and bars is None:
        return [note.id for voice in score.voices for note in voice.notes if not note.is_rest]
    bar_spans = []
    for bar in bars or ():
        start, end = score.meter.bar_span(bar)
        bar_spans.append((start, end))
    selected = []
    voice_filter = set(voices) if voices else None
    for voice in score.voices:
        if voice_filter is not None and voice.id not in voice_filter:
            continue
        for note in voice.notes:
            if note.is_rest:
                continue
            if bar_spans and not any(
                note.onset < end and note.end > start for start, end in bar_spans
            ):
                continue
            selected.append(note.id)
    return selected


def _candidate_result(
    args: argparse.Namespace,
    operation: str,
    candidates: tuple[Any, ...],
) -> dict[str, Any]:
    summaries = [candidate_summary(item) for item in candidates]
    result: dict[str, Any] = {
        "command": "arrange",
        "operation": operation,
        "candidate_count": len(summaries),
        "candidates": summaries,
    }
    chosen = getattr(args, "candidate", None)
    output_score = None
    if chosen is not None:
        index = int(chosen)
        if not 0 <= index < len(candidates):
            raise ValueError(f"Candidate index {index} is out of range")
        materialized = materialize_candidate(candidates[index])
        result["selected"] = summaries[index]
        result["score"] = materialized.model_dump(mode="json")
        output_score = materialized
    if getattr(args, "output", None) is not None and output_score is not None:
        result["written"] = _write_json(args.output, output_score.model_dump(mode="json"))
    return result


def _cmd_arrange(args: argparse.Namespace) -> dict[str, Any]:
    operation = str(args.operation).replace("_", "-")
    score, performance = _source_score_performance(args, default_exercise="dry-piano")
    voices = tuple(_csv(getattr(args, "voices", None))) or None
    bars = _parse_bars(getattr(args, "bars", None))
    performance_changed = False
    score_changed = False

    if operation == "transpose":
        ids = _selected_note_ids(
            score, _csv(getattr(args, "note_ids", None)), voices, bars
        )
        semitones = int(getattr(args, "semitones", 0) or 0)
        score = transpose_notes(score, ids, semitones)
        score_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "transposed": len(ids),
            "semitones": semitones,
        }
    elif operation == "regenerate":
        performance = regenerate_performance(
            score,
            performance,
            bars=bars,
            voices=voices,
            seed=int(getattr(args, "seed", 1) or 0),
            timing=float(getattr(args, "timing", 0.02) or 0.0),
            velocity=float(getattr(args, "velocity", 0.06) or 0.0),
            articulation=float(getattr(args, "articulation", 0.0) or 0.0),
            duration=float(getattr(args, "duration", 0.0) or 0.0),
        )
        performance_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "summary": performance_summary(score, performance),
        }
    elif operation == "humanize":
        performance = humanize_performance(
            score,
            performance,
            seed=int(getattr(args, "seed", 1) or 0),
            timing=_rational(getattr(args, "timing", None), Fraction(1, 100)),
            velocity=float(getattr(args, "velocity", 0.04) or 0.0),
            duration=float(getattr(args, "duration", 0.02) or 0.0),
            bars=bars,
            voices=voices,
        )
        performance_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "summary": performance_summary(score, performance),
        }
    elif operation == "swing":
        performance = swing_performance(
            score,
            performance,
            amount=_float_opt(args, "amount", 0.66),
            subdivision=_rational(getattr(args, "grid", None), Fraction(1, 2)),
            bars=bars,
            voices=voices,
        )
        performance_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "summary": performance_summary(score, performance),
        }
    elif operation == "groove":
        if not getattr(args, "template", None):
            raise ValueError("--template is required for groove")
        performance = apply_groove(
            score,
            performance,
            args.template,
            strength=_float_opt(args, "strength", 1.0),
            bars=bars,
            voices=voices,
        )
        performance_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "summary": performance_summary(score, performance),
        }
    elif operation == "quantize-performance":
        performance = quantize_performance(
            score,
            performance,
            grid=_rational(getattr(args, "grid", None), Fraction(1, 4)),
            strength=_rational(getattr(args, "strength", None), Fraction(1)),
            bars=bars,
            voices=voices,
        )
        performance_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "summary": performance_summary(score, performance),
        }
    elif operation == "quantize-score":
        score = quantize_score(
            score,
            grid=_rational(getattr(args, "grid", None), Fraction(1, 4)),
            strength=_rational(getattr(args, "strength", None), Fraction(1)),
            bars=bars,
            voices=voices,
        )
        score_changed = True
        result = {"command": "arrange", "operation": operation}
    elif operation == "set-tempo":
        doc = create_document(score, performance)
        doc = set_tempo(
            doc,
            _rational(getattr(args, "at", None), Fraction(0)),
            _rational(getattr(args, "bpm", None), Fraction(120)),
        )
        score, performance = doc.score, doc.performance
        score_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "tempo": [item.model_dump(mode="json") for item in score.tempo.events],
        }
    elif operation == "set-meter":
        doc = create_document(score, performance)
        doc = set_meter(
            doc,
            _rational(getattr(args, "at", None), Fraction(0)),
            _int_opt(args, "numerator", 4),
            _int_opt(args, "denominator", 4),
        )
        score, performance = doc.score, doc.performance
        score_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "meter": {
                "pickup": str(score.meter.pickup),
                "changes": [item.model_dump(mode="json") for item in score.meter.changes],
            },
        }
    elif operation == "set-pickup":
        doc = create_document(score, performance)
        doc = set_pickup(
            doc,
            _rational(getattr(args, "pickup", None), Fraction(0)),
            rewrite=bool(getattr(args, "rewrite", True)),
        )
        score, performance = doc.score, doc.performance
        score_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "pickup": str(score.meter.pickup),
            "length": str(score.length),
        }
    elif operation == "hints":
        hints = composition_hints(score, voices=voices)
        return {
            "command": "arrange",
            "operation": operation,
            "hints": [hint.model_dump(mode="json") for hint in hints],
        }
    elif operation == "capture-motif":
        if not getattr(args, "source_voice", None):
            raise ValueError("--source-voice is required for capture-motif")
        motif = capture_motif(
            score,
            args.source_voice,
            _rational(getattr(args, "start", None), Fraction(0)),
            _rational(getattr(args, "end", None), score.length),
            motif_id=getattr(args, "motif_id", None),
            name=getattr(args, "motif_name", "") or "",
        )
        score = add_motif(score, motif)
        score_changed = True
        result = {
            "command": "arrange",
            "operation": operation,
            "motif": motif.model_dump(mode="json"),
        }
    elif operation in (
        "develop-motif",
        "reharmonize",
        "voice-chords",
        "counterline",
        "orchestrate",
        "fit-ending",
    ):
        candidates: tuple[Any, ...]
        if operation == "develop-motif":
            motif_id = getattr(args, "motif_id", None)
            if not motif_id:
                raise ValueError("--motif-id is required for develop-motif")
            if not any(item.id == motif_id for item in score.motifs):
                if not getattr(args, "source_voice", None):
                    raise ValueError(
                        "Motif not present in score; capture requires --source-voice"
                    )
                motif = capture_motif(
                    score,
                    args.source_voice,
                    _rational(getattr(args, "start", None), Fraction(0)),
                    _rational(getattr(args, "end", None), score.length),
                    motif_id=motif_id,
                )
                score = add_motif(score, motif)
                score_changed = True
            candidates = develop_motif(
                score,
                motif_id,
                start=_rational(getattr(args, "start", None), Fraction(0)),
                transforms=tuple(_csv(getattr(args, "transforms", None))) or None,
                count=int(getattr(args, "count", 3) or 3),
                voice_id=getattr(args, "target_voice", None),
                instrument=getattr(args, "instrument", None) or "osc.piano",
                semitones=int(getattr(args, "semitones", 3) or 3),
            )
        elif operation == "reharmonize":
            candidates = reharmonize(
                score,
                chord_ids=tuple(_csv(getattr(args, "chord_ids", None))) or None,
                bars=bars,
                count=int(getattr(args, "count", 3) or 3),
                strategies=tuple(_csv(getattr(args, "strategies", None))) or None,
            )
        elif operation == "voice-chords":
            candidates = voice_chords(
                score,
                chord_ids=tuple(_csv(getattr(args, "chord_ids", None))) or None,
                bars=bars,
                styles=tuple(_csv(getattr(args, "styles", None))) or None,
                count=int(getattr(args, "count", 3) or 3),
                voice_id=getattr(args, "target_voice", None),
                instrument=getattr(args, "instrument", None) or "osc.piano",
            )
        elif operation == "counterline":
            if not getattr(args, "source_voice", None):
                raise ValueError("--source-voice is required for counterline")
            candidates = write_counterline(
                score,
                source_voice_id=args.source_voice,
                target_voice_id=getattr(args, "target_voice", None),
                styles=tuple(_csv(getattr(args, "styles", None))) or None,
                count=int(getattr(args, "count", 3) or 3),
                instrument=getattr(args, "instrument", None) or "osc.cello",
                start=_rational(getattr(args, "start", None))
                if getattr(args, "start", None) is not None
                else None,
                end=_rational(getattr(args, "end", None))
                if getattr(args, "end", None) is not None
                else None,
            )
        elif operation == "orchestrate":
            candidates = orchestrate(
                score,
                strategies=tuple(_csv(getattr(args, "strategies", None))) or None,
                count=int(getattr(args, "count", 3) or 3),
                voices=voices,
            )
        else:
            clock = None
            if getattr(args, "target_frame", None) is not None:
                clock = _clock_from_score(
                    score,
                    fps=getattr(args, "fps", None),
                    sample_rate=getattr(args, "sample_rate", None),
                )
            candidates = fit_ending(
                score,
                target_position=_rational(args.target_position)
                if getattr(args, "target_position", None) is not None
                else None,
                target_seconds=_rational(args.target_seconds)
                if getattr(args, "target_seconds", None) is not None
                else None,
                target_frame=int(args.target_frame)
                if getattr(args, "target_frame", None) is not None
                else None,
                clock=clock,
                modes=tuple(_csv(getattr(args, "strategies", None))) or None,
            )
        result = _candidate_result(args, operation, candidates)
        if score_changed and getattr(args, "output", None) is not None and "score" not in result:
            result["written"] = _write_json(args.output, score.model_dump(mode="json"))
    else:
        raise ValueError(f"Unknown arrange operation: {operation}")

    if score_changed and "score" not in result:
        result["score"] = score.model_dump(mode="json")
    elif not score_changed:
        result.setdefault("score_id", score.id)
    if performance_changed or not score_changed:
        result["performance"] = performance.model_dump(mode="json")
        result["performance_summary"] = performance_summary(score, performance)
    if getattr(args, "output", None) is not None and "written" not in result:
        result["written"] = _write_json(args.output, score.model_dump(mode="json"))
    if getattr(args, "performance_output", None) is not None:
        result["performance_written"] = _write_json(
            args.performance_output, performance.model_dump(mode="json")
        )
    return result


def _cmd_instruments(args: argparse.Namespace) -> dict[str, Any]:
    index = build_default_index()
    environment = _build_environment(args)
    if getattr(args, "coverage", False) and not getattr(args, "instrument", None):
        result = gm_coverage(index, environment)
        result["command"] = "instruments"
        result["index"] = index.summary()
        return result
    selected = getattr(args, "instrument", None)
    if selected is not None:
        entry = index.find(selected)
        if entry is None:
            known = [item.id for item in index.entries if selected in item.id][:10]
            raise ValueError(
                f"Unknown instrument {selected}"
                + (f"; similar: {', '.join(known)}" if known else "")
            )
        return {
            "command": "instruments",
            "instrument": entry.id,
            "entry": entry.model_dump(mode="json"),
            "permissions": index.permissions_for(entry.id),
            "preview": index.preview_for(entry.id),
            "instructions": [dict(item) for item in instruction_map(entry)],
            "unavailable_articulations": list(unavailable_articulations(entry)),
            "gm_coverage": gm_coverage(index, environment),
        }
    entries = list(index.entries)
    family = getattr(args, "family", None)
    engine = getattr(args, "engine", None)
    if family:
        entries = [entry for entry in entries if entry.family == family]
    if engine:
        entries = [entry for entry in entries if entry.engine == engine]
    return {
        "command": "instruments",
        "summary": index.summary(),
        "filter": {"family": family, "engine": engine},
        "entries": [entry.model_dump(mode="json") for entry in entries],
        "gm_coverage": gm_coverage(index, environment),
    }


def _audio_result(
    args: argparse.Namespace,
    *,
    require_output: bool = False,
) -> dict[str, Any]:
    plan, score, performance = _build_plan_from_args(args, default_exercise=None)
    result = render_plan_audio(plan, seed=int(getattr(args, "seed", 1) or 1))
    summary = render_plan_summary(result)
    command = "stems" if getattr(args, "scoring_action", None) == "stems" else "render"
    output_dir = getattr(args, "output_dir", None)
    output_file = getattr(args, "output", None)
    fmt = getattr(args, "audio_format", None) or "wav"
    report = None
    written: dict[str, Any] = {}
    if output_dir is not None:
        report = export_delivery(
            result,
            output_dir,
            base_name=getattr(args, "base_name", None) or "master",
            format=fmt,
            score=score,
            performance=performance,
        )
        written = {
            "master": report.master_file,
            "manifest": report.manifest_file,
            "directory": str(output_dir),
        }
    elif output_file is not None and command == "render":
        out_path = Path(output_file)
        digest, size = write_audio_file(
            out_path, result.master, format=fmt, sample_rate=plan.sample_rate
        )
        written = {
            "master": str(out_path),
            "checksum": digest,
            "bytes": size,
        }
    elif require_output:
        # Data-level stem summary without writing files is still deterministic.
        written = {}
    response: dict[str, Any] = {
        "command": command,
        "plan_id": plan.id,
        "summary": summary,
        "written": written,
    }
    if report is not None:
        response["report"] = report.model_dump(mode="json")
    if command == "stems":
        response["stems"] = {
            "master": summary["master"],
            "dry": summary["dry_stem"],
            "wet": summary["wet_stem"],
            "reconstruction": summary["mix"]["reconstruction"],
            "plan_stems": [item.model_dump(mode="json") for item in plan.stems],
        }
    return response


def _cmd_session(args: argparse.Namespace) -> dict[str, Any]:
    manifest_path = getattr(args, "manifest", None)
    if manifest_path is not None:
        path = _require_input(manifest_path, "Session manifest")
        payload = json.loads(path.read_text(encoding="utf8"))
        base = path.parent
        checks: list[dict[str, Any]] = []
        files = payload.get("files", {})
        for name in files.get("stems", {}).values() if isinstance(files.get("stems"), dict) else ():
            target = base / name
            expected = next(
                (
                    item.get("checksum")
                    for item in payload.get("stems", [])
                    if item.get("path") == name
                ),
                None,
            )
            actual = sha256_file(target) if target.is_file() else None
            checks.append(
                {
                    "file": name,
                    "exists": target.is_file(),
                    "checksum": actual,
                    "expected": expected,
                    "ok": bool(actual is not None and (expected is None or actual == expected)),
                }
            )
        master = files.get("master")
        if master:
            target = base / master
            actual = sha256_file(target) if target.is_file() else None
            expected = next(
                (
                    item.get("checksum")
                    for item in payload.get("stems", [])
                    if item.get("kind") == "master"
                ),
                None,
            )
            checks.append(
                {
                    "file": master,
                    "exists": target.is_file(),
                    "checksum": actual,
                    "expected": expected,
                    "ok": bool(actual is not None and (expected is None or actual == expected)),
                }
            )
        return {
            "command": "session",
            "manifest": str(path),
            "format": payload.get("format"),
            "name": payload.get("name"),
            "plan_id": (payload.get("plan") or {}).get("id"),
            "score_id": (payload.get("plan") or {}).get("score_id"),
            "performance_id": (payload.get("plan") or {}).get("performance_id"),
            "stems": payload.get("stems", []),
            "files": files,
            "checks": checks,
            "all_files_ok": all(item["ok"] for item in checks) if checks else True,
            "missing_packs": payload.get("missing_packs", []),
            "nondeterministic": payload.get("nondeterministic", []),
            "permissions": payload.get("permissions", {}),
            "instruments": payload.get("instruments", []),
            "editable_sources": payload.get("editable_sources", {}),
        }
    plan, score, performance = _build_plan_from_args(args, default_exercise=None)
    output_dir = getattr(args, "output_dir", None)
    if output_dir is not None:
        result = render_plan_audio(plan, seed=int(getattr(args, "seed", 1) or 1))
        report = export_delivery(
            result,
            output_dir,
            base_name=getattr(args, "base_name", None) or "master",
            format=getattr(args, "audio_format", None) or "wav",
            score=score,
            performance=performance,
        )
        return {
            "command": "session",
            "plan_id": plan.id,
            "session": plan.session.model_dump(mode="json"),
            "report": report.model_dump(mode="json"),
            "written": {
                "master": report.master_file,
                "manifest": report.manifest_file,
                "directory": str(output_dir),
            },
        }
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, plan.session.model_dump(mode="json"))
    return {
        "command": "session",
        "plan_id": plan.id,
        "session": plan.session.model_dump(mode="json"),
        "stems": [item.model_dump(mode="json") for item in plan.stems],
        "worker": worker_plan_summary(plan.worker),
        "bus_timing": [item.model_dump(mode="json") for item in plan.bus_timing],
        "compensations": [item.model_dump(mode="json") for item in plan.compensations],
        "pdc": {
            "bus_timing": [item.model_dump(mode="json") for item in plan.bus_timing],
            "compensations": [item.model_dump(mode="json") for item in plan.compensations],
        },
        "written": written,
    }


def _cmd_sync(args: argparse.Namespace) -> dict[str, Any]:
    mode = getattr(args, "mode", None) or "compare"
    if mode == "compare":
        return {
            "command": "sync",
            "mode": mode,
            "comparison": compare_tempo_and_pickup(),
        }
    if mode == "conflicts":
        return {
            "command": "sync",
            "mode": mode,
            "conflicts": conflicting_anchor_demo(),
        }
    if mode == "one-clock":
        return {
            "command": "sync",
            "mode": mode,
            "one_clock": one_clock_evidence(include_audio=bool(getattr(args, "audio", False))),
        }
    # mode == "map"
    if getattr(args, "score", None) is not None or getattr(args, "exercise", None) is not None:
        score, _performance = _source_score_performance(args, default_exercise="dry-piano")
        clock = _clock_from_score(
            score,
            fps=getattr(args, "fps", None),
            sample_rate=getattr(args, "sample_rate", None),
        )
    else:
        clock = original_clock()
    result: dict[str, Any] = {"command": "sync", "mode": mode}
    if getattr(args, "frame", None) is not None:
        frame = int(args.frame)
        seconds = clock.frame_to_seconds(frame)
        position = clock.position_at_seconds(seconds)
        result.update(
            {
                "frame": frame,
                "seconds": str(seconds),
                "position": str(position),
                "bar": clock.meter.bar_for_position(position),
                "sample": clock.seconds_to_sample(seconds),
            }
        )
    elif getattr(args, "position", None) is not None:
        position = _rational(args.position)
        seconds = clock.seconds_at(position)
        result.update(
            {
                "position": str(position),
                "seconds": str(seconds),
                "frame": clock.seconds_to_frame(seconds),
                "sample": clock.seconds_to_sample(seconds),
                "bar": clock.meter.bar_for_position(position),
            }
        )
    elif getattr(args, "bar", None) is not None:
        point = clock.bar_time_point(int(args.bar))
        result.update(point.model_dump(mode="json"))
    else:
        first_bar = 0 if clock.meter.pickup > 0 else 1
        result["bars"] = [
            clock.bar_time_point(bar).model_dump(mode="json")
            for bar in range(first_bar, first_bar + 4)
        ]
    return result


def _cmd_midi(args: argparse.Namespace) -> dict[str, Any]:
    import_path = getattr(args, "import_midi", None)
    if import_path is not None:
        source = _require_input(import_path, "MIDI file")
        score, performance, loss = import_midi_file(
            source,
            score_id=getattr(args, "score_id", None) or "midi-score",
            title=getattr(args, "title", "") or "",
        )
        written: dict[str, str] = {}
        if getattr(args, "score_output", None) is not None:
            written["score"] = _write_json(args.score_output, score.model_dump(mode="json"))
        if getattr(args, "performance_output", None) is not None:
            written["performance"] = _write_json(
                args.performance_output, performance.model_dump(mode="json")
            )
        return {
            "command": "midi",
            "operation": "import",
            "score": score.model_dump(mode="json"),
            "performance": performance.model_dump(mode="json"),
            "loss_report": loss.model_dump(mode="json"),
            "loss_summary": loss.summary(),
            "written": written,
        }
    score, performance = _source_score_performance(args, default_exercise="dry-piano")
    data, loss = export_midi(
        score,
        performance,
        ticks_per_quarter=getattr(args, "ticks_per_quarter", None),
        midi_format=int(getattr(args, "midi_format", 1) or 1),
    )
    result: dict[str, Any] = {
        "command": "midi",
        "operation": "export",
        "bytes": len(data),
        "checksum": sha256_bytes(data),
        "loss_report": loss.model_dump(mode="json"),
        "loss_summary": loss.summary(),
    }
    output = getattr(args, "output", None)
    if output is not None:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        result["written"] = str(target)
    else:
        result["midi_base64"] = base64.b64encode(data).decode("ascii")
    return result


def _cmd_musicxml(args: argparse.Namespace) -> dict[str, Any]:
    import_path = getattr(args, "import_musicxml", None)
    if import_path is not None:
        source = _require_input(import_path, "MusicXML file")
        score, performance, loss = import_musicxml_file(
            source,
            score_id=getattr(args, "score_id", None) or "musicxml-score",
            title=getattr(args, "title", "") or "",
        )
        written: dict[str, str] = {}
        if getattr(args, "score_output", None) is not None:
            written["score"] = _write_json(args.score_output, score.model_dump(mode="json"))
        if getattr(args, "performance_output", None) is not None:
            written["performance"] = _write_json(
                args.performance_output, performance.model_dump(mode="json")
            )
        return {
            "command": "musicxml",
            "operation": "import",
            "score": score.model_dump(mode="json"),
            "performance": performance.model_dump(mode="json"),
            "loss_report": loss.model_dump(mode="json"),
            "loss_summary": loss.summary(),
            "written": written,
        }
    score, performance = _source_score_performance(args, default_exercise="dry-piano")
    data, loss = export_musicxml(score, performance)
    result: dict[str, Any] = {
        "command": "musicxml",
        "operation": "export",
        "bytes": len(data),
        "checksum": sha256_bytes(data),
        "loss_report": loss.model_dump(mode="json"),
        "loss_summary": loss.summary(),
    }
    output = getattr(args, "output", None)
    if output is not None:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        result["written"] = str(target)
    else:
        result["musicxml_base64"] = base64.b64encode(data).decode("ascii")
    return result


def _cmd_audition(args: argparse.Namespace) -> dict[str, Any]:
    instrument_id = getattr(args, "instrument", None)
    if not instrument_id:
        raise ValueError("--instrument or positional instrument is required")
    environment = _build_environment(args)
    sample_rate = int(getattr(args, "sample_rate", None) or DEFAULT_SAMPLE_RATE)
    plan = audition_plan(
        instrument_id,
        environment=environment,
        articulation=getattr(args, "articulation", None),
    )
    audio, metadata = render_audition(
        instrument_id,
        articulation=getattr(args, "articulation", None),
        sample_rate=sample_rate,
        seed=int(getattr(args, "seed", 1) or 1),
        environment=environment,
    )
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    rms = float(np.sqrt(np.mean(audio * audio))) if audio.size else 0.0
    written = None
    if getattr(args, "write", None) is not None:
        digest, size = write_audio_file(
            args.write, audio, format=getattr(args, "audio_format", None) or "wav",
            sample_rate=sample_rate,
        )
        written = {
            "path": str(args.write),
            "checksum": digest,
            "bytes": size,
        }
    return {
        "command": "audition",
        "instrument": instrument_id,
        "articulation": getattr(args, "articulation", None),
        "plan": plan.model_dump(mode="json"),
        "metadata": _jsonable(metadata),
        "audio": {
            "frames": int(audio.shape[0]),
            "sample_rate": sample_rate,
            "peak": peak,
            "rms": rms,
        },
        "written": written,
    }


def _cmd_worker(args: argparse.Namespace) -> dict[str, Any]:
    plan, _score, _performance = _build_plan_from_args(args, default_exercise=None)
    start = int(getattr(args, "start_sample", None) or 0)
    end = getattr(args, "end_sample", None)
    block = getattr(args, "block_size", None)
    blocks, summary = run_worker_range(
        plan,
        start,
        int(end) if end is not None else plan.cue_length_samples,
        block_size=int(block) if block else None,
        block_deadline_ms=float(args.block_deadline_ms)
        if getattr(args, "block_deadline_ms", None) is not None
        else None,
    )
    return {
        "command": "worker",
        "plan_id": plan.id,
        "blocks": len(blocks),
        "first": blocks[0].summary() if blocks else None,
        "last": blocks[-1].summary() if blocks else None,
        "summary": summary,
    }


def _cmd_one_clock(args: argparse.Namespace) -> dict[str, Any]:
    result = one_clock_evidence(include_audio=bool(getattr(args, "audio", False)))
    if getattr(args, "audio", False):
        pedal = sustained_pedal_case()
        reverb = reverb_tail_case()
        result["audio_structures"] = {
            "pedal_held": len(pedal["plan"].seek.held_notes),
            "reverb_tail_samples": reverb["plan"].seek.tail_samples,
        }
    result["command"] = "one-clock"
    return result


def _cmd_exercises(args: argparse.Namespace) -> dict[str, Any]:
    action = getattr(args, "exercise_action", None) or "list"
    if action == "list":
        return {
            "command": "exercises",
            "exercises": exercise_catalog(),
        }
    name = getattr(args, "name", None)
    if not name:
        raise ValueError("Exercise name is required")
    exercise_result = run_exercise(
        name,
        sample_rate=int(getattr(args, "sample_rate", None) or DEFAULT_SAMPLE_RATE),
        output_dir=getattr(args, "output_dir", None),
        output_format=getattr(args, "audio_format", None) or "wav",
    )
    return {
        "command": "exercises",
        "action": "run",
        "result": exercise_result.summary,
    }


# ---------------------------------------------------------------------------
# R6 workflow commands
# ---------------------------------------------------------------------------


def _add_environment_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--soundfont")
    parser.add_argument("--soundfont-cleared", action="store_true")
    parser.add_argument("--fluidsynth")
    parser.add_argument("--sfizz")


def _parse_locks(value: str | None) -> tuple[Lock, ...]:
    if not value:
        return ()
    text = value.strip()
    path = Path(text)
    if path.is_file():
        payload = json.loads(path.read_text(encoding="utf8"))
    else:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(f"Locks must be a JSON file or JSON array: {value}") from error
    if isinstance(payload, dict):
        payload = payload.get("locks", [])
    if not isinstance(payload, list):
        raise ValueError("Locks payload must be a JSON array")
    locks = tuple(Lock.model_validate(item) for item in payload)
    if len({lock.id for lock in locks}) != len(locks):
        raise ValueError("Lock IDs must be unique")
    return locks


def _cmd_audition_inventory(args: argparse.Namespace) -> dict[str, Any]:
    requested: list[str] = list(getattr(args, "instruments", None) or [])
    for token in getattr(args, "instrument", None) or []:
        requested.append(token)
    requested.extend(_csv(getattr(args, "instrument_csv", None)))
    environment = _build_environment(args)
    sample_rate = int(getattr(args, "sample_rate", None) or 8000)
    inventory = classify_auditions(
        requested or None,
        environment=environment,
        measure=False,
    )
    measurements = []
    if getattr(args, "measure", False):
        if inventory.installed:
            inventory = measure_installed(
                inventory,
                environment=environment,
                sample_rate=sample_rate,
                seed=int(getattr(args, "seed", 1) or 1),
            )
            for candidate in inventory.installed:
                measurements.append(
                    measure_audition(
                        candidate.requested,
                        sample_rate=sample_rate,
                        seed=int(getattr(args, "seed", 1) or 1),
                        environment=environment,
                    ).model_dump(mode="json")
                )
        else:
            inventory = inventory.model_copy(update={"measured": True})
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(
            args.output,
            {
                "inventory": inventory.model_dump(mode="json"),
                "measurements": measurements,
            },
        )
    return {
        "command": "audition-inventory",
        "summary": inventory.summary(),
        "inventory": inventory.model_dump(mode="json"),
        "measurements": measurements,
        "written": written,
    }


def _cmd_edit_view(args: argparse.Namespace) -> dict[str, Any]:
    score, performance = _source_score_performance(
        args, default_exercise="dry-piano", generate_if_missing=True
    )
    bars = _parse_bars(getattr(args, "bars", None))
    fps = _rational(args.fps) if getattr(args, "fps", None) else None
    start = _rational(args.start) if getattr(args, "start", None) is not None else None
    end = _rational(args.end) if getattr(args, "end", None) is not None else None
    voices = _csv(getattr(args, "voices", None)) or None
    environment = _build_environment(args)
    view = build_edit_view(
        score,
        performance,
        bars=bars,
        start=start,
        end=end,
        voices=voices,
        fps=fps,
        sample_rate=getattr(args, "sample_rate", None),
        environment=environment,
    )
    payload = view.model_dump(mode="json")
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, payload)
    return {
        "command": "edit-view",
        "score_id": view.score_id,
        "performance_id": view.performance_id,
        "plan_id": view.plan_id,
        "summary": {
            "bars": list(view.bars),
            "piano_roll": len(view.piano_roll),
            "meter_lane": len(view.meter_lane),
            "tempo_lane": len(view.tempo_lane),
            "notation": len(view.notation),
            "velocity_lane": len(view.velocity_lane),
            "sustain_lane": len(view.sustain_lane),
            "articulation_lane": len(view.articulation_lane),
            "expression_lane": len(view.expression_lane),
        },
        "view": payload,
        "written": written,
    }


def _cmd_edit_control(args: argparse.Namespace) -> dict[str, Any]:
    score, performance = _source_score_performance(
        args, default_exercise="dry-piano", generate_if_missing=True
    )
    doc = create_document(score, performance)
    operation = args.operation
    if operation == "set-velocity":
        if getattr(args, "note_id", None) is None or getattr(args, "velocity", None) is None:
            raise ValueError("set-velocity requires --note-id and --velocity")
        doc = set_velocity(doc, args.note_id, int(args.velocity))
    elif operation == "set-articulation":
        if getattr(args, "note_id", None) is None:
            raise ValueError("set-articulation requires --note-id")
        articulation = None if getattr(args, "clear", False) else getattr(args, "articulation", None)
        if not getattr(args, "clear", False) and articulation is None:
            raise ValueError("set-articulation requires --articulation or --clear")
        doc = set_articulation(doc, args.note_id, articulation)
    elif operation == "set-expression":
        if getattr(args, "at", None) is None or getattr(args, "value", None) is None:
            raise ValueError("set-expression requires --at and --value")
        controller_value = getattr(args, "controller", 11)
        controller = 11 if controller_value is None else int(controller_value)
        doc = set_expression_point(
            doc,
            at=_rational(args.at),
            value=float(args.value),
            voice=getattr(args, "voice", None) or None,
            controller=controller,
            event_id=getattr(args, "event_id", None),
        )
    elif operation == "set-sustain-point":
        if getattr(args, "at", None) is None:
            raise ValueError("set-sustain-point requires --at")
        if bool(getattr(args, "down", False)) == bool(getattr(args, "up", False)):
            raise ValueError("set-sustain-point requires exactly one of --down or --up")
        doc = set_sustain_point(
            doc,
            at=_rational(args.at),
            down=bool(getattr(args, "down", False)),
            voice=getattr(args, "voice", None) or None,
            event_id=getattr(args, "event_id", None),
        )
    elif operation == "set-sustain-span":
        if getattr(args, "start", None) is None or getattr(args, "end", None) is None:
            raise ValueError("set-sustain-span requires --start and --end")
        doc = set_sustain_span(
            doc,
            voice=getattr(args, "voice", None) or None,
            start=_rational(args.start),
            end=_rational(args.end),
        )
    else:
        raise ValueError(f"Unknown edit-control operation: {operation}")
    written: dict[str, Any] = {}
    if getattr(args, "output", None) is not None:
        written["document"] = _write_json(args.output, doc.model_dump(mode="json"))
    if getattr(args, "performance_output", None) is not None:
        written["performance"] = _write_json(
            args.performance_output, doc.performance.model_dump(mode="json")
        )
    return {
        "command": "edit-control",
        "operation": operation,
        "score_id": doc.score.id,
        "performance_id": doc.performance.id,
        "revision": doc.revision,
        "document": doc.model_dump(mode="json"),
        "written": written,
    }


def _cmd_revise_bars(args: argparse.Namespace) -> dict[str, Any]:
    score, performance = _source_score_performance(
        args, default_exercise="dry-piano", generate_if_missing=True
    )
    phrase_start = getattr(args, "hand_phrase_start", None)
    phrase_end = getattr(args, "hand_phrase_end", None)
    if (phrase_start is None) != (phrase_end is None):
        raise ValueError("Provide both --hand-phrase-start and --hand-phrase-end")
    if phrase_start is not None:
        performance = add_hand_played_phrase(
            performance,
            phrase_id=getattr(args, "hand_phrase_id", None) or "hand-phrase-1",
            voice=getattr(args, "hand_phrase_voice", None) or None,
            start=_rational(phrase_start),
            end=_rational(phrase_end),
            label=getattr(args, "hand_phrase_label", "") or "",
        )
    doc = create_document(score, performance)
    bars = _parse_bars(getattr(args, "bars", None)) or (1,)
    fps = _rational(args.fps) if getattr(args, "fps", None) else None
    result = revise_bars_preserving_hand_played(
        doc,
        bars=bars,
        transpose_semitones=int(getattr(args, "semitones", 0) or 0),
        seed=int(getattr(args, "seed", 1) or 1),
        timing=float(args.timing) if getattr(args, "timing", None) is not None else 0.02,
        velocity=float(args.velocity) if getattr(args, "velocity", None) is not None else 0.06,
        duration=float(args.duration) if getattr(args, "duration", None) is not None else 0.02,
        articulation=float(getattr(args, "articulation", 0.0) or 0.0),
        fps=fps if fps is not None else Fraction(30),
        sample_rate=int(getattr(args, "sample_rate", None) or 48000),
        environment=_build_environment(args),
    )
    payload = result.model_dump(mode="json")
    summary = {key: value for key, value in payload.items() if key != "document"}
    written: dict[str, Any] = {}
    if getattr(args, "output", None) is not None:
        written["document"] = _write_json(args.output, payload["document"])
    if getattr(args, "performance_output", None) is not None:
        written["performance"] = _write_json(
            args.performance_output, result.document.performance.model_dump(mode="json")
        )
    return {
        "command": "revise-bars",
        "result": summary,
        "document": payload["document"],
        "written": written,
    }


def _cmd_refit_hit(args: argparse.Namespace) -> dict[str, Any]:
    score, performance = _source_score_performance(
        args, default_exercise="dry-piano", generate_if_missing=True
    )
    if getattr(args, "hit_frame", None) is None:
        raise ValueError("--hit-frame is required")
    locks = _parse_locks(getattr(args, "locks", None))
    fps = _rational(args.fps) if getattr(args, "fps", None) else Fraction(30)
    sample_rate = int(getattr(args, "sample_rate", None) or 48000)
    plan = refit_hit_plan(
        score,
        performance,
        hit_frame=int(args.hit_frame),
        ending_frame=getattr(args, "ending_frame", None),
        hit_position=_rational(args.hit_position)
        if getattr(args, "hit_position", None) is not None
        else None,
        note_id=getattr(args, "note_id", None),
        locks=locks,
        fps=fps,
        sample_rate=sample_rate,
    )
    response: dict[str, Any] = {
        "command": "refit-hit",
        "plan": plan.model_dump(mode="json"),
        "recommended": plan.recommended,
    }
    document = None
    choice_id = getattr(args, "choice", None)
    if choice_id:
        doc = create_document(score, performance)
        doc = apply_hit_refit_choice(doc, plan, choice_id)
        document = doc.model_dump(mode="json")
        response["applied_choice"] = choice_id
        response["document"] = document
    resolve_object = getattr(args, "resolve_object", None)
    resolve_choice = getattr(args, "resolve_choice", None)
    if resolve_object or resolve_choice:
        if not resolve_object or not resolve_choice:
            raise ValueError("Provide both --resolve-object and --resolve-choice")
        clock = _clock_from_score(score, fps=fps, sample_rate=sample_rate)
        application = apply_lock_resolution(
            locks,
            clock,
            object_name=resolve_object,
            resolution=resolve_choice,
        )
        response["lock_resolution"] = application.model_dump(mode="json")
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(
            args.output,
            document if document is not None else plan.model_dump(mode="json"),
        )
    response["written"] = written
    return response


def _cmd_listen_compare(args: argparse.Namespace) -> dict[str, Any]:
    choice = getattr(args, "scenario", None) or "all"
    scenarios = list(SCENARIOS) if choice == "all" else [choice]
    sample_rate = int(getattr(args, "sample_rate", None) or 16000)
    fps_rational = _rational(getattr(args, "fps", None) or 30)
    if fps_rational.denominator != 1:
        raise ValueError("listen-compare currently requires an integer fps")
    fps = int(fps_rational)
    output_dir = getattr(args, "output_dir", None)
    entries: list[dict[str, Any]] = []
    for name in scenarios:
        render = run_scenario(name, sample_rate=sample_rate, fps=fps)
        item: dict[str, Any] = {
            "scenario": name,
            "report": render.report.model_dump(mode="json"),
            "proxies": {
                metric.name: {"value": metric.value, "unit": metric.unit}
                for metric in render.report.proxies
            },
            "proxy_only": True,
            "human_listening": "not_performed",
        }
        if output_dir is not None:
            target = (
                Path(output_dir)
                if len(scenarios) == 1
                else Path(output_dir) / name
            )
            base_name = (
                getattr(args, "base_name", None) or name
                if len(scenarios) == 1
                else name
            )
            delivery = deliver_scenario(
                render,
                target,
                base_name=base_name,
                format=getattr(args, "audio_format", None) or "wav",
            )
            reopened = reopen_freeze_package(
                target / delivery.freeze_package_file,
                write_output=False,
            )
            item["delivery"] = delivery.model_dump(mode="json")
            item["reopen"] = reopened.model_dump(mode="json")
            item["delivery_dir"] = str(target)
        entries.append(item)
    response: dict[str, Any] = {
        "command": "listen-compare",
        "sample_rate": sample_rate,
        "fps": fps,
        "proxy_only": True,
        "human_listening": "not_performed",
        "scenarios": entries,
    }
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, response)
    response["written"] = written
    return response


def _cmd_reopen_freeze(args: argparse.Namespace) -> dict[str, Any]:
    package = getattr(args, "package", None)
    if package is None:
        raise ValueError("--package is required")
    environment = _build_environment(args)
    result = reopen_freeze_package(
        package,
        environment=environment,
        write_output=not bool(getattr(args, "no_write", False)),
    )
    payload = result.model_dump(mode="json")
    written = None
    if getattr(args, "output", None) is not None:
        written = _write_json(args.output, payload)
    return {
        "command": "reopen-freeze",
        "result": payload,
        "written": written,
    }


# ---------------------------------------------------------------------------
# Registration and dispatch
# ---------------------------------------------------------------------------


def _add_audio_options(parser: argparse.ArgumentParser, *, plan: bool = True) -> None:
    _add_source_options(parser, exercise=True)
    if plan:
        parser.add_argument("--plan", type=Path, help="Load a saved RenderPlan JSON")
    parser.add_argument("--plan-id", default=None)
    parser.add_argument("--fps", default=None, help="Picture rate as rational or decimal")
    parser.add_argument("--sample-rate", type=int, default=None)
    parser.add_argument("--start-sample", type=int, default=None)
    parser.add_argument("--end-sample", type=int, default=None)
    parser.add_argument("--start-position", default=None)
    parser.add_argument("--end-position", default=None)
    parser.add_argument("--preroll-samples", type=int, default=None)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--worker-buffer", type=int, default=256)
    parser.add_argument("--no-worker", action="store_true")
    parser.add_argument("--generate-performance", action="store_true")
    parser.add_argument("--soundfont")
    parser.add_argument("--soundfont-cleared", action="store_true")
    parser.add_argument("--fluidsynth")
    parser.add_argument("--sfizz")


def add_commands(commands) -> None:
    cli = commands.add_parser(
        "scoring",
        help="Scoring-to-picture, composition, instruments, mix and render commands",
    )
    sub = cli.add_subparsers(dest="scoring_action", required=True)

    from . import studio

    studio.register(sub)

    # score ---------------------------------------------------------------
    score = sub.add_parser("score", help="Create, inspect or write a score")
    _add_source_options(score, exercise=True)
    score.add_argument("--one-clock", action="store_true")
    score.add_argument("--output", type=Path)
    score.add_argument("--fps", default=None)
    score.add_argument("--sample-rate", type=int, default=None)

    # perform -------------------------------------------------------------
    perform = sub.add_parser("perform", help="Generate a linked performance")
    _add_source_options(perform, exercise=True)
    perform.add_argument("--seed", type=int, default=1)
    perform.add_argument("--performance-id", default=None)
    perform.add_argument("--timing", default=None)
    perform.add_argument("--velocity", type=float, default=0.04)
    perform.add_argument("--duration", type=float, default=0.02)
    perform.add_argument("--vibrato-voices", default=None)
    perform.add_argument("--vibrato-depth", type=float, default=0.0)
    perform.add_argument("--articulation-alternates", default=None)
    perform.add_argument("--articulation-probability", type=float, default=0.0)
    perform.add_argument("--pedal", action="store_true")
    perform.add_argument("--no-expression", action="store_true")
    perform.add_argument("--no-variation", action="store_true")
    perform.add_argument("--swing", type=float, default=None)
    perform.add_argument("--groove", default=None)
    perform.add_argument("--strength", default=None)
    perform.add_argument("--grid", default=None)
    perform.add_argument("--quantize", nargs="?", const="1/4", default=None)
    perform.add_argument("--quantize-strength", default=None)
    perform.add_argument("--bars", default=None)
    perform.add_argument("--voices", default=None)
    perform.add_argument("--output", type=Path)

    # render-plan ---------------------------------------------------------
    render_plan = sub.add_parser("render-plan", help="Build a sample-timed render plan")
    _add_audio_options(render_plan, plan=True)
    render_plan.add_argument("--output", type=Path)

    # clock ---------------------------------------------------------------
    clock = sub.add_parser("clock", help="Convert musical positions, frames and samples")
    clock.add_argument("--one-clock", action="store_true")
    clock.add_argument("--audio", action="store_true")
    _add_source_options(clock, exercise=True)
    clock.add_argument("--meter", default=None)
    clock.add_argument("--pickup", default=None)
    clock.add_argument("--bpm", default=None)
    clock.add_argument("--fps", default=None)
    clock.add_argument("--sample-rate", type=int, default=None)
    clock.add_argument("--bar", type=int, default=None)
    clock.add_argument("--position", default=None)
    clock.add_argument("--seconds", default=None)
    clock.add_argument("--frame", type=int, default=None)
    clock.add_argument("--sample", type=int, default=None)

    # spot ----------------------------------------------------------------
    spot = sub.add_parser("spot", help="Spot picture hits onto the musical clock")
    _add_source_options(spot, exercise=True)
    spot.add_argument("--hit", action="append", default=None)
    spot.add_argument("--hits", default=None)
    spot.add_argument("--beat-unit", default=None)
    spot.add_argument("--meter", default=None)
    spot.add_argument("--pickup", default=None)
    spot.add_argument("--bpm", default=None)
    spot.add_argument("--fps", default=None)
    spot.add_argument("--sample-rate", type=int, default=None)

    # arrange -------------------------------------------------------------
    arrange = sub.add_parser("arrange", help="Edit, regenerate and compose score candidates")
    _add_source_options(arrange, exercise=True)
    arrange.add_argument(
        "--operation",
        required=True,
        choices=[
            "transpose",
            "regenerate",
            "humanize",
            "swing",
            "groove",
            "quantize-performance",
            "quantize-score",
            "set-tempo",
            "set-meter",
            "set-pickup",
            "hints",
            "capture-motif",
            "develop-motif",
            "reharmonize",
            "voice-chords",
            "counterline",
            "orchestrate",
            "fit-ending",
        ],
    )
    arrange.add_argument("--output", type=Path)
    arrange.add_argument("--performance-output", type=Path)
    arrange.add_argument("--voices", default=None)
    arrange.add_argument("--bars", default=None)
    arrange.add_argument("--note-ids", default=None)
    arrange.add_argument("--semitones", type=int, default=None)
    arrange.add_argument("--seed", type=int, default=1)
    arrange.add_argument("--timing", default=None)
    arrange.add_argument("--velocity", type=float, default=None)
    arrange.add_argument("--duration", type=float, default=None)
    arrange.add_argument("--articulation", type=float, default=0.0)
    arrange.add_argument("--strength", default=None)
    arrange.add_argument("--grid", default=None)
    arrange.add_argument("--amount", type=float, default=None)
    arrange.add_argument("--template", default=None)
    arrange.add_argument("--bpm", default=None)
    arrange.add_argument("--at", default=None)
    arrange.add_argument("--numerator", type=int, default=None)
    arrange.add_argument("--denominator", type=int, default=None)
    arrange.add_argument("--pickup", default=None)
    arrange.add_argument(
        "--rewrite", action=argparse.BooleanOptionalAction, default=True
    )
    arrange.add_argument("--source-voice", default=None)
    arrange.add_argument("--target-voice", default=None)
    arrange.add_argument("--motif-id", default=None)
    arrange.add_argument("--motif-name", default="")
    arrange.add_argument("--start", default=None)
    arrange.add_argument("--end", default=None)
    arrange.add_argument("--count", type=int, default=None)
    arrange.add_argument("--transforms", default=None)
    arrange.add_argument("--strategies", default=None)
    arrange.add_argument("--styles", default=None)
    arrange.add_argument("--chord-ids", default=None)
    arrange.add_argument("--instrument", default=None)
    arrange.add_argument("--target-position", default=None)
    arrange.add_argument("--target-seconds", default=None)
    arrange.add_argument("--target-frame", type=int, default=None)
    arrange.add_argument("--candidate", type=int, default=None)
    arrange.add_argument("--fps", default=None)
    arrange.add_argument("--sample-rate", type=int, default=None)

    # instruments ---------------------------------------------------------
    instruments = sub.add_parser("instruments", help="Inspect instrument index and GM coverage")
    instruments.add_argument("instrument", nargs="?", default=None)
    instruments.add_argument("--family", default=None)
    instruments.add_argument("--engine", default=None)
    instruments.add_argument("--coverage", action="store_true")
    instruments.add_argument("--soundfont")
    instruments.add_argument("--soundfont-cleared", action="store_true")
    instruments.add_argument("--fluidsynth")
    instruments.add_argument("--sfizz")

    # render / stems ------------------------------------------------------
    for name, help_text in (
        ("render", "Synthesize, mix and write the stereo master"),
        ("stems", "Render stereo master and aligned dry/wet stems"),
    ):
        parser = sub.add_parser(name, help=help_text)
        _add_audio_options(parser, plan=True)
        parser.add_argument("--output-dir", type=Path, default=None)
        parser.add_argument("--output", type=Path, default=None)
        parser.add_argument("--base-name", default="master")
        parser.add_argument("--format", dest="audio_format", choices=["wav", "flac"], default="wav")

    # session -------------------------------------------------------------
    session = sub.add_parser("session", help="Session and delivery manifest operations")
    _add_audio_options(session, plan=True)
    session.add_argument("--manifest", type=Path, default=None)
    session.add_argument("--output-dir", type=Path, default=None)
    session.add_argument("--output", type=Path, default=None)
    session.add_argument("--base-name", default="master")
    session.add_argument("--format", dest="audio_format", choices=["wav", "flac"], default="wav")

    # sync ----------------------------------------------------------------
    sync = sub.add_parser("sync", help="Picture/music lock comparison and mapping")
    sync.add_argument(
        "--mode",
        choices=["compare", "conflicts", "one-clock", "map"],
        default="compare",
    )
    sync.add_argument("--audio", action="store_true")
    _add_source_options(sync, exercise=True)
    sync.add_argument("--frame", type=int, default=None)
    sync.add_argument("--position", default=None)
    sync.add_argument("--bar", type=int, default=None)
    sync.add_argument("--fps", default=None)
    sync.add_argument("--sample-rate", type=int, default=None)

    # midi ----------------------------------------------------------------
    midi = sub.add_parser("midi", help="Import and export Standard MIDI Files")
    _add_source_options(midi, exercise=True)
    midi.add_argument("--import-midi", dest="import_midi", type=Path, default=None)
    midi.add_argument("--ticks-per-quarter", type=int, default=None)
    midi.add_argument("--format", dest="midi_format", type=int, choices=[0, 1], default=1)
    midi.add_argument("--score-id", default=None)
    midi.add_argument("--title", default="")
    midi.add_argument("--output", type=Path, default=None)
    midi.add_argument("--score-output", type=Path, default=None)
    midi.add_argument("--performance-output", type=Path, default=None)

    # musicxml ------------------------------------------------------------
    xml = sub.add_parser("musicxml", help="Import and export MusicXML")
    _add_source_options(xml, exercise=True)
    xml.add_argument("--import-musicxml", dest="import_musicxml", type=Path, default=None)
    xml.add_argument("--score-id", default=None)
    xml.add_argument("--title", default="")
    xml.add_argument("--output", type=Path, default=None)
    xml.add_argument("--score-output", type=Path, default=None)
    xml.add_argument("--performance-output", type=Path, default=None)

    # audition ------------------------------------------------------------
    audition = sub.add_parser("audition", help="Audition an instrument or substitute")
    audition.add_argument("instrument", nargs="?", default=None)
    audition.add_argument("--instrument", dest="instrument_option", default=None)
    audition.add_argument("--articulation", default=None)
    audition.add_argument("--sample-rate", type=int, default=None)
    audition.add_argument("--seed", type=int, default=1)
    audition.add_argument("--write", type=Path, default=None)
    audition.add_argument("--format", dest="audio_format", choices=["wav", "flac"], default="wav")
    audition.add_argument("--soundfont")
    audition.add_argument("--soundfont-cleared", action="store_true")
    audition.add_argument("--fluidsynth")
    audition.add_argument("--sfizz")

    # R6 workflow commands ------------------------------------------------
    inventory = sub.add_parser(
        "audition-inventory",
        help="Classify factory, installed, missing and substituted audition patches",
    )
    inventory.add_argument("instruments", nargs="*", default=None)
    inventory.add_argument("--instrument", action="append", default=None)
    inventory.add_argument("--instruments", dest="instrument_csv", default=None)
    inventory.add_argument("--measure", action="store_true")
    inventory.add_argument("--sample-rate", type=int, default=8000)
    inventory.add_argument("--seed", type=int, default=1)
    inventory.add_argument("--output", type=Path, default=None)
    _add_environment_options(inventory)

    edit_view = sub.add_parser(
        "edit-view", help="Project score/performance lanes onto the musical clock"
    )
    _add_source_options(edit_view, exercise=True)
    edit_view.add_argument("--bars", default=None)
    edit_view.add_argument("--voices", default=None)
    edit_view.add_argument("--start", default=None)
    edit_view.add_argument("--end", default=None)
    edit_view.add_argument("--fps", default=None)
    edit_view.add_argument("--sample-rate", type=int, default=None)
    edit_view.add_argument("--seed", type=int, default=1)
    edit_view.add_argument("--output", type=Path, default=None)
    _add_environment_options(edit_view)

    edit_control = sub.add_parser(
        "edit-control", help="Edit velocity, articulation, expression or sustain controls"
    )
    _add_source_options(edit_control, exercise=True)
    edit_control.add_argument(
        "--operation",
        required=True,
        choices=[
            "set-velocity",
            "set-articulation",
            "set-expression",
            "set-sustain-point",
            "set-sustain-span",
        ],
    )
    edit_control.add_argument("--note-id", default=None)
    edit_control.add_argument("--velocity", type=int, default=None)
    edit_control.add_argument("--articulation", default=None)
    edit_control.add_argument("--clear", action="store_true")
    edit_control.add_argument("--at", default=None)
    edit_control.add_argument("--value", type=float, default=None)
    edit_control.add_argument("--voice", default=None)
    edit_control.add_argument("--controller", type=int, default=11)
    edit_control.add_argument("--event-id", default=None)
    edit_control.add_argument("--down", action="store_true")
    edit_control.add_argument("--up", action="store_true")
    edit_control.add_argument("--start", default=None)
    edit_control.add_argument("--end", default=None)
    edit_control.add_argument("--seed", type=int, default=1)
    edit_control.add_argument("--output", type=Path, default=None)
    edit_control.add_argument("--performance-output", type=Path, default=None)

    revise = sub.add_parser(
        "revise-bars", help="Revise bars while preserving a hand-played phrase"
    )
    _add_source_options(revise, exercise=True)
    revise.add_argument("--bars", default="1-2")
    revise.add_argument("--semitones", type=int, default=0)
    revise.add_argument("--seed", type=int, default=1)
    revise.add_argument("--timing", default=None)
    revise.add_argument("--velocity", type=float, default=None)
    revise.add_argument("--duration", type=float, default=None)
    revise.add_argument("--articulation", type=float, default=0.0)
    revise.add_argument("--hand-phrase-id", default="hand-phrase-1")
    revise.add_argument("--hand-phrase-voice", default=None)
    revise.add_argument("--hand-phrase-start", default=None)
    revise.add_argument("--hand-phrase-end", default=None)
    revise.add_argument("--hand-phrase-label", default="")
    revise.add_argument("--fps", default=None)
    revise.add_argument("--sample-rate", type=int, default=None)
    revise.add_argument("--output", type=Path, default=None)
    revise.add_argument("--performance-output", type=Path, default=None)
    _add_environment_options(revise)

    refit = sub.add_parser(
        "refit-hit", help="Refit a picture hit without moving the ending or with lock choices"
    )
    _add_source_options(refit, exercise=True)
    refit.add_argument("--hit-frame", type=int, required=True)
    refit.add_argument("--ending-frame", type=int, default=None)
    refit.add_argument("--hit-position", default=None)
    refit.add_argument("--note-id", default=None)
    refit.add_argument("--locks", default=None)
    refit.add_argument("--fps", default=None)
    refit.add_argument("--sample-rate", type=int, default=None)
    refit.add_argument("--seed", type=int, default=1)
    refit.add_argument("--choice", default=None)
    refit.add_argument("--resolve-object", default=None)
    refit.add_argument(
        "--resolve-choice",
        choices=["follow_picture", "follow_musical", "unresolved"],
        default=None,
    )
    refit.add_argument("--output", type=Path, default=None)

    listen = sub.add_parser(
        "listen-compare",
        help="Run deterministic listening proxy scenarios and optional delivery/freeze",
    )
    listen.add_argument(
        "--scenario", choices=[*SCENARIOS, "all"], default="all"
    )
    listen.add_argument("--sample-rate", type=int, default=16000)
    listen.add_argument("--fps", default="30")
    listen.add_argument("--output-dir", type=Path, default=None)
    listen.add_argument("--format", dest="audio_format", choices=["wav", "flac"], default="wav")
    listen.add_argument("--base-name", default=None)
    listen.add_argument("--output", type=Path, default=None)

    reopen = sub.add_parser(
        "reopen-freeze", help="Verify and render a delivered freeze package without banks"
    )
    reopen.add_argument("--package", type=Path, required=True)
    reopen.add_argument("--no-write", action="store_true")
    reopen.add_argument("--output", type=Path, default=None)
    _add_environment_options(reopen)

    # worker --------------------------------------------------------------
    worker = sub.add_parser("worker", help="Run the data-level live audio worker protocol")
    _add_audio_options(worker, plan=True)
    worker.add_argument("--block-size", type=int, default=None)
    worker.add_argument("--block-deadline-ms", type=float, default=None)

    # one-clock / exercises ----------------------------------------------
    evidence = sub.add_parser("one-clock", help="Run the one-clock acceptance evidence")
    evidence.add_argument("--audio", action="store_true")

    exercises = sub.add_parser("exercises", help="List or render focused exercises")
    exercises.add_argument("exercise_action", nargs="?", choices=["list", "run"], default="list")
    exercises.add_argument("name", nargs="?", default=None)
    exercises.add_argument("--sample-rate", type=int, default=None)
    exercises.add_argument("--output-dir", type=Path, default=None)
    exercises.add_argument("--format", dest="audio_format", choices=["wav", "flac"], default="wav")


def execute(store, args) -> dict:
    """Execute one ``scoring`` subcommand and return deterministic JSON data."""
    action = getattr(args, "scoring_action", None)
    if action in {"palette", "style", "sfx", "voice", "dub"}:
        from . import studio

        return studio.execute(args)
    if action is None:
        raise ValueError("A scoring subcommand is required")
    if action == "audition":
        chosen = getattr(args, "instrument_option", None) or getattr(args, "instrument", None)
        args.instrument = chosen
    handlers = {
        "score": _cmd_score,
        "perform": _cmd_perform,
        "render-plan": _cmd_render_plan,
        "clock": _cmd_clock,
        "spot": _cmd_spot,
        "arrange": _cmd_arrange,
        "instruments": _cmd_instruments,
        "render": _audio_result,
        "stems": _audio_result,
        "session": _cmd_session,
        "sync": _cmd_sync,
        "midi": _cmd_midi,
        "musicxml": _cmd_musicxml,
        "audition": _cmd_audition,
        "worker": _cmd_worker,
        "one-clock": _cmd_one_clock,
        "exercises": _cmd_exercises,
        "audition-inventory": _cmd_audition_inventory,
        "edit-view": _cmd_edit_view,
        "edit-control": _cmd_edit_control,
        "revise-bars": _cmd_revise_bars,
        "refit-hit": _cmd_refit_hit,
        "listen-compare": _cmd_listen_compare,
        "reopen-freeze": _cmd_reopen_freeze,
    }
    handler = handlers.get(action)
    if handler is None:
        raise ValueError(f"Unknown scoring command: {action}")
    if action in ("render", "stems"):
        result = handler(args, require_output=False)
    else:
        result = handler(args)
    return _jsonable(_stable_json(result))
