"""Generate top-positioned speaker label cues from cue or observation speakers."""

import re

from openscissors.captions import Cue, Style
from openscissors.component_support import (
    caption_style_from_tokens,
    cue_style_names,
    ensure_unique_style_name,
    font_file_token,
    owned_cue_ids,
    owned_style_names,
    sanitize_id,
)
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Captions
from openscissors.timing import FrameRange

_SPEAKER_BREAK = re.compile(r"[,\r\n]+")


def _clean_speaker(value) -> str:
    if not isinstance(value, str):
        return ""
    return _SPEAKER_BREAK.sub(" ", value).strip()


def _parse_labels(raw, label: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object mapping speaker names to labels")
    result = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{label} keys must be non-empty speaker name strings")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} values must be non-empty label strings")
        result[key] = value
    return result


def _resolve_labels(ctx):
    mapping = dict(ctx.params.labels)
    if "labels" in ctx.inputs:
        input_labels = _parse_labels(ctx.inputs["labels"], "inputs.labels")
    elif ctx.existing is not None:
        stored = (ctx.existing.metadata or {}).get("input_labels")
        input_labels = (
            _parse_labels(stored, "stored input_labels")
            if isinstance(stored, dict)
            else {}
        )
    else:
        input_labels = {}
    mapping.update(input_labels)
    return mapping, input_labels


def _style_from_tokens(ctx, name: str) -> Style:
    style = caption_style_from_tokens(
        ctx,
        name,
        role="label",
        alignment=8,
        margin=48,
        margin_x=0,
        size=32,
        box=False,
    )
    font_file = font_file_token(ctx, "caption.label_font_file")
    if font_file:
        style = Style.model_validate(
            {**style.model_dump(mode="json"), "font_file": font_file}
        )
    return style


def _overlaps_window(span: FrameRange, window: FrameRange | None) -> bool:
    if window is None:
        return True
    return span.end > window.start and span.start < window.end


def _cue_units(base_cues, window: FrameRange | None):
    units = []
    for cue in sorted(
        base_cues,
        key=lambda item: (item.span.start, item.span.end, item.id or ""),
    ):
        speaker = _clean_speaker(cue.speaker)
        if not speaker or not _overlaps_window(cue.span, window):
            continue
        end = cue.span.end if cue.span.end > cue.span.start else cue.span.start + 1
        units.append(
            {
                "start": cue.span.start,
                "end": end,
                "speaker": speaker,
                "cue": cue.id,
            }
        )
    return units


def _observation_units(ctx):
    tracks = ctx.tracks()
    report = ctx.observations(("word", "speech"), tracks=tracks)
    rows = report["occurrences"]
    word_rows = [
        row
        for row in rows
        if row.get("kind") == "word"
        and str(row.get("text") or "").strip()
        and _clean_speaker(row.get("speaker", ""))
    ]
    speech_rows = [
        row
        for row in rows
        if row.get("kind") == "speech"
        and _clean_speaker(row.get("speaker", ""))
    ]
    if word_rows:
        chosen, kind = word_rows, "word"
    elif speech_rows:
        chosen, kind = speech_rows, "speech"
    else:
        chosen, kind = [], None
    units = []
    for row in chosen:
        start = int(row["start"])
        end = row.get("end")
        end = start + 1 if end is None or int(end) <= start else int(end)
        units.append(
            {
                "start": start,
                "end": end,
                "speaker": _clean_speaker(row.get("speaker", "")),
                "cue": None,
                "observation": row.get("observation"),
            }
        )
    return units, kind


def _group_turns(units, max_gap):
    ordered = sorted(
        units,
        key=lambda item: (
            item["start"],
            item["end"],
            item["speaker"],
            str(item.get("observation") or item.get("cue") or ""),
        ),
    )
    turns = []
    current = None
    for unit in ordered:
        if (
            current is not None
            and unit["speaker"] == current["speaker"]
            and unit["start"] - current["end"] <= max_gap
        ):
            current["end"] = max(current["end"], unit["end"])
            current["units"].append(unit)
        else:
            if current is not None:
                turns.append(current)
            current = {
                "start": unit["start"],
                "end": unit["end"],
                "speaker": unit["speaker"],
                "units": [unit],
            }
    if current is not None:
        turns.append(current)
    return turns


