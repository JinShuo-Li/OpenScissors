"""Generate beat-aligned lyric caption cues from lines and beat timing."""

import math
import re

from openscissors.captions import Cue, Style
from openscissors.component_support import (
    caption_style_from_tokens,
    cue_style_names,
    ensure_unique_style_name,
    font_file_token,
    owned_cue_ids,
    owned_style_names,
)
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Captions
from openscissors.timing import FrameRange

_SENTENCE_END = (".", "?", "!", "…", "。", "！", "？")
_CLOSE_CHARS = set(",.;:!?%)]}»”’…。，；：！？、）】》」』")
_OPEN_CHARS = set("([{«“‘（【《「『")
_CJK_RANGE = (
    (0x2E80, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFE30, 0xFE4F),
    (0xFF00, 0xFFEF),
    (0x20000, 0x2FA1F),
)
_SPEAKER_BREAK = re.compile(r"[,\r\n]+")


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(start <= code <= end for start, end in _CJK_RANGE)


def _needs_space(previous: str, following: str) -> bool:
    if not previous or not following:
        return False
    if following[0] in _CLOSE_CHARS or previous[-1] in _OPEN_CHARS:
        return False
    if _is_cjk(previous[-1]) or _is_cjk(following[0]):
        return False
    if previous.endswith("—") or previous.endswith("–"):
        return False
    return True


def _join_words(parts) -> str:
    result = ""
    for raw in parts:
        text = (raw or "").strip()
        if not text:
            continue
        if not result:
            result = text
        elif _needs_space(result[-1], text[0]):
            result += " " + text
        else:
            result += text
    return result.strip()


def _clean_speaker(value) -> str:
    if not isinstance(value, str):
        return ""
    return _SPEAKER_BREAK.sub(" ", value).strip()


