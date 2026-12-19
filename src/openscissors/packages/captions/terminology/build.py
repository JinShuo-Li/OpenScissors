"""Emit glossary callout cues and optional term emphasis."""

import re

from openscissors.captions import Cue, Emphasis, Style
from openscissors.component_support import (
    caption_style_from_tokens,
    cue_style_names,
    ensure_unique_style_name,
    font_file_token,
    owned_style_names,
    sanitize_id,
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


def _overlaps_window(span: FrameRange, window: FrameRange | None) -> bool:
    if window is None:
        return True
    return span.end > window.start and span.start < window.end


def _parse_input_glossary(raw) -> list[dict[str, str]]:
    if isinstance(raw, dict):
        entries = []
        for term, definition in raw.items():
            if not isinstance(term, str) or not term.strip():
                raise ValueError("inputs.glossary keys must be non-empty term strings")
            if not isinstance(definition, str) or not definition.strip():
                raise ValueError("inputs.glossary values must be non-empty definition strings")
            entries.append(
                {"term": term.strip(), "definition": definition.strip()}
            )
        return entries
    if isinstance(raw, list):
        entries = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(
                    "inputs.glossary list entries must be objects with term and definition"
                )
            unknown = sorted(set(item) - {"term", "definition"})
            if unknown:
                raise ValueError(f"Unknown glossary entry field: {unknown[0]}")
            term = item.get("term")
            definition = item.get("definition")
            if not isinstance(term, str) or not term.strip():
                raise ValueError(f"Glossary entry {index} requires a non-empty term string")
            if not isinstance(definition, str) or not definition.strip():
                raise ValueError(
                    f"Glossary entry {index} requires a non-empty definition string"
                )
            entries.append(
                {"term": term.strip(), "definition": definition.strip()}
            )
        return entries
    raise ValueError("inputs.glossary must be an object or list of term/definition objects")


def _resolve_glossary(ctx):
    entries: dict[str, dict[str, str]] = {}
    for term, definition in ctx.params.glossary.items():
        cleaned_term = term.strip()
        cleaned_definition = definition.strip()
        if not cleaned_term or not cleaned_definition:
            raise ValueError("Glossary terms and definitions must not be blank")
        key = cleaned_term if ctx.params.case_sensitive else cleaned_term.casefold()
        entries[key] = {
            "term": cleaned_term,
            "definition": cleaned_definition,
            "key": key,
        }
    if "glossary" in ctx.inputs:
        input_glossary = _parse_input_glossary(ctx.inputs["glossary"])
    elif ctx.existing is not None:
        stored = (ctx.existing.metadata or {}).get("input_glossary")
        input_glossary = (
            _parse_input_glossary(stored)
            if isinstance(stored, list)
            else []
        )
    else:
        input_glossary = []
    for entry in input_glossary:
        key = entry["term"] if ctx.params.case_sensitive else entry["term"].casefold()
        entries[key] = {
            "term": entry["term"],
            "definition": entry["definition"],
            "key": key,
        }
    if not entries:
        raise ValueError(
            "captions.terminology requires at least one glossary entry via "
            "params.glossary or inputs.glossary"
        )
    ordered = sorted(entries.values(), key=lambda item: (-len(item["term"]), item["key"]))
    return ordered, input_glossary


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _term_matches(text: str, entries, case_sensitive: bool, whole_words: bool):
    found = []
    flags = 0 if case_sensitive else re.IGNORECASE
    for entry in entries:
        term = entry["term"]
        for match in re.finditer(re.escape(term), text, flags):
            start, end = match.span()
            if start == end:
                continue
            if whole_words:
                if _is_word_char(term[0]) and start > 0 and _is_word_char(text[start - 1]):
                    continue
                if _is_word_char(term[-1]) and end < len(text) and _is_word_char(text[end]):
                    continue
            found.append({**entry, "start": start, "end": end, "text": text[start:end]})
    found.sort(
        key=lambda item: (
            item["start"],
            -(item["end"] - item["start"]),
            item["key"],
        )
    )
    accepted = []
    last_end = 0
    for item in found:
        if item["start"] < last_end:
            continue
        accepted.append(item)
        last_end = item["end"]
    return accepted


def _observation_units(ctx, params):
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
    if word_rows:
        chosen = word_rows
    elif speech_rows:
        chosen = speech_rows
    else:
        chosen = []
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
    units = []
    for group in groups:
        text = _join_words([str(row.get("text") or "") for row in group])
        if not text:
            continue
        start = min(int(row["start"]) for row in group)
        end = max(
            int(row["end"]) if row.get("end") is not None else int(row["start"])
            for row in group
        )
        if end <= start:
            end = start + 1
        units.append(
            {
                "text": text,
                "span": FrameRange(start=start, end=end),
                "speaker": _clean_speaker(group[0].get("speaker", "")),
                "kind": "observations",
                "source_index": None,
                "source_cue": None,
                "observation_ids": [
                    str(row.get("observation"))
                    for row in group
                    if row.get("observation")
                ],
            }
        )
    return units


def _baseline_emphasis(ctx, seq, cue):
    path = (
        f"sequences/{seq.id}/cues/{cue.id}/emphasis"
        if cue.id is not None
        else None
    )
    if path is not None and path in ctx.existing_paths():
        raw = ctx.original(path, [])
        try:
            return tuple(Emphasis.model_validate(item) for item in (raw or []))
        except ValueError as exc:
            raise ValueError(
                f"Stored original emphasis for cue {cue.id} is invalid: {exc}"
            ) from exc
    return cue.emphasis


def _owned_generated_cue_ids(ctx) -> set[str]:
    ids: set[str] = set()
    if ctx.existing is None:
        return ids
    raw = (ctx.existing.metadata or {}).get("cue_ids")
    if isinstance(raw, list):
        ids.update(str(item) for item in raw if isinstance(item, str))
    prefix = f"sequences/{ctx.sequence.id}/cues/"
    for owned in ctx.existing.fields:
        tokens = owned.path.split("/")
        if (
            len(tokens) >= 5
            and owned.path.startswith(prefix)
            and tokens[2] == "cues"
            and tokens[4] != "emphasis"
        ):
            ids.add(tokens[3])
    return ids


def _cue_with_emphasis(cue: Cue, emphasis: tuple[Emphasis, ...]) -> Cue:
    if emphasis == cue.emphasis:
        return cue
    dumped = cue.model_dump(mode="json")
    dumped["emphasis"] = [part.model_dump(mode="json") for part in emphasis]
    return Cue.model_validate(dumped)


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


def _style_from_tokens(ctx, name: str, *, role: str, alignment: int, margin: int, size: int, box: bool):
    style = caption_style_from_tokens(
        ctx,
        name,
        role=role,
        alignment=alignment,
        margin=margin,
        margin_x=0,
        size=size,
        box=box,
    )
    font_file = font_file_token(ctx, f"caption.{role}_font_file")
    if font_file:
        style = Style.model_validate(
            {**style.model_dump(mode="json"), "font_file": font_file}
        )
    return style


def _overlaps(start: int, end: int, ranges) -> bool:
    return any(start < item_end and item_start < end for item_start, item_end in ranges)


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
    entries, input_glossary = _resolve_glossary(ctx)
    owned_styles = owned_style_names(ctx)
    existing_style_names = cue_style_names(ctx)
    callout_style_name = ensure_unique_style_name(
        params.style_name, existing_style_names, owned_styles
    )
    base_styles = [style for style in seq.styles if style.name not in owned_styles]

    generated_ids = _owned_generated_cue_ids(ctx)
    base_entries = []
    for cue in seq.cues:
        if cue.id is not None and cue.id in generated_ids:
            continue
        base_entries.append((cue, _baseline_emphasis(ctx, seq, cue)))

    if params.source == "cues":
        source_mode = "cues"
    elif params.source == "observations":
        source_mode = "observations"
    else:
        cue_text_available = any(
            cue.text.strip() and _overlaps_window(cue.span, ctx.window)
            for cue, _baseline in base_entries
        )
        source_mode = "cues" if cue_text_available else "observations"
    if params.emphasize and source_mode == "cues":
        emphasis_style_name = ensure_unique_style_name(
            params.emphasis_style, existing_style_names, owned_styles
        )
    else:
        emphasis_style_name = params.emphasis_style

    if source_mode == "cues":
        units = []
        for index, (cue, _baseline) in enumerate(base_entries):
            if not cue.text.strip() or not _overlaps_window(cue.span, ctx.window):
                continue
            units.append(
                {
                    "text": cue.text,
                    "span": cue.span,
                    "speaker": _clean_speaker(cue.speaker),
                    "kind": "cues",
                    "source_index": index,
                    "source_cue": cue.id,
                    "observation_ids": [],
                }
            )
        units.sort(
            key=lambda unit: (
                unit["span"].start,
                unit["span"].end,
                unit["source_cue"] or "",
            )
        )
    else:
        units = _observation_units(ctx, params)

    matches_total = 0
    occurrences = []
    callouts = []
    matched_terms = []
    matched_keys = set()
    seen_callout_terms = set()
    skipped_by_limit = 0
    suppressed_repeats = 0
    emphasis_by_index: dict[int, list[Emphasis]] = {}
    emphasis_ranges_by_index: dict[int, list[tuple[int, int]]] = {}
    baseline_ranges_by_index = {
        index: [(part.start, part.end) for part in baseline]
        for index, (_cue, baseline) in enumerate(base_entries)
    }
    callout_template = params.callout_template

    for unit in units:
        matches = _term_matches(
            unit["text"],
            entries,
            params.case_sensitive,
            params.whole_words,
        )
        for match in matches:
            matches_total += 1
            term = match["term"]
            definition = match["definition"]
            key = match["key"]
            if key not in matched_keys:
                matched_keys.add(key)
                matched_terms.append(term)
            emphasized = False
            if params.emphasize and unit["kind"] == "cues":
                index = unit["source_index"]
                cue = base_entries[index][0]
                baseline_ranges = baseline_ranges_by_index[index]
                added_ranges = emphasis_ranges_by_index.setdefault(index, [])
                if not _overlaps(match["start"], match["end"], baseline_ranges) and not _overlaps(
                    match["start"], match["end"], added_ranges
                ):
                    if cue.id is None:
                        raise ValueError(
                            "A matched caption cue has no ID; assign a cue ID before "
                            "applying captions.terminology with emphasize=true"
                        )
                    part = Emphasis(
                        start=match["start"],
                        end=match["end"],
                        style=emphasis_style_name,
                    )
                    emphasis_by_index.setdefault(index, []).append(part)
                    added_ranges.append((match["start"], match["end"]))
                    emphasized = True
            occurrence = {
                "source": unit["kind"],
                "source_cue": unit["source_cue"],
                "term": term,
                "definition": definition,
                "text": match["text"],
                "start": match["start"],
                "end": match["end"],
                "emphasized": emphasized,
                "callout_index": None,
            }
            occurrences.append(occurrence)
            should_callout = params.repeat_terms or key not in seen_callout_terms
            if not should_callout:
                suppressed_repeats += 1
                continue
            seen_callout_terms.add(key)
            if len(callouts) >= params.max_callouts:
                skipped_by_limit += 1
                continue
            callout_text = callout_template.format(term=term, definition=definition).strip()
            callout = {
                "term": term,
                "definition": definition,
                "text": callout_text,
                "span": unit["span"],
                "speaker": unit["speaker"],
                "source": unit["kind"],
                "source_cue": unit["source_cue"],
                "observation_ids": list(unit["observation_ids"]),
                "match_start": match["start"],
                "match_end": match["end"],
            }
            callouts.append(callout)
            occurrence["callout_index"] = len(callouts)

    used_ids = {
        cue.id for cue, _baseline in base_entries if cue.id is not None
    }
    generated_callout_cues = []
    callout_metadata = []
    for callout in callouts:
        base_id = sanitize_id(f"{params.cue_prefix}-{callout['term']}", "term")
        cue_id = base_id
        suffix = 2
        while cue_id in used_ids:
            cue_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(cue_id)
        cue = Cue(
            id=cue_id,
            span=callout["span"],
            text=callout["text"],
            style=callout_style_name,
            speaker=callout["speaker"],
        )
        generated_callout_cues.append(cue)
        callout_metadata.append(
            {
                "id": cue_id,
                "term": callout["term"],
                "definition": callout["definition"],
                "text": callout["text"],
                "span": callout["span"].model_dump(mode="json"),
                "speaker": callout["speaker"],
                "source": callout["source"],
                "source_cue": callout["source_cue"],
                "observation_ids": callout["observation_ids"],
                "match_start": callout["match_start"],
                "match_end": callout["match_end"],
            }
        )

    final_base_cues = []
    source_cue_ids = []
    new_emphasis_count = 0
    generated = []
    for index, (cue, baseline) in enumerate(base_entries):
        new_parts = emphasis_by_index.get(index, [])
        final_emphasis = tuple(
            sorted((*baseline, *new_parts), key=lambda part: (part.start, part.end))
        )
        final_cue = _cue_with_emphasis(cue, final_emphasis)
        final_base_cues.append(final_cue)
        if new_parts:
            new_emphasis_count += len(new_parts)
            source_cue_ids.append(cue.id)
            generated.append(
                ctx.own(
                    f"sequences/{seq.id}/cues/{cue.id}/emphasis",
                    [part.model_dump(mode="json") for part in final_emphasis],
                )
            )

    unmatched_terms = [
        entry["term"] for entry in entries if entry["key"] not in matched_keys
    ]
    generated_styles = []
    if callouts:
        generated_styles.append(
            _style_from_tokens(
                ctx,
                callout_style_name,
                role="term",
                alignment=8,
                margin=44,
                size=30,
                box=True,
            )
        )
    if new_emphasis_count:
        generated_styles.append(
            _style_from_tokens(
                ctx,
                emphasis_style_name,
                role="term_emphasis",
                alignment=2,
                margin=28,
                size=52,
                box=False,
            )
        )
    new_style_names = {style.name for style in generated_styles}
    referenced_styles = {cue.style for cue in final_base_cues}
    for _cue, baseline in base_entries:
        for part in baseline:
            referenced_styles.add(part.style)
    dangling = sorted(
        (owned_styles - new_style_names).intersection(referenced_styles)
    )
    if dangling:
        raise ValueError(
            "Existing cues reference the previous generated caption style(s) "
            f"{', '.join(dangling)}; detach or retarget those cues before renaming styles"
        )

    if not callouts:
        analysis_assets = []
        tasks = ()
        if source_mode == "observations" and not units:
            analysis_assets = _analysis_assets(ctx)
            tasks = tuple(
                TaskRequest(
                    kind="analysis",
                    asset=asset,
                    stream="audio",
                    provider="word-timestamps",
                    description="Detect words to locate glossary terms in speech.",
                )
                for asset in analysis_assets
            )
        unit_count = len(units)
        hints = [
            InspectionHint(
                kind="fallback",
                reason=(
                    "No glossary terms matched the selected caption cues or word/speech "
                    "observations; no callouts or emphasis were generated."
                ),
                commands=("captions list", "observe query --timeline --kind word", "analyze"),
                fallback=True,
                details={
                    "source_mode": source_mode,
                    "terms": [entry["term"] for entry in entries],
                    "units": unit_count,
                    "assets": analysis_assets,
                },
            )
        ]
        operations = ()
        if existing is not None and (
            tuple(final_base_cues) != seq.cues
            or tuple(base_styles) != seq.styles
        ):
            operations = (
                Captions(
                    sequence=seq.id,
                    cues=tuple(final_base_cues),
                    styles=tuple(base_styles),
                ),
            )
        return Proposal(
            operations=operations,
            generated=(),
            tasks=tasks,
            affected=(),
            hints=tuple(hints),
            metadata={
                "cue_ids": [],
                "callout_ids": [],
                "source_cue_ids": [],
                "style_names": [],
                "callout_style": None,
                "emphasis_style": None,
                "cue_count": 0,
                "style_count": 0,
                "callout_count": 0,
                "match_count": 0,
                "occurrence_count": 0,
                "emphasis_count": 0,
                "glossary_size": len(entries),
                "glossary_terms": [entry["term"] for entry in entries],
                "matched_terms": [],
                "unmatched_terms": unmatched_terms,
                "truncated": 0,
                "skipped_by_limit": 0,
                "suppressed_repeats": 0,
                "input_glossary": input_glossary,
                "source_mode": source_mode,
                "callouts": [],
                "occurrences": [],
                "fallback": True,
                "fallback_reason": "no_matches",
            },
        )

    final_cues = [*final_base_cues, *generated_callout_cues]
    for cue in generated_callout_cues:
        generated.extend(_own_cue(ctx, seq.id, cue))
    for style in generated_styles:
        generated.extend(_own_style(ctx, seq.id, style))
    final_styles = [*base_styles, *generated_styles]
    operation = Captions(
        sequence=seq.id,
        cues=tuple(final_cues),
        styles=tuple(final_styles),
    )
    affected = tuple(
        [
            *[cue.span for cue in generated_callout_cues],
            *[
                base_entries[index][0].span
                for index in sorted(emphasis_by_index)
                if emphasis_by_index[index]
            ],
        ]
    )
    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Review glossary callout placement and inline term emphasis; callouts "
                "are ordinary cues with a top-positioned style and emphasis uses its own "
                "generated style."
            ),
            commands=("inspect captions --scope bounds", "inspect sheet"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
            details={
                "callouts": len(generated_callout_cues),
                "emphasis": new_emphasis_count,
                "styles": [style.name for style in generated_styles],
            },
        )
    ]
    if unmatched_terms:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "Glossary terms not found in the selected source: "
                    f"{', '.join(unmatched_terms)}."
                ),
                commands=("captions list", "query captions"),
                details={"unmatched_terms": unmatched_terms},
            )
        )
    if skipped_by_limit:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    f"max_callouts={params.max_callouts} skipped {skipped_by_limit} "
                    "additional glossary callout(s); raise max_callouts to include them."
                ),
                commands=("inspect plan",),
                details={"skipped_by_limit": skipped_by_limit},
            )
        )
    metadata = {
        "cue_ids": [cue.id for cue in generated_callout_cues],
        "callout_ids": [cue.id for cue in generated_callout_cues],
        "source_cue_ids": source_cue_ids,
        "style_names": [style.name for style in generated_styles],
        "callout_style": callout_style_name if callouts else None,
        "emphasis_style": emphasis_style_name if new_emphasis_count else None,
        "cue_count": len(generated_callout_cues),
        "style_count": len(generated_styles),
        "callout_count": len(generated_callout_cues),
        "match_count": matches_total,
        "occurrence_count": matches_total,
        "emphasis_count": new_emphasis_count,
        "glossary_size": len(entries),
        "glossary_terms": [entry["term"] for entry in entries],
        "matched_terms": matched_terms,
        "unmatched_terms": unmatched_terms,
        "truncated": skipped_by_limit,
        "skipped_by_limit": skipped_by_limit,
        "suppressed_repeats": suppressed_repeats,
        "input_glossary": input_glossary,
        "max_callouts": params.max_callouts,
        "repeat_terms": params.repeat_terms,
        "source_mode": source_mode,
        "callouts": callout_metadata,
        "occurrences": occurrences,
        "fallback": False,
        "fallback_reason": None,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=(),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
