"""Scoring and instrument query handlers for the MCP `query` tool."""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from ._context import (
    scoring_clock,
    scoring_instruments,
    scoring_performance,
)


def query_score(ctx, opts: dict[str, Any]) -> dict[str, Any]:
    score, performance, source_meta = ctx.load_score_source(opts)
    action = opts.get("action", "summary")
    fps = ctx.rational_option(opts, "fps") or Fraction(30)
    sample_rate = ctx.score_int_option(opts, "sample_rate", minimum=1) or 48000
    if action == "summary":
        data = {
            "source": source_meta,
            "score": {
                "format": score.format,
                "id": score.id,
                "title": score.title,
                "composer": score.composer,
                "key": score.key.model_dump(mode="json"),
                "meter": score.meter.model_dump(mode="json"),
                "tempo": score.tempo.model_dump(mode="json"),
                "length": str(score.length),
                "bars": score.total_bars(),
                "voices": [
                    {
                        "id": voice.id,
                        "name": voice.name,
                        "instrument": voice.instrument,
                        "clef": voice.clef,
                        "staff": voice.staff,
                        "notes": len(voice.notes),
                    }
                    for voice in score.voices
                ],
                "chords": len(score.chords),
                "dynamics": len(score.dynamics),
                "sections": len(score.sections),
                "motifs": len(score.motifs),
                "repeats": len(score.repeats),
            },
            "clock": score.clock_summary(fps=fps, sample_rate=sample_rate),
            "performance": scoring_performance.performance_summary(
                score, performance
            ),
        }
    elif action == "show":
        data = {
            "source": source_meta,
            "score": score.model_dump(mode="json"),
            "performance": performance.model_dump(mode="json"),
        }
    elif action == "voices":
        data = {
            "source": source_meta,
            "voices": [
                {
                    "id": voice.id,
                    "name": voice.name,
                    "instrument": voice.instrument,
                    "staff": voice.staff,
                    "clef": voice.clef,
                    "percussion": voice.percussion,
                    "drum_kit": voice.drum_kit,
                    "transposition": voice.transposition.model_dump(mode="json"),
                    "notes": len(voice.notes),
                }
                for voice in score.voices
            ],
        }
    elif action == "voice":
        voice_id = opts.get("voice")
        if not isinstance(voice_id, str) or not voice_id:
            raise ValueError("Score voice query requires options.voice")
        voice = score.voice(voice_id)
        data = {
            "source": source_meta,
            "voice": voice.model_dump(mode="json"),
            "note_count": len(voice.notes),
        }
    elif action == "notes":
        voices_option = opts.get("voice", opts.get("voices"))
        if voices_option is None:
            voice_filter = None
        elif isinstance(voices_option, str) and voices_option:
            voice_filter = (voices_option,)
        elif isinstance(voices_option, list) and all(
            isinstance(item, str) and item for item in voices_option
        ):
            voice_filter = tuple(voices_option)
        else:
            raise ValueError(
                "Score notes filter voice must be a string or list of strings"
            )
        if voice_filter is not None:
            for voice_id in voice_filter:
                score.voice(voice_id)
        note_id = opts.get("note")
        bar = ctx.score_int_option(opts, "bar", minimum=0)
        start = ctx.rational_option(opts, "start")
        end = ctx.rational_option(opts, "end")
        if start is not None and start < 0:
            raise ValueError("Score note selection start cannot be negative")
        if end is not None and end < 0:
            raise ValueError("Score note selection end cannot be negative")
        if start is not None and end is not None and end <= start:
            raise ValueError("Score note selection end must be greater than start")
        if note_id is not None:
            if not isinstance(note_id, str) or not note_id:
                raise ValueError("Score note selection id must be a nonempty string")
            voice_obj, note_obj = score.note(note_id)
            rows = (
                []
                if voice_filter is not None and voice_obj.id not in voice_filter
                else [(voice_obj, note_obj)]
            )
        elif bar is not None:
            rows = score.bar_notes(bar, voice_filter)
        else:
            selected = set(voice_filter) if voice_filter is not None else None
            rows = [
                (voice_obj, note_obj)
                for voice_obj in score.voices
                if selected is None or voice_obj.id in selected
                for note_obj in voice_obj.notes
            ]
        if start is not None or end is not None:
            rows = [
                (voice_obj, note_obj)
                for voice_obj, note_obj in rows
                if (start is None or note_obj.end > start)
                and (end is None or note_obj.onset < end)
            ]
        rows.sort(
            key=lambda pair: (pair[1].onset, pair[0].id, pair[1].id)
        )
        data = {
            "source": source_meta,
            "count": len(rows),
            "notes": [
                {
                    "voice": voice_obj.id,
                    "bar": score.bar_of(note_obj.onset),
                    **note_obj.model_dump(mode="json"),
                }
                for voice_obj, note_obj in rows
            ],
        }
    elif action == "chords":
        chord_id = opts.get("chord")
        bar = ctx.score_int_option(opts, "bar", minimum=0)
        if chord_id is not None:
            if not isinstance(chord_id, str) or not chord_id:
                raise ValueError("Score chord selection id must be a nonempty string")
            chords = [score.chord(chord_id)]
        else:
            chords = sorted(score.chords, key=lambda item: (item.at, item.id))
            if bar is not None:
                span_start, span_end = score.meter.bar_span(bar)
                chords = [
                    chord
                    for chord in chords
                    if chord.at < span_end and chord.end > span_start
                ]
        data = {
            "source": source_meta,
            "count": len(chords),
            "chords": [
                {**chord.model_dump(mode="json"), "symbol": chord.symbol}
                for chord in chords
            ],
        }
    elif action == "sections":
        data = {
            "source": source_meta,
            "sections": [
                section.model_dump(mode="json") for section in score.sections
            ],
        }
    elif action == "clock":
        clock = scoring_clock.MusicalClock(
            meter=score.meter,
            tempo=score.tempo,
            fps=fps,
            sample_rate=sample_rate,
        )
        data = {
            "source": source_meta,
            "fps": str(clock.fps),
            "sample_rate": clock.sample_rate,
            "rounding": clock.rounding(),
        }
        bar = ctx.score_int_option(opts, "bar", minimum=0)
        position = ctx.rational_option(opts, "position")
        seconds = ctx.rational_option(opts, "seconds")
        frame = ctx.score_int_option(opts, "frame", minimum=0)
        sample = ctx.score_int_option(opts, "sample", minimum=0)
        if bar is not None:
            point = clock.bar_time_point(bar)
            data["query"] = {
                "bar": bar,
                "start_frame": clock.bar_start_frame(bar),
                "start_sample": clock.bar_start_sample(bar),
                "start_seconds": str(clock.bar_start_seconds(bar)),
                "point": point.model_dump(mode="json"),
            }
        elif position is not None:
            data["query"] = {
                "position": str(position),
                "bar": clock.meter.bar_for_position(position),
                "point": clock.position_time_point(position).model_dump(
                    mode="json"
                ),
            }
        elif seconds is not None:
            resolved = clock.position_at_seconds(seconds)
            point = clock.position_time_point(resolved)
            data["query"] = {
                "seconds": str(seconds),
                "position": str(resolved),
                "bar": clock.meter.bar_for_position(resolved),
                "frame": point.frame,
                "sample": point.sample,
            }
        elif frame is not None:
            resolved_seconds = clock.frame_to_seconds(frame)
            resolved_position = clock.position_at_seconds(resolved_seconds)
            data["query"] = {
                "frame": frame,
                "seconds": str(resolved_seconds),
                "sample": clock.seconds_to_sample(resolved_seconds),
                "position": str(resolved_position),
                "bar": clock.meter.bar_for_position(resolved_position),
            }
        elif sample is not None:
            resolved_seconds = clock.sample_to_seconds(sample)
            resolved_position = clock.position_at_seconds(resolved_seconds)
            data["query"] = {
                "sample": sample,
                "seconds": str(resolved_seconds),
                "frame": clock.seconds_to_frame(resolved_seconds),
                "position": str(resolved_position),
                "bar": clock.meter.bar_for_position(resolved_position),
            }
        else:
            data["summary"] = score.clock_summary(
                fps=fps, sample_rate=sample_rate
            )
            data["bars"] = [
                clock.bar_time_point(bar.number).model_dump(mode="json")
                for bar in score.meter.bars_until(score.length)
            ]
    elif action == "performance":
        data = {
            "source": source_meta,
            "summary": scoring_performance.performance_summary(
                score, performance
            ),
            "performance": performance.model_dump(mode="json"),
        }
    elif action in ("edit_view", "edit-view"):
        from ..scoring.edit_to_picture import build_edit_view

        bars = opts.get("bars")
        voices = opts.get("voices")
        if bars is not None:
            if not isinstance(bars, list) or any(
                isinstance(item, bool) or not isinstance(item, int)
                for item in bars
            ):
                raise ValueError("Score edit_view bars must be a list of integers")
        if voices is not None:
            if not isinstance(voices, list) or any(
                not isinstance(item, str) or not item for item in voices
            ):
                raise ValueError("Score edit_view voices must be a list of strings")
        view = build_edit_view(
            score,
            performance,
            bars=bars,
            voices=voices,
            fps=fps,
            sample_rate=sample_rate,
        )
        data = {"source": source_meta, "view": view.model_dump(mode="json")}
    elif action in ("render_plan", "render-plan"):
        plan = ctx.score_plan_from_options(score, performance, opts)
        include_plan = opts.get("include_plan", False)
        if not isinstance(include_plan, bool):
            raise ValueError("Scoring option include_plan must be a boolean")
        data = {
            "source": source_meta,
            "summary": ctx.score_plan_summary(plan),
        }
        if include_plan:
            data["plan"] = plan.model_dump(mode="json")
    else:
        raise ValueError(
            "Score query action must be summary, show, voices, voice, notes, "
            "chords, sections, clock, performance, edit_view or render_plan"
        )
    return data


