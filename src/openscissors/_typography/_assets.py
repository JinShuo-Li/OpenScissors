"""SVG master preservation, materialization, and diff/card planning helpers."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from ..captions import Cue, Style
from ..colors import normalize as normalize_color
from ..edit import (
    Captions,
    Operation,
    Place,
    Register,
    Remove,
    Replace,
    UpdateAsset,
    Visual,
)
from ..model import Asset, MediaInfo, Project, Sequence
from ..moments import (
    atomic_write_bytes,
    reconcile_fields,
    save_editorial_state,
)
from ..timing import FrameRange
from ._models import TitleStyle, _doc_delete, _doc_get, _doc_set
from ._objects import _asset_references, _typography_state
from ._svg import _preprocess_svg, rasterize_svg


def _preserve_svg_master(
    root: Path,
    source_info: dict[str, Any],
    raw_bytes: bytes,
    *,
    materialize: bool,
) -> dict[str, Any]:
    sha = hashlib.sha256(raw_bytes).hexdigest()
    resolved = source_info.get("_resolved")
    if resolved is not None and source_info.get("path"):
        rel = source_info["path"]
        return {
            "path": rel,
            "sha256": sha,
            "source": source_info.get("original"),
            "inline": False,
            "preserved": True,
            "copied": False,
        }
    rel = f"typography-media/{sha[:16]}.svg"
    if materialize:
        destination = root / rel
        if not destination.is_file() or destination.read_bytes() != raw_bytes:
            atomic_write_bytes(destination, raw_bytes)
    return {
        "path": rel,
        "sha256": sha,
        "source": source_info.get("original"),
        "inline": source_info.get("kind") == "inline",
        "preserved": True,
        "copied": True,
    }


def _materialize_png(
    root: Path, png_bytes: bytes, png_sha: str, *, materialize: bool
) -> str:
    rel = f"typography-media/{png_sha[:16]}.png"
    if materialize:
        destination = root / rel
        if not destination.is_file() or hashlib.sha256(destination.read_bytes()).hexdigest() != png_sha:
            atomic_write_bytes(destination, png_bytes)
    return rel


def _svg_source_info(root: Path, svg: str | None, svg_markup: str | None):
    if (svg is None) == (svg_markup is None):
        raise ValueError("Provide exactly one of svg or svg_markup")
    if svg_markup is not None:
        raw = svg_markup.encode("utf8")
        markup = svg_markup
        source_info = {"kind": "inline", "original": None, "path": None}
    else:
        text = str(svg)
        if text.lstrip().startswith("<"):
            raw = text.encode("utf8")
            markup = text
            source_info = {"kind": "inline", "original": None, "path": None}
        else:
            path = Path(text)
            if not path.is_absolute():
                path = Path(root) / path
            if not path.is_file():
                raise FileNotFoundError(f"SVG not found: {svg}")
            raw = path.read_bytes()
            markup = raw.decode("utf8")
            resolved = path.resolve()
            source_info = {"kind": "file", "original": text}
            try:
                source_info["path"] = resolved.relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                source_info["path"] = None
            source_info["_resolved"] = resolved
    return markup, raw, source_info


def materialize_svg(
    root: Path | str,
    asset_id: str,
    svg: str | None = None,
    *,
    svg_markup: str | None = None,
    width: int,
    height: int,
    scale: float = 1.0,
    label: str = "",
    source_text: str = "",
    record: bool = True,
) -> dict[str, Any]:
    """Rasterize SVG, preserve its master and return a ready image Asset record."""
    root_path = Path(root)
    markup, raw, source_info = _svg_source_info(root_path, svg, svg_markup)
    clean_markup, requirements = _preprocess_svg(markup)
    if not requirements["drawable"]:
        raise ValueError(
            "SVG has no supported drawable shapes after preprocessing: "
            + "; ".join(requirements["requirements"])
        )
    out_w = max(1, round(width * scale))
    out_h = max(1, round(height * scale))
    raster = rasterize_svg(root_path, markup, width, height, scale=scale)
    png_bytes = Path(raster["cache_file"]).read_bytes()
    png_sha = raster["png_sha256"]
    master = _preserve_svg_master(root_path, source_info, raw, materialize=True)
    rel_png = _materialize_png(root_path, png_bytes, png_sha, materialize=True)
    asset = Asset(
        id=asset_id,
        kind="image",
        path=rel_png,
        info=MediaInfo(width=out_w, height=out_h, fingerprint=png_sha, alpha=True),
        tags=("typography",),
        streams=("video",),
    )
    entry = {
        "kind": "typography_asset",
        "asset": asset_id,
        "label": label or source_text or asset_id,
        "source_text": source_text,
        "master": master,
        "png": {
            "path": rel_png,
            "sha256": png_sha,
            "width": out_w,
            "height": out_h,
            "cache_key": raster["cache_key"],
            "cache_hit": raster["cache_hit"],
        },
        "font_references": [],
        "requirements": requirements,
        "rasterizer": raster["rasterizer"],
    }
    if record:
        state = _typography_state(root_path)
        state["assets"][asset_id] = entry
        save_editorial_state(root_path, "typography.json", state)
    return {
        "kind": "svg_asset",
        "asset": asset.model_dump(mode="json"),
        "asset_model": asset,
        "master": master,
        "raster": raster,
        "png": entry["png"],
        "entry": entry,
        "warnings": raster["warnings"],
    }


def _caption_style_name(
    seq: Sequence,
    style: TitleStyle,
    target_cue_keys: list[str],
    old_paths: set[str],
) -> tuple[str, Style | None, bool]:
    """Return (style name, existing record or None, creates new record)."""
    existing = {item.name: item for item in seq.styles}
    target_keys = set(target_cue_keys)

    def cue_key(cue: Cue, index: int) -> str:
        return cue.id if cue.id is not None else f"@{index}"

    user_keys = {
        cue_key(cue, index)
        for index, cue in enumerate(seq.cues)
        if cue.style == style.name
    }
    if style.name not in existing:
        path = f"sequences/{seq.id}/styles/{style.name}"
        return style.name, None, path not in old_paths
    if user_keys <= target_keys:
        return style.name, existing[style.name], False
    digest = hashlib.sha256(
        json.dumps(
            {"name": style.name, "targets": sorted(target_keys)}, sort_keys=True
        ).encode("utf8")
    ).hexdigest()[:4]
    candidate = f"{style.name}-{digest}"
    counter = 2
    while True:
        path = f"sequences/{seq.id}/styles/{candidate}"
        if candidate in existing:
            if path in old_paths:
                return candidate, existing[candidate], False
        else:
            return candidate, None, True
        candidate = f"{style.name}-{digest}-{counter}"
        counter += 1


def _caption_style_record(
    seq: Sequence,
    name: str,
    style: TitleStyle,
    existing: Style | None,
    font_file: str | None,
    font_index: int,
) -> Style:
    base = existing.model_dump(mode="json") if existing is not None else Style(name=name).model_dump(mode="json")
    side = min(seq.width, seq.height)
    base.update(
        {
            "name": name,
            "font": style.font,
            "size": max(1, round(style.size * side)),
            "color": style.color,
            "font_file": font_file,
            "font_index": font_index,
            "bold": style.weight == "bold",
            "outline": min(30.0, max(0.0, style.outline * side)) if style.outline else 0.0,
            "outline_color": style.outline_color,
            "shadow": min(100.0, max(0.0, style.shadow * side)),
            "shadow_color": style.shadow_color,
            "alignment": {"left": 1, "center": 2, "right": 3}[style.align],
        }
    )
    return Style.model_validate(base)


def _propose(proposed: dict[str, Any], path: str, value: Any) -> None:
    value = copy.deepcopy(value)
    if path in proposed and proposed[path] != value:
        raise ValueError(f"Conflicting typography edits for {path}")
    proposed[path] = value


def _propose_style_record(
    proposed: dict[str, Any],
    old_paths: set[str],
    seq: Sequence,
    name: str,
    existing_styles: dict[str, Style],
    desired: Style,
    granular_fields: tuple[str, ...],
) -> None:
    path = f"sequences/{seq.id}/styles/{name}"
    if path in old_paths or name not in existing_styles:
        _propose(proposed, path, desired.model_dump(mode="json"))
        return
    data = desired.model_dump(mode="json")
    for field in granular_fields:
        _propose(proposed, f"{path}/{field}", data[field])


def _operations_for_diff(project: Project, merged: Project) -> list[Operation]:
    operations: list[Operation] = []
    original_assets = {asset.id: asset for asset in project.assets}
    for asset in merged.assets:
        previous = original_assets.get(asset.id)
        if previous is None:
            operations.append(Register(asset=asset))
        elif previous != asset:
            operations.append(UpdateAsset(asset=asset))
    for sequence in merged.sequences:
        previous = project.sequence(sequence.id)
        if sequence.cues != previous.cues or sequence.styles != previous.styles:
            operations.append(
                Captions(
                    sequence=sequence.id,
                    cues=sequence.cues,
                    styles=sequence.styles,
                    append=False,
                )
            )
        merged_tracks = {track.id: track for track in sequence.tracks}
        original_tracks = {track.id: track for track in previous.tracks}
        for track_id, track in merged_tracks.items():
            old_track = original_tracks.get(track_id)
            if old_track is None:
                for clip in track.clips:
                    operations.append(
                        Place(sequence=sequence.id, track=track_id, clip=clip)
                    )
                continue
            old_clips = {clip.id: clip for clip in old_track.clips}
            new_clips = {clip.id: clip for clip in track.clips}
            for clip_id in old_clips:
                if clip_id not in new_clips:
                    operations.append(
                        Remove(sequence=sequence.id, track=track_id, clip_id=clip_id)
                    )
            for clip in track.clips:
                old_clip = old_clips.get(clip.id)
                if old_clip is None:
                    operations.append(
                        Place(sequence=sequence.id, track=track_id, clip=clip)
                    )
                    continue
                if old_clip == clip:
                    continue
                if old_clip.model_copy(update={"picture": clip.picture}) == clip:
                    operations.append(
                        Visual(
                            sequence=sequence.id,
                            track=track_id,
                            clip_id=clip.id,
                            settings=clip.picture,
                        )
                    )
                elif old_clip.model_copy(
                    update={"asset": clip.asset, "source_in": clip.source_in}
                ) == clip:
                    operations.append(
                        Replace(
                            sequence=sequence.id,
                            track=track_id,
                            clip_id=clip.id,
                            asset=clip.asset,
                            source_in=clip.source_in,
                        )
                    )
                else:
                    operations.append(
                        Remove(sequence=sequence.id, track=track_id, clip_id=clip.id)
                    )
                    operations.append(
                        Place(sequence=sequence.id, track=track_id, clip=clip)
                    )
            if old_track.model_copy(update={"clips": track.clips}) != track:
                raise ValueError(
                    "Typography edits only modify clips, captions and asset records"
                )
        unchanged = previous.model_copy(
            update={
                "tracks": sequence.tracks,
                "cues": sequence.cues,
                "styles": sequence.styles,
            }
        )
        if unchanged != sequence:
            raise ValueError(
                "Typography edits only modify titles, captions and asset records"
            )
    if len(merged.sequences) != len(project.sequences):
        raise ValueError("Typography edits cannot add or remove sequences")
    return operations


def _apply_proposed_document(
    project: Project,
    proposed: dict[str, Any],
    old_fields: list[dict[str, Any]],
    reset_patterns: tuple[str, ...],
) -> tuple[Project, dict[str, Any]]:
    current_doc = project.model_dump(mode="json")
    current_values: dict[str, Any] = {}
    proposals: dict[str, Any] = {}
    for path, value in proposed.items():
        exists, existing = _doc_get(current_doc, path)
        if exists:
            current_values[path] = existing
        # JSON round-trip normalizes tuples/values consistently for reconciliation.
        proposals[path] = json.loads(json.dumps(value, ensure_ascii=False))
    reconciled = reconcile_fields(current_values, old_fields, proposals, reset_patterns)
    merged_doc = copy.deepcopy(current_doc)
    for item in reconciled["restored"]:
        if item["existed"]:
            _doc_set(merged_doc, item["path"], item["value"])
        else:
            _doc_delete(merged_doc, item["path"])
    for path, value in reconciled["final"].items():
        exists, existing = _doc_get(merged_doc, path)
        if exists and existing == value:
            continue
        _doc_set(merged_doc, path, value)
    merged = Project.model_validate(merged_doc)
    return merged, reconciled


def _card_asset_plan(
    project: Project,
    seq: Sequence,
    targets: list[dict[str, Any]],
    old: dict[str, Any] | None,
    old_paths: set[str],
    instance: str,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, dict[str, Any]]]:
    """Resolve card asset targets, cloning shared cards for scoped edits."""
    old_map = (old.get("metadata", {}).get("asset_map") if old else {}) or {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for obj in targets:
        if obj["kind"] == "card":
            groups.setdefault(obj["asset"], []).append(obj)
    plans: dict[tuple[str, str], dict[str, Any]] = {}
    asset_map: dict[str, dict[str, Any]] = dict(old_map)
    for current_asset_id, group in groups.items():
        old_entry = None
        for obj in group:
            candidate = old_map.get(obj["clip"])
            if candidate is not None:
                old_entry = candidate
                break
        if old_entry is not None:
            target_asset_id = old_entry["asset"]
            mode = old_entry.get("mode", "update")
            original_asset_id = old_entry.get("original_asset", current_asset_id)
            source_asset_id = (
                original_asset_id if mode == "create" else target_asset_id
            )
            if mode == "update":
                try:
                    project.asset(target_asset_id)
                except ValueError:
                    # The previously generated asset disappeared; rebuild from current.
                    mode = "create"
                    original_asset_id = current_asset_id
                    source_asset_id = current_asset_id
        else:
            target_pairs = {
                (seq.id, obj["track"], obj["clip"]) for obj in group
            }
            refs = _asset_references(project, current_asset_id)
            outside = [
                ref
                for ref in refs
                if (ref["sequence"], ref["track"], ref["clip"]) not in target_pairs
            ]
            original_asset_id = current_asset_id
            source_asset_id = current_asset_id
            if not outside:
                mode = "update"
                target_asset_id = current_asset_id
            else:
                mode = "create"
                suffix = hashlib.sha256(
                    f"{instance}:{current_asset_id}".encode()
                ).hexdigest()[:6]
                target_asset_id = f"{current_asset_id}-title-{suffix}"
                existing_ids = {a.id for a in project.assets}
                counter = 2
                while (
                    target_asset_id in existing_ids
                    and f"assets/{target_asset_id}" not in old_paths
                ):
                    target_asset_id = (
                        f"{current_asset_id}-title-{suffix}-{counter}"
                    )
                    counter += 1
        draft = None
        if mode == "create":
            try:
                base_asset = project.asset(source_asset_id)
            except ValueError:
                base_asset = project.asset(current_asset_id)
            draft_data = base_asset.model_dump(mode="json")
            draft_data["id"] = target_asset_id
            draft = Asset.model_validate(draft_data).model_dump(mode="json")
        for obj in group:
            plans[(obj["track"], obj["clip"])] = {
                "asset": target_asset_id,
                "mode": mode,
                "draft": draft,
                "source_asset": source_asset_id,
                "original_asset": original_asset_id,
            }
            entry = {
                "original_asset": original_asset_id,
                "asset": target_asset_id,
                "mode": mode,
            }
            if mode == "create":
                entry["card"] = True
            asset_map[obj["clip"]] = entry
    if not groups:
        return plans, {}
    return plans, asset_map


def _propose_card_line_fields(
    plans: dict[tuple[str, str], dict[str, Any]],
    proposed: dict[str, Any],
    pending_drafts: dict[str, dict[str, Any]],
    obj: dict[str, Any],
    line_index: int,
    fields: dict[str, Any],
) -> None:
    plan = plans[(obj["track"], obj["clip"])]
    if plan["mode"] == "create":
        lines = plan["draft"]["card"]["lines"]
        for field, value in fields.items():
            if field == "text" and not isinstance(value, str):
                value = str(value)
            elif field == "color":
                value = normalize_color(value)
            lines[line_index][field] = value
        pending_drafts[plan["asset"]] = plan["draft"]
    else:
        for field, value in fields.items():
            if field == "color":
                value = normalize_color(value)
            _propose(
                proposed,
                f"assets/{plan['asset']}/card/lines/{line_index}/{field}",
                value,
            )


def _card_line_current(project: Project, asset_id: str, line: int) -> dict[str, Any]:
    asset = project.asset(asset_id)
    if asset.kind != "card" or asset.card is None:
        raise ValueError(f"Asset {asset_id} is not a title card")
    if not 0 <= line < len(asset.card.lines):
        raise ValueError(f"Line {line} outside title card {asset_id}")
    return asset.card.lines[line].model_dump(mode="json")


def _obj_span_range(obj: dict[str, Any]) -> FrameRange:
    return FrameRange.model_validate(obj["span"])