def _normalize_line(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _parse_lines(raw) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise ValueError(
            "inputs.lines must be a list of strings or objects with text and optional speaker"
        )
    lines = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            text = _normalize_line(item)
            speaker = ""
        elif isinstance(item, dict):
            unknown = sorted(set(item) - {"text", "speaker"})
            if unknown:
                raise ValueError(f"Unknown lyric line field: {unknown[0]}")
            text_raw = item.get("text")
            if not isinstance(text_raw, str):
                raise ValueError(f"Lyric line {index + 1} requires a text string")
            text = _normalize_line(text_raw)
            speaker_raw = item.get("speaker", "")
            if not isinstance(speaker_raw, str):
                raise ValueError(f"Lyric line {index + 1} speaker must be a string")
            speaker = _clean_speaker(speaker_raw)
        else:
            raise ValueError(
                f"Lyric line {index + 1} must be a string or an object with text"
            )
        if not text:
            raise ValueError(f"Lyric line {index + 1} must not be blank")
        lines.append({"text": text, "speaker": speaker})
    return lines


def _parse_frame(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer frame")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{label} must be an integer frame")
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            pass
    raise ValueError(f"{label} must be an integer frame")


def _parse_beats(raw) -> list[int]:
    if not isinstance(raw, list):
        raise ValueError("inputs.beats must be a list of timeline frame integers")
    values = []
    for index, item in enumerate(raw):
        frame = _parse_frame(item, f"inputs.beats[{index}]")
        if frame < 0:
            raise ValueError("inputs.beats frames must be non-negative")
        values.append(frame)
    return sorted(set(values))


def _parse_spans(raw, line_count: int) -> list[FrameRange]:
    if not isinstance(raw, list):
        raise ValueError("inputs.spans must be a list of span objects with start and end")
    if len(raw) != line_count:
        raise ValueError(
            f"inputs.spans must provide exactly {line_count} spans (one per lyric line), "
            f"got {len(raw)}"
        )
    spans = []
    previous_end = None
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(
                f"inputs.spans[{index}] must be an object with start and end"
            )
        unknown = sorted(set(item) - {"start", "end"})
        if unknown:
            raise ValueError(f"Unknown span field: {unknown[0]}")
        if "start" not in item or "end" not in item:
            raise ValueError(f"inputs.spans[{index}] requires start and end")
        start = _parse_frame(item["start"], f"inputs.spans[{index}].start")
        end = _parse_frame(item["end"], f"inputs.spans[{index}].end")
        if start < 0:
            raise ValueError("inputs.spans start frames must be non-negative")
        if end <= start:
            raise ValueError("inputs.spans entries must have end after start")
        if previous_end is not None and start < previous_end:
            raise ValueError("inputs.spans entries must be ordered and non-overlapping")
        spans.append(FrameRange(start=start, end=end))
        previous_end = end
    return spans


def _overlaps_window(span: FrameRange, window: FrameRange | None) -> bool:
    if window is None:
        return True
    return span.end > window.start and span.start < window.end


def _cue_lines(base_cues, window: FrameRange | None):
    lines = []
    ordered = sorted(
        base_cues,
        key=lambda cue: (cue.span.start, cue.span.end, cue.id or ""),
    )
    for cue in ordered:
        if not _overlaps_window(cue.span, window):
            continue
        text = _normalize_line(cue.text)
        if not text:
            continue
        lines.append(
            {
                "text": text,
                "speaker": _clean_speaker(cue.speaker),
                "source_cue": cue.id,
                "observation_ids": [],
            }
        )
    return lines


def _observation_lines(ctx, params):
    fps = ctx.sequence.fps
    rows = ctx.observations(("word", "speech"), tracks=ctx.tracks())["occurrences"]
    word_rows = [
        row
        for row in rows
        if row.get("kind") == "word" and str(row.get("text") or "").strip()
    ]
    speech_rows = [
        row
        for row in rows
        if row.get("kind") == "speech" and str(row.get("text") or "").strip()
    ]
    chosen = word_rows if word_rows else speech_rows
    ordered = sorted(
        chosen,
        key=lambda row: (
            int(row["start"]),
            int(row["end"]) if row.get("end") is not None else int(row["start"]),
            str(row.get("observation") or ""),
            str(row.get("asset") or ""),
        ),
    )
    max_gap = params.max_gap_ms * fps / 1000
    max_duration = params.max_duration_ms * fps / 1000
    groups = []
    current = []
    for row in ordered:
        if not current:
            current = [row]
            continue
        previous = current[-1]
        prev_speaker = _clean_speaker(previous.get("speaker", ""))
        next_speaker = _clean_speaker(row.get("speaker", ""))
        gap = int(row["start"]) - int(
            previous["end"] if previous.get("end") is not None else previous["start"]
        )
        speaker_change = (
            params.split_speakers
            and prev_speaker != next_speaker
            and bool(prev_speaker or next_speaker)
        )
        row_end = int(row["end"]) if row.get("end") is not None else int(row["start"])
        duration = row_end - int(current[0]["start"])
        punctuation = (
            params.split_on_punctuation
            and str(previous.get("text") or "").strip().endswith(_SENTENCE_END)
        )
        if (
            speaker_change
            or gap > max_gap
            or len(current) >= params.max_words
            or duration > max_duration
            or punctuation
        ):
            groups.append(current)
            current = [row]
        else:
            current.append(row)
    if current:
        groups.append(current)
    lines = []
    for group in groups:
        text = _normalize_line(
            _join_words([str(row.get("text") or "") for row in group])
        )
        if not text:
            continue
        lines.append(
            {
                "text": text,
                "speaker": _clean_speaker(group[0].get("speaker", "")),
                "source_cue": None,
                "observation_ids": [
                    str(row.get("observation"))
                    for row in group
                    if row.get("observation")
                ],
            }
        )
    return lines


def _observation_beats(ctx):
    rows = ctx.observations(("beat",), tracks=ctx.tracks())["occurrences"]
    beats = set()
    for row in rows:
        frame = int(row["start"])
        if ctx.window is not None and not (ctx.window.start <= frame < ctx.window.end):
            continue
        beats.add(frame)
    return sorted(beats)


def _beat_spans(beats: list[int], line_count: int, beats_per_line: int):
    spans = []
    placements = []
    if len(beats) < 2 or line_count <= 0:
        return spans, placements
    last_index = len(beats) - 1
    for line_index in range(line_count):
        start_index = line_index * beats_per_line
        if start_index >= last_index:
            break
        end_index = min(start_index + beats_per_line, last_index)
        start = beats[start_index]
        end = beats[end_index]
        if end <= start:
            break
        spans.append(FrameRange(start=start, end=end))
        placements.append({"start_beat": start_index, "end_beat": end_index})
    return spans, placements


def _style_from_tokens(ctx, name: str) -> Style:
    style = caption_style_from_tokens(
        ctx,
        name,
        role="lyrics",
        alignment=2,
        margin=96,
        margin_x=0,
        size=56,
        box=False,
    )
    font_file = font_file_token(ctx, "caption.lyrics_font_file")
    if font_file:
        style = Style.model_validate(
            {**style.model_dump(mode="json"), "font_file": font_file}
        )
    return style


def _own_cue(ctx, seq_id: str, cue: Cue):
    dumped = cue.model_dump(mode="json")
    return [
        ctx.own(f"sequences/{seq_id}/cues/{cue.id}/{field}", dumped[field])
        for field in Cue.model_fields
    ]


def _own_style(ctx, seq_id: str, style: Style):
    dumped = style.model_dump(mode="json")
    return [
        ctx.own(f"sequences/{seq_id}/styles/{style.name}/{field}", dumped[field])
        for field in Style.model_fields
    ]


def _analysis_assets(ctx):
    project = ctx.project
    seq = ctx.sequence
    assets = sorted(
        {
            clip.asset
            for track in seq.tracks
            if track.kind == "audio"
            for clip in track.clips
            if clip.enabled and project.asset(clip.asset).kind == "media"
        }
    )
    if not assets:
        assets = sorted(
            {
                clip.asset
                for track in seq.tracks
                for clip in track.clips
                if clip.enabled and project.asset(clip.asset).kind == "media"
            }
        )
    return assets


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    existing = ctx.existing
    existing_meta = existing.metadata or {} if existing is not None else {}
    owned_cues = owned_cue_ids(ctx)
    owned_styles = owned_style_names(ctx)
    style_name = ensure_unique_style_name(
        params.style_name, cue_style_names(ctx), owned_styles
    )
    base_cues = [
        cue for cue in seq.cues if cue.id is None or cue.id not in owned_cues
    ]
    base_styles = [style for style in seq.styles if style.name not in owned_styles]

    raw_input_lines = None
    if "lines" in ctx.inputs:
        raw_input_lines = ctx.inputs["lines"]
    elif existing is not None and isinstance(existing_meta.get("input_lines"), list):
        raw_input_lines = existing_meta["input_lines"]
    input_lines = _parse_lines(raw_input_lines) if raw_input_lines is not None else None

    raw_input_beats = None
    if "beats" in ctx.inputs:
        raw_input_beats = ctx.inputs["beats"]
    elif existing is not None and isinstance(existing_meta.get("input_beats"), list):
        raw_input_beats = existing_meta["input_beats"]
    input_beats = _parse_beats(raw_input_beats) if raw_input_beats is not None else None

    raw_spans = None
    if "spans" in ctx.inputs:
        raw_spans = ctx.inputs["spans"]
    elif existing is not None and isinstance(existing_meta.get("input_spans"), list):
        raw_spans = existing_meta["input_spans"]

    lines = []
    if input_lines is not None:
        line_source = "inputs.lines"
        lines = [dict(line) for line in input_lines]
    elif params.source == "cues":
        line_source = "cues"
        lines = _cue_lines(base_cues, ctx.window)
    elif params.source == "observations":
        line_source = "observations"
        lines = _observation_lines(ctx, params)
    else:
        cue_lines = _cue_lines(base_cues, ctx.window)
        if cue_lines:
            line_source = "cues"
            lines = cue_lines
        else:
            line_source = "observations"
            lines = _observation_lines(ctx, params)

    spans = []
    placements = []
    beats: list[int] = []
    timing_source = "none"
    if raw_spans is not None:
        spans = _parse_spans(raw_spans, len(lines))
        timing_source = "inputs.spans"
        if input_beats is not None:
            beats = input_beats
    else:
        if input_beats is not None:
            beats = input_beats
            timing_source = "inputs.beats"
        else:
            beats = _observation_beats(ctx)
            timing_source = "beat_observations" if beats else "none"
        spans, placements = _beat_spans(beats, len(lines), params.beats_per_line)

    missing_lines = not bool(lines)
    if raw_spans is not None:
        missing_beats = False
        insufficient_beats = False
    else:
        missing_beats = len(beats) == 0
        insufficient_beats = 0 < len(beats) < 2 or bool(lines) and bool(spans) and len(
            spans
        ) < len(lines)
    if missing_lines:
        fallback_reason = "no_lines"
    elif not spans:
        fallback_reason = "missing_beats" if missing_beats else "insufficient_beats"
    elif len(spans) < len(lines):
        fallback_reason = "insufficient_beats"
        insufficient_beats = True
    else:
        fallback_reason = None

    used_ids = {cue.id for cue in base_cues if cue.id is not None}
    generated_cues = []
    line_metadata = []
    for index, span in enumerate(spans):
        line = lines[index]
        speaker = _clean_speaker(line.get("speaker", ""))
        base_id = f"{params.cue_prefix}-{index + 1}"
        cue_id = base_id
        suffix = 2
        while cue_id in used_ids:
            cue_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(cue_id)
        cue = Cue(
            id=cue_id,
            span=span,
            text=line["text"],
            style=style_name,
            speaker=speaker,
        )
        generated_cues.append(cue)
        entry = {
            "id": cue_id,
            "index": index + 1,
            "text": line["text"],
            "speaker": speaker,
            "span": span.model_dump(mode="json"),
            "source": line_source,
            "source_cue": line.get("source_cue"),
            "observation_ids": list(line.get("observation_ids", [])),
        }
        if placements:
            entry["start_beat"] = placements[index]["start_beat"]
            entry["end_beat"] = placements[index]["end_beat"]
        line_metadata.append(entry)

    new_style_names = {style_name} if generated_cues else set()
    referenced_styles = {cue.style for cue in base_cues} | {
        part.style for cue in base_cues for part in cue.emphasis
    }
    dangling = sorted(
        (owned_styles - new_style_names).intersection(referenced_styles)
    )
    if dangling:
        raise ValueError(
            "Existing cues reference the previous generated caption style(s) "
            f"{', '.join(dangling)}; detach or retarget those cues before renaming styles"
        )

    stored_input_lines = input_lines
    stored_input_beats = input_beats
    stored_input_spans = (
        [span.model_dump(mode="json") for span in spans]
        if raw_spans is not None
        else None
    )

    analysis_assets = []
    tasks = []
    if missing_lines or missing_beats or insufficient_beats:
        analysis_assets = _analysis_assets(ctx)
        if missing_lines:
            for asset in analysis_assets:
                tasks.append(
                    TaskRequest(
                        kind="analysis",
                        asset=asset,
                        stream="audio",
                        provider="word-timestamps",
                        description="Transcribe lyric lines for beat-aligned captions.",
                    )
                )
        if missing_beats or insufficient_beats:
            for asset in analysis_assets:
                tasks.append(
                    TaskRequest(
                        kind="analysis",
                        asset=asset,
                        stream="audio",
                        provider="beat-grid",
                        description="Detect a beat grid to align lyric captions.",
                    )
                )

    def fallback_metadata(cue_ids, style_names, cue_count, style_count, lines_info):
        return {
            "cue_ids": cue_ids,
            "style_names": style_names,
            "cue_count": cue_count,
            "style_count": style_count,
            "line_count": len(lines),
            "requested_line_count": len(lines),
            "timed_line_count": cue_count,
            "missing_line_count": max(0, len(lines) - cue_count),
            "line_source": line_source,
            "timing_source": timing_source,
            "beat_count": len(beats),
            "beats_per_line": params.beats_per_line,
            "input_lines": stored_input_lines,
            "input_beats": stored_input_beats,
            "input_spans": stored_input_spans,
            "lines": lines_info,
            "fallback": fallback_reason is not None,
            "fallback_reason": fallback_reason,
            "missing_lines": missing_lines,
            "missing_beats": missing_beats,
            "insufficient_beats": insufficient_beats,
        }

    if not generated_cues:
        hints = []
        if missing_lines:
            fallback_text = (
                "No lyric lines were provided in inputs.lines and no existing caption "
                "cues or word/speech observations contained text; no lyric cues were "
                "generated. Supply inputs.lines or transcribe speech and update."
            )
        elif fallback_reason == "missing_beats":
            fallback_text = (
                "No beat observations or explicit inputs.beats/inputs.spans were provided; "
                "lyric lines could not be timed. Import beat observations, supply timing, "
                "or run beat analysis and update."
            )
        else:
            fallback_text = (
                f"Only {len(beats)} beat(s) are available; at least 2 ordered beats are "
                "needed to align lyric lines. Add beat positions or explicit spans and update."
            )
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=fallback_text,
                commands=(
                    "observe query --timeline --kind beat",
                    "observe query --timeline --kind word",
                    "analyze",
                ),
                fallback=True,
                details={
                    "line_source": line_source,
                    "timing_source": timing_source,
                    "line_count": len(lines),
                    "beat_count": len(beats),
                    "assets": analysis_assets,
                },
            )
        )
        operations = ()
        if existing is not None and (
            tuple(base_cues) != seq.cues or tuple(base_styles) != seq.styles
        ):
            operations = (
                Captions(
                    sequence=seq.id,
                    cues=tuple(base_cues),
                    styles=tuple(base_styles),
                ),
            )
        return Proposal(
            operations=operations,
            generated=(),
            tasks=tuple(tasks),
            affected=(),
            hints=tuple(hints),
            metadata=fallback_metadata([], [], 0, 0, []),
        )

    style = _style_from_tokens(ctx, style_name)
    final_cues = [*base_cues, *generated_cues]
    final_styles = [*base_styles, style]
    generated = []
    for cue in generated_cues:
        generated.extend(_own_cue(ctx, seq.id, cue))
    generated.extend(_own_style(ctx, seq.id, style))
    operation = Captions(
        sequence=seq.id,
        cues=tuple(final_cues),
        styles=tuple(final_styles),
    )
    affected = tuple(cue.span for cue in generated_cues)
    hints = []
    if fallback_reason is not None:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    f"Only {len(generated_cues)} of {len(lines)} lyric lines fit on "
                    f"{len(beats)} beats with beats_per_line={params.beats_per_line}; "
                    "remaining lines were omitted. Add beats or lower beats_per_line and "
                    "update."
                ),
                commands=("observe query --timeline --kind beat", "inspect plan"),
                fallback=True,
                details={
                    "generated_lines": len(generated_cues),
                    "requested_lines": len(lines),
                    "beat_count": len(beats),
                    "beats_per_line": params.beats_per_line,
                },
            )
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Review beat-aligned lyric cues and their bottom-centered style; lyric "
                "cues are ordinary editable cues and timing can be adjusted directly or "
                "by changing beats, spans or beats_per_line."
            ),
            commands=("inspect captions --scope bounds", "inspect sheet"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
            details={
                "cues": len(generated_cues),
                "lines": len(lines),
                "line_source": line_source,
                "timing_source": timing_source,
                "beat_count": len(beats),
                "beats_per_line": params.beats_per_line,
            },
        )
    )
    metadata = fallback_metadata(
        [cue.id for cue in generated_cues],
        [style.name],
        len(generated_cues),
        1,
        line_metadata,
    )
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=tuple(tasks),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