def query_instruments(
    ctx, search: str, opts: dict[str, Any], *, revision: int
) -> dict[str, Any]:
    action = opts.get("action", "index")
    instrument_index = ctx.instruments_index()
    if action in ("auditions", "audition-inventory"):
        from ..scoring.audition_inventory import classify_auditions

        requested = opts.get("requested")
        if requested is not None and (
            not isinstance(requested, list)
            or any(
                not isinstance(item, str) or not item
                for item in requested
            )
        ):
            raise ValueError(
                "Audition inventory requested must be a list of instrument IDs"
            )
        inventory = classify_auditions(
            requested=requested, index=instrument_index
        )
        return {"revision": revision, **inventory.model_dump(mode="json")}
    if action != "index":
        raise ValueError(
            "Instrument query action must be index or auditions"
        )
    instrument_id = opts.get("instrument")
    if instrument_id is not None:
        if not isinstance(instrument_id, str) or not instrument_id:
            raise ValueError("Instrument id must be a nonempty string")
        entry = instrument_index.entry(instrument_id)
        data = {
            "summary": instrument_index.summary(),
            "instrument": entry.model_dump(mode="json"),
            "permissions": entry.permissions_metadata(),
            "preview": instrument_index.preview_for(instrument_id),
            "instruction_map": list(
                scoring_instruments.instruction_map(entry)
            ),
        }
    else:
        family = opts.get("family")
        engine = opts.get("engine")
        if family is not None and not isinstance(family, str):
            raise ValueError("Instrument family filter must be a string")
        if engine is not None and not isinstance(engine, str):
            raise ValueError("Instrument engine filter must be a string")
        coverage = opts.get("coverage", False)
        if not isinstance(coverage, bool):
            raise ValueError("Instrument coverage option must be a boolean")
        rows = instrument_index.entries
        if family is not None:
            rows = tuple(row for row in rows if row.family == family)
        if engine is not None:
            rows = tuple(row for row in rows if row.engine == engine)
        data = {
            "summary": instrument_index.summary(),
            "count": len(rows),
            "filters": {"family": family, "engine": engine},
            "instruments": [
                {
                    "id": row.id,
                    "name": row.name,
                    "family": row.family,
                    "engine": row.engine,
                    "program": row.program,
                    "drum_kit": row.drum_kit,
                    "articulations": [item.name for item in row.articulations],
                    "dependencies": list(row.dependencies),
                }
                for row in rows
            ],
        }
        if coverage:
            data["coverage"] = scoring_instruments.gm_coverage(
                instrument_index
            )
    return {"revision": revision, **data}