def _label_text(speaker: str, template: str, mapping: dict[str, str]) -> str:
    if speaker in mapping:
        text = mapping[speaker].strip()
    else:
        try:
            text = template.format(speaker=speaker).strip()
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"Invalid label_template: {exc}") from exc
    if not text:
        raise ValueError(f"Speaker label text is empty for speaker {speaker!r}")
    return text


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
    fps = seq.fps
    existing = ctx.existing
    owned_cues = owned_cue_ids(ctx)
    owned_styles = owned_style_names(ctx)
    style_name = ensure_unique_style_name(
        params.style_name, cue_style_names(ctx), owned_styles
    )
    base_cues = [
        cue for cue in seq.cues if cue.id is None or cue.id not in owned_cues
    ]
    base_styles = [style for style in seq.styles if style.name not in owned_styles]
    mapping, input_labels = _resolve_labels(ctx)

    has_cue_speakers = any(_clean_speaker(cue.speaker) for cue in base_cues)
    if params.source == "cues":
        source_mode = "cues"
        observation_kind = None
    elif params.source == "observations":
        source_mode = "observations"
        observation_kind = None
    else:
        source_mode = "cues" if has_cue_speakers else "observations"
        observation_kind = None

    if source_mode == "cues":
        units = _cue_units(base_cues, ctx.window)
    else:
        units, observation_kind = _observation_units(ctx)

    max_gap = params.max_gap_ms * fps / 1000
    turns = _group_turns(units, max_gap)
    group_count = len(turns)
    if params.max_turns > 0:
        selected_turns = turns[: params.max_turns]
    else:
        selected_turns = turns
    truncated_turns = group_count - len(selected_turns)

    lead_frames = max(1, round(params.lead_ms * fps / 1000))
    used_ids = {cue.id for cue in base_cues if cue.id is not None}
    generated_cues = []
    turn_metadata = []
    label_texts = {}
    used_ids_by_turn = []
    for index, turn in enumerate(selected_turns, start=1):
        speaker = turn["speaker"]
        start = turn["start"]
        end = turn["end"]
        if ctx.window is not None:
            start = max(start, ctx.window.start)
            end = min(end, ctx.window.end)
        if end <= start:
            continue
        if params.label_mode == "lead":
            end = min(end, start + lead_frames)
        span = FrameRange(start=start, end=end)
        text = _label_text(speaker, params.label_template, mapping)
        stem = sanitize_id(f"{params.cue_prefix}-{speaker}", "speaker")
        base_id = f"{stem}-{index}"
        cue_id = base_id
        suffix = 2
        while cue_id in used_ids:
            cue_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(cue_id)
        cue = Cue(
            id=cue_id,
            span=span,
            text=text,
            style=style_name,
            speaker=speaker,
        )
        generated_cues.append(cue)
        label_texts[speaker] = text
        entry = {
            "cue": cue_id,
            "speaker": speaker,
            "label": text,
            "span": span.model_dump(mode="json"),
            "start": start,
            "end": end,
            "unit_count": len(turn["units"]),
            "source_start": turn["start"],
            "source_end": turn["end"],
        }
        if source_mode == "observations":
            entry["observation_ids"] = sorted(
                {
                    unit["observation"]
                    for unit in turn["units"]
                    if unit.get("observation")
                }
            )
        turn_metadata.append(entry)
        used_ids_by_turn.append(cue_id)

    new_style_names = {style_name} if generated_cues else set()
    referenced_old_styles = {cue.style for cue in base_cues} | {
        part.style for cue in base_cues for part in cue.emphasis
    }
    dangling = sorted(
        (owned_styles - new_style_names).intersection(referenced_old_styles)
    )
    if dangling:
        raise ValueError(
            "Existing cues reference the previous generated caption style(s) "
            f"{', '.join(dangling)}; detach or retarget those cues before renaming styles"
        )

    if not generated_cues:
        analysis_assets = _analysis_assets(ctx)
        tasks = tuple(
            TaskRequest(
                kind="analysis",
                asset=asset,
                stream="audio",
                provider="speaker-labels",
                description="Detect speaker turns for top-positioned caption labels.",
            )
            for asset in analysis_assets
        )
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    "No speaker names were found in the selected cues or word/speech "
                    "observations; no speaker label cues were generated. Add "
                    "observations with speaker attribution or set cue speaker fields."
                ),
                commands=(
                    "observe query --timeline --kind speech",
                    "captions list",
                    "analyze",
                ),
                fallback=True,
                details={
                    "source_mode": source_mode,
                    "observation_kind": observation_kind,
                    "assets": analysis_assets,
                },
            ),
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
            tasks=tasks,
            affected=(),
            hints=hints,
            metadata={
                "cue_ids": [],
                "style_names": [],
                "cue_count": 0,
                "style_count": 0,
                "label_count": 0,
                "turn_count": 0,
                "group_count": group_count,
                "truncated_turns": 0,
                "speaker_count": 0,
                "speakers": [],
                "source_mode": source_mode,
                "observation_kind": observation_kind,
                "label_template": params.label_template,
                "input_labels": input_labels,
                "label_texts": {},
                "turns": [],
                "fallback": True,
                "fallback_reason": "no_speakers",
                "missing_speakers": True,
            },
        )

    style = _style_from_tokens(ctx, style_name)
    final_styles = [*base_styles, style]
    final_cues = [*base_cues, *generated_cues]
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
    speakers = sorted({item["speaker"] for item in turn_metadata})
    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Review the top-positioned speaker label cues against each turn; "
                "labels are ordinary editable cues and their generated style can be "
                "restyled without touching dialogue captions."
            ),
            commands=("inspect captions --scope bounds", "inspect sheet"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
            details={
                "labels": len(generated_cues),
                "turns": len(turn_metadata),
                "style": style.name,
                "source_mode": source_mode,
            },
        )
    ]
    metadata = {
        "cue_ids": list(used_ids_by_turn),
        "style_names": [style.name],
        "cue_count": len(generated_cues),
        "style_count": 1,
        "label_count": len(generated_cues),
        "turn_count": len(turn_metadata),
        "group_count": group_count,
        "truncated_turns": truncated_turns,
        "speaker_count": len(speakers),
        "speakers": speakers,
        "source_mode": source_mode,
        "observation_kind": observation_kind,
        "label_template": params.label_template,
        "label_mode": params.label_mode,
        "lead_ms": params.lead_ms,
        "max_gap_ms": params.max_gap_ms,
        "input_labels": input_labels,
        "label_texts": label_texts,
        "turns": turn_metadata,
        "fallback": False,
        "fallback_reason": None,
        "missing_speakers": False,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=(),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
