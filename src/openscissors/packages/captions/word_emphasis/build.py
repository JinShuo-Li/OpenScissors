"""Highlight literal keyword matches inside existing caption cues."""

import re

from openscissors.captions import Cue, Emphasis, Style
from openscissors.component_support import (
    caption_style_from_tokens,
    cue_style_names,
    ensure_unique_style_name,
    font_file_token,
    owned_style_names,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Captions
from openscissors.timing import FrameRange


def _parse_input_keywords(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,;\n]+", raw)
    elif isinstance(raw, list):
        parts = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("inputs.keywords must contain strings")
            if not item.strip():
                raise ValueError("inputs.keywords must not contain empty strings")
            parts.append(item)
    else:
        raise ValueError("inputs.keywords must be a string or list of strings")
    return [part.strip() for part in parts if part.strip()]


def _resolve_keywords(ctx):
    params = ctx.params
    if "keywords" in ctx.inputs:
        input_keywords = _parse_input_keywords(ctx.inputs["keywords"])
    elif ctx.existing is not None:
        stored = (ctx.existing.metadata or {}).get("input_keywords")
        input_keywords = (
            [str(item) for item in stored if isinstance(item, str)]
            if isinstance(stored, list)
            else []
        )
    else:
        input_keywords = []
    keywords: list[str] = []
    for keyword in (*params.keywords, *input_keywords):
        cleaned = keyword.strip()
        if cleaned and cleaned not in keywords:
            keywords.append(cleaned)
    if not keywords:
        raise ValueError(
            "captions.word_emphasis requires at least one keyword via "
            "params.keywords or inputs.keywords"
        )
    return keywords, input_keywords


def _style_from_tokens(ctx, name: str) -> Style:
    style = caption_style_from_tokens(
        ctx,
        name,
        role="emphasis",
        alignment=2,
        margin=28,
        size=52,
        box=False,
    )
    font_file = font_file_token(ctx, "caption.emphasis_font_file")
    if font_file:
        style = Style.model_validate(
            {**style.model_dump(mode="json"), "font_file": font_file}
        )
    return style


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _matches(text: str, keywords: list[str], case_sensitive: bool, whole_words: bool):
    found = []
    flags = 0 if case_sensitive else re.IGNORECASE
    for keyword in keywords:
        for match in re.finditer(re.escape(keyword), text, flags):
            start, end = match.span()
            if start == end:
                continue
            if whole_words:
                if _is_word_char(keyword[0]) and start > 0 and _is_word_char(text[start - 1]):
                    continue
                if _is_word_char(keyword[-1]) and end < len(text) and _is_word_char(text[end]):
                    continue
            found.append(
                {
                    "start": start,
                    "end": end,
                    "text": text[start:end],
                    "keyword": keyword,
                }
            )
    found.sort(key=lambda item: (item["start"], -(item["end"] - item["start"]), item["keyword"]))
    unique = []
    seen = set()
    for item in found:
        key = (item["start"], item["end"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _overlaps(start: int, end: int, ranges) -> bool:
    return any(start < item_end and item_start < end for item_start, item_end in ranges)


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


def _cue_with_emphasis(cue: Cue, emphasis: tuple[Emphasis, ...]) -> Cue:
    if emphasis == cue.emphasis:
        return cue
    dumped = cue.model_dump(mode="json")
    dumped["emphasis"] = [part.model_dump(mode="json") for part in emphasis]
    return Cue.model_validate(dumped)


def _own_cue_emphasis(ctx, seq_id: str, cue_id: str, emphasis):
    path = f"sequences/{seq_id}/cues/{cue_id}/emphasis"
    dumped = [part.model_dump(mode="json") for part in emphasis]
    return ctx.own(path, dumped)


def _own_style(ctx, seq_id: str, style: Style):
    dumped = style.model_dump(mode="json")
    return [
        ctx.own(f"sequences/{seq_id}/styles/{style.name}/{field}", dumped[field])
        for field in Style.model_fields
    ]


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    existing = ctx.existing
    keywords, input_keywords = _resolve_keywords(ctx)
    owned_styles = owned_style_names(ctx)
    style_name = ensure_unique_style_name(
        params.style_name, cue_style_names(ctx), owned_styles
    )
    base_styles = [style for style in seq.styles if style.name not in owned_styles]

    base_cues = []
    for cue in seq.cues:
        base_cues.append((cue, _baseline_emphasis(ctx, seq, cue)))

    remaining = params.max_highlights if params.max_highlights > 0 else None
    highlights = []
    modified = []
    final_cues = []
    generated = []
    accepted_keywords: set[str] = set()
    existing_emphasis_count = sum(len(baseline) for _, baseline in base_cues)

    for cue, baseline in base_cues:
        in_window = (
            ctx.window is not None
            and cue.span.end > ctx.window.start
            and cue.span.start < ctx.window.end
        )
        eligible = ctx.window is None or in_window
        new_runs = []
        if eligible and (remaining is None or remaining > 0):
            occupied = [(part.start, part.end) for part in baseline]
            last_end = 0
            for match in _matches(
                cue.text,
                keywords,
                params.case_sensitive,
                params.whole_words,
            ):
                if remaining is not None and remaining <= 0:
                    break
                start, end = match["start"], match["end"]
                if start < last_end or _overlaps(start, end, occupied):
                    continue
                new_runs.append((match, Emphasis(start=start, end=end, style=style_name)))
                last_end = end
                if remaining is not None:
                    remaining -= 1
        if new_runs:
            if cue.id is None:
                raise ValueError(
                    "A matched caption cue has no ID; assign a cue ID before applying "
                    "captions.word_emphasis"
                )
            combined = sorted(
                (*baseline, *(part for _, part in new_runs)),
                key=lambda part: (part.start, part.end),
            )
            final_cue = _cue_with_emphasis(cue, tuple(combined))
            final_cues.append(final_cue)
            generated.append(_own_cue_emphasis(ctx, seq.id, cue.id, final_cue.emphasis))
            modified.append(cue)
            for match, part in new_runs:
                accepted_keywords.add(match["keyword"])
                highlights.append(
                    {
                        "cue": cue.id,
                        "start": part.start,
                        "end": part.end,
                        "text": match["text"],
                        "keyword": match["keyword"],
                        "style": style_name,
                    }
                )
        else:
            final_cues.append(_cue_with_emphasis(cue, baseline))

    referenced_styles = {cue.style for cue in final_cues}
    for _cue, baseline in base_cues:
        for part in baseline:
            referenced_styles.add(part.style)
    new_style_names = {style_name} if highlights else set()
    dangling = sorted((owned_styles - new_style_names).intersection(referenced_styles))
    if dangling:
        raise ValueError(
            "Existing cues reference the previous generated caption style(s) "
            f"{', '.join(dangling)}; detach or retarget those cues before renaming styles"
        )

    unmatched_keywords = [keyword for keyword in keywords if keyword not in accepted_keywords]
    affected = tuple(
        sorted(
            {cue.span for cue in modified},
            key=lambda span: (span.start, span.end),
        )
    )

    if not highlights:
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    "No caption cues contained any of the requested keywords; no emphasis "
                    "was added. Check the keyword spelling, whole_words or the selected range."
                ),
                commands=("captions list", "query captions"),
                fallback=True,
                details={"keywords": keywords, "whole_words": params.whole_words},
            ),
        )
        operations = ()
        if existing is not None and (
            tuple(final_cues) != seq.cues or tuple(base_styles) != seq.styles
        ):
            operations = (
                Captions(
                    sequence=seq.id,
                    cues=tuple(final_cues),
                    styles=tuple(base_styles),
                ),
            )
        return Proposal(
            operations=operations,
            generated=(),
            tasks=(),
            affected=(),
            hints=hints,
            metadata={
                "cue_ids": [],
                "generated_cue_ids": [],
                "modified_cue_ids": [],
                "style_names": [],
                "style_name": params.style_name,
                "emphasis_style": None,
                "keywords": keywords,
                "input_keywords": input_keywords,
                "params_keywords": list(params.keywords),
                "unmatched_keywords": unmatched_keywords,
                "highlights": [],
                "match_count": 0,
                "highlight_count": 0,
                "matched_cues": 0,
                "existing_emphasis_count": existing_emphasis_count,
                "fallback": True,
                "fallback_reason": "no_matches",
            },
        )

    style = _style_from_tokens(ctx, style_name)
    final_styles = [*base_styles, style]
    generated.extend(_own_style(ctx, seq.id, style))
    operations = (
        Captions(
            sequence=seq.id,
            cues=tuple(final_cues),
            styles=tuple(final_styles),
        ),
    )

    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Review the highlighted keyword runs in caption cues; emphasis uses the "
                "generated style and can be restyled or edited without changing cue text."
            ),
            commands=("inspect captions --scope bounds", "inspect sheet"),
            range=FrameRange(
                start=min(span.start for span in affected),
                end=max(span.end for span in affected),
            ),
        )
    ]
    if unmatched_keywords:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "Some keywords did not match any caption text: "
                    f"{', '.join(unmatched_keywords)}."
                ),
                commands=("captions list", "query captions"),
                details={"unmatched_keywords": unmatched_keywords},
            )
        )

    metadata = {
        "cue_ids": [],
        "generated_cue_ids": [],
        "modified_cue_ids": [cue.id for cue in modified],
        "style_names": [style.name],
        "style_name": params.style_name,
        "emphasis_style": style.name,
        "keywords": keywords,
        "input_keywords": input_keywords,
        "params_keywords": list(params.keywords),
        "unmatched_keywords": unmatched_keywords,
        "highlights": highlights,
        "match_count": len(highlights),
        "highlight_count": len(highlights),
        "matched_cues": len(modified),
        "modified_cues": [
            {
                "id": cue.id,
                "span": cue.span.model_dump(mode="json"),
                "highlight_count": sum(1 for item in highlights if item["cue"] == cue.id),
            }
            for cue in modified
        ],
        "existing_emphasis_count": existing_emphasis_count,
        "fallback": False,
        "fallback_reason": None,
    }
    return Proposal(
        operations=operations,
        generated=tuple(generated),
        tasks=(),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
