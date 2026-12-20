"""Typography object discovery and target resolution."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..model import Project, Sequence
from ..moments import (
    _cue_object,
    load_editorial_state,
    map_layer_box,
    normalize_region,
    region_overlap,
)
from ._models import TypographyRequest


def _typography_state(root: Path | str) -> dict[str, Any]:
    state = load_editorial_state(root, "typography.json")
    state.setdefault("assets", {})
    return state


def _asset_references(project: Project, asset_id: str) -> list[dict[str, str]]:
    refs = []
    for seq in project.sequences:
        for track in seq.tracks:
            for clip in track.clips:
                if clip.asset == asset_id:
                    refs.append(
                        {"sequence": seq.id, "track": track.id, "clip": clip.id}
                    )
    return refs


def _typography_objects(project: Project, root: Path | str, seq: Sequence) -> list[dict[str, Any]]:
    root_path = Path(root)
    state = _typography_state(root_path)
    assets_state = state.get("assets", {})
    objects: list[dict[str, Any]] = []
    for track in seq.tracks:
        if track.kind != "video":
            continue
        for clip in track.clips:
            if clip.nested:
                continue
            try:
                asset = project.asset(clip.asset)
            except ValueError:
                continue
            span = clip.span.model_dump()
            source = {
                "in": str(clip.map_time(clip.span.start, seq.fps)),
                "out": str(clip.map_time(clip.span.end, seq.fps)),
                "reversed": clip.map_time(clip.span.end, seq.fps)
                < clip.map_time(clip.span.start, seq.fps),
            }
            try:
                geometry = map_layer_box(project, seq, clip, clip.span.start, root=root)
                bbox = geometry["bbox"]
            except Exception:  # noqa: BLE001
                bbox = None
            refs = _asset_references(project, asset.id)
            if asset.kind == "card" and asset.card is not None:
                lines = [line.model_dump(mode="json") for line in asset.card.lines]
                text = "\n".join(line.text for line in asset.card.lines)
                label = next(
                    (line.text for line in asset.card.lines if line.text.strip()), asset.id
                )
                objects.append(
                    {
                        "id": f"typography:{seq.id}:{track.id}:{clip.id}",
                        "label": label,
                        "kind": "card",
                        "classification": "editable_title",
                        "editable_text": True,
                        "editable": True,
                        "replaceable": True,
                        "clip": clip.id,
                        "track": track.id,
                        "asset": asset.id,
                        "span": span,
                        "enabled": clip.enabled,
                        "source": source,
                        "lines": lines,
                        "text": text,
                        "font_references": sorted(
                            {line["font_file"] for line in lines if line.get("font_file")}
                        ),
                        "shared": len(refs) > 1,
                        "asset_references": refs,
                        "bbox": bbox,
                        "affected": [span],
                        "confidence": 0.95,
                        "provenance": {"method": "card-layer"},
                    }
                )
            elif asset.kind == "image":
                entry = assets_state.get(asset.id, {}) if isinstance(assets_state, dict) else {}
                master = entry.get("master") if isinstance(entry, dict) else None
                source_text = entry.get("source_text", "") if isinstance(entry, dict) else ""
                label = (
                    entry.get("label")
                    if isinstance(entry, dict) and entry.get("label")
                    else asset.id
                )
                objects.append(
                    {
                        "id": f"typography:{seq.id}:{track.id}:{clip.id}",
                        "label": label,
                        "kind": "art",
                        "classification": "vector_typography"
                        if master
                        else "graphic_overlay",
                        "editable_text": False,
                        "editable": False,
                        "replaceable": True,
                        "clip": clip.id,
                        "track": track.id,
                        "asset": asset.id,
                        "span": span,
                        "enabled": clip.enabled,
                        "source": source,
                        "lines": [],
                        "text": source_text,
                        "master": master,
                        "font_references": entry.get("font_references", [])
                        if isinstance(entry, dict)
                        else [],
                        "shared": len(refs) > 1,
                        "asset_references": refs,
                        "bbox": bbox,
                        "affected": [span],
                        "confidence": 0.9 if master else 0.8,
                        "provenance": {"method": "image-layer"},
                    }
                )
    for index, cue in enumerate(seq.cues):
        cue_key = cue.id if cue.id is not None else f"@{index}"
        helper = _cue_object(seq, cue, index, cue.span.start)
        style = next((item for item in seq.styles if item.name == cue.style), None)
        objects.append(
            {
                "id": f"typography:{seq.id}:captions:{cue_key}",
                "label": cue.text,
                "kind": "caption",
                "classification": "editable_caption",
                "editable_text": True,
                "editable": True,
                "replaceable": False,
                "clip": None,
                "track": "captions",
                "asset": None,
                "span": cue.span.model_dump(),
                "enabled": True,
                "source": None,
                "lines": [],
                "text": cue.text,
                "cue": cue.id,
                "cue_key": cue_key,
                "style": cue.style,
                "style_record": None
                if style is None
                else style.model_dump(mode="json"),
                "font_references": [style.font_file]
                if style is not None and style.font_file
                else [],
                "shared": False,
                "asset_references": [],
                "bbox": helper.get("bbox"),
                "region": helper.get("region"),
                "affected": [cue.span.model_dump()],
                "confidence": 0.95,
                "provenance": {"method": "caption-cue"},
            }
        )
    return objects


def find_typography(
    project: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    kind: str | None = None,
    search: str = "",
    clip: str | None = None,
    frame: int | None = None,
    region: Any = None,
) -> dict[str, Any]:
    """List editable titles, captions and SVG/raster art with coordinates."""
    seq = project.sequence(sequence)
    objects = _typography_objects(project, root, seq)
    normalized_region = normalize_region(region) if region is not None else None
    needle = search.casefold()
    rows = []
    for obj in objects:
        if kind is not None and obj["kind"] != kind and obj["classification"] != kind:
            continue
        if clip is not None and obj.get("clip") != clip:
            continue
        if needle and needle not in obj["label"].casefold() and needle not in obj["text"].casefold():
            continue
        if frame is not None:
            if not obj["span"]["start"] <= frame < obj["span"]["end"]:
                continue
        if normalized_region is not None:
            if obj.get("bbox") is None:
                continue
            if region_overlap(normalized_region, obj["bbox"]) <= 0.01:
                continue
        rows.append(obj)
    return {
        "kind": "typography_objects",
        "revision": project.revision,
        "sequence": seq.id,
        "objects": rows,
        "count": len(rows),
        "hints": [
            {
                "action": "preview_typography",
                "target": rows[0]["id"],
                "optional": True,
            }
        ]
        if rows
        else [],
        "provenance": {"method": "typography-discovery"},
    }


TARGET_KEYS = {"id", "clip", "track", "asset", "text", "search", "kind", "line", "cue"}


def _target_key(obj: dict[str, Any]) -> str:
    if obj["kind"] == "caption":
        return f"cue:{obj['cue_key']}"
    return f"clip:{obj['track']}/{obj['clip']}"


def _resolve_targets(
    project: Project,
    root: Path | str,
    seq: Sequence,
    target: dict[str, Any],
    *,
    allow_multiple: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(target, dict) or not target:
        raise ValueError(
            "Provide a target selector: id, clip, track, asset, text, search, cue or kind"
        )
    unknown = sorted(set(target) - TARGET_KEYS)
    if unknown:
        raise ValueError(f"Unknown target selector fields: {', '.join(unknown)}")
    objects = _typography_objects(project, root, seq)
    matches = []
    for obj in objects:
        if "id" in target and obj["id"] != target["id"]:
            continue
        if "clip" in target and obj.get("clip") != target["clip"]:
            continue
        if "track" in target and obj.get("track") != target["track"]:
            continue
        if "asset" in target and obj.get("asset") != target["asset"]:
            continue
        if "kind" in target and obj["kind"] != target["kind"]:
            continue
        if "cue" in target:
            if obj["kind"] != "caption":
                continue
            if str(obj.get("cue_key")) != str(target["cue"]) and str(obj.get("cue")) != str(
                target["cue"]
            ):
                continue
        if "text" in target:
            needle = str(target["text"]).casefold()
            if not needle:
                raise ValueError("text selector must not be empty")
            haystacks = [obj["text"]]
            if obj["kind"] == "card":
                haystacks = [line["text"] for line in obj["lines"]]
            if not any(haystack.casefold() == needle for haystack in haystacks):
                continue
        if "search" in target:
            needle = str(target["search"]).casefold()
            if not needle:
                raise ValueError("search selector must not be empty")
            haystack = f"{obj['label']}\n{obj['text']}".casefold()
            if needle not in haystack:
                continue
        matches.append(obj)
    if not matches:
        available = ", ".join(obj["id"] for obj in objects) or "none"
        raise ValueError(f"No typography objects match target {target} (available: {available})")
    if len(matches) > 1 and not allow_multiple:
        candidates = ", ".join(obj["id"] for obj in matches)
        raise ValueError(
            f"Ambiguous typography target matched {len(matches)} objects ({candidates}); "
            "narrow the selector or pass all=True"
        )
    return matches


def _line_indexes(
    obj: dict[str, Any], request: TypographyRequest, target_line: Any
) -> list[int]:
    if obj["kind"] != "card":
        raise ValueError("line index applies to title cards only")
    if request.line is not None and target_line is not None and request.line != target_line:
        raise ValueError("Conflicting line selectors in request and target")
    line = request.line if request.line is not None else target_line
    line_count = len(obj["lines"])
    if line is None:
        if line_count == 1:
            return [0]
        raise ValueError(
            f"Title {obj['label']!r} has {line_count} lines; specify line to choose one"
        )
    if not isinstance(line, int) or isinstance(line, bool) or not 0 <= line < line_count:
        raise ValueError(f"Line index {line} outside title with {line_count} lines")
    return [line]

