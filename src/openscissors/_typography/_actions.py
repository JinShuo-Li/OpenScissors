"""Typography action planning and application."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..captions import Cue, Style
from ..edit import (
    Operation,
)
from ..edit import apply as apply_edit
from ..model import Asset, Clip, Project, Sequence
from ..moments import (
    save_editorial_state,
)
from ..store import ConflictError, Store
from ._assets import (
    _apply_proposed_document,
    _caption_style_name,
    _caption_style_record,
    _card_asset_plan,
    _card_line_current,
    _materialize_png,
    _obj_span_range,
    _operations_for_diff,
    _preserve_svg_master,
    _propose,
    _propose_card_line_fields,
    _propose_style_record,
    _svg_source_info,
)
from ._catalog import _resolve_style
from ._fonts import _font_reference, choose_font_for_text
from ._models import (
    ENGINE,
    OWNED_STYLE_FIELDS,
    TitleStyle,
    TypographyRequest,
    _doc_get,
    _expand_type_reset,
)
from ._objects import (
    _asset_references,
    _line_indexes,
    _resolve_targets,
    _target_key,
    _typography_state,
)
from ._svg import rasterize_svg


def _build_restyle(
    *,
    project: Project,
    root_path: Path,
    seq: Sequence,
    targets: list[dict[str, Any]],
    request: TypographyRequest,
    instance: str,
    old: dict[str, Any] | None,
    old_paths: set[str],
    proposed: dict[str, Any],
    warnings: list[str],
    coverage_rows: list[dict[str, Any]],
    hints: list[dict[str, Any]],
    metadata_extra: dict[str, Any],
    materialize: bool,
) -> None:
    if request.text is not None or request.svg is not None or request.svg_markup is not None:
        raise ValueError("restyle does not accept text or SVG fields")
    style = _resolve_style(root_path, request)
    target_cues = [obj for obj in targets if obj["kind"] == "caption"]
    target_cue_keys = [obj["cue_key"] for obj in target_cues]
    card_plans, card_asset_map = _card_asset_plan(
        project, seq, targets, old, old_paths, instance
    )
    pending_drafts: dict[str, dict[str, Any]] = {}
    for obj in targets:
        if obj["kind"] == "card":
            line_indexes = _line_indexes(obj, request, request.target.get("line"))
            card_plan = card_plans[(obj["track"], obj["clip"])]
            for line_index in line_indexes:
                line = _card_line_current(
                    project, card_plan["source_asset"], line_index
                )
                chosen = choose_font_for_text(
                    root_path,
                    line["text"],
                    style.font_file if style.font_file is not None else line.get("font_file"),
                    font_index=0,
                    fallback_fonts=request.fallback_fonts,
                    materialize=materialize,
                )
                warnings.extend(chosen["warnings"])
                coverage_rows.append(
                    {
                        "target": obj["id"],
                        "line": line_index,
                        "text": line["text"],
                        "font_file": chosen["font_file"],
                        "coverage": chosen["coverage"],
                        "fallback_used": chosen["fallback_used"],
                        "ok": chosen["ok"],
                    }
                )
                if style.font_index:
                    warnings.append(
                        "Title cards render font face 0; style font_index applies to "
                        "captions and coverage only"
                    )
                if not chosen["ok"] and request.require_coverage:
                    missing = chosen["coverage"].get("remaining_missing") or chosen[
                        "coverage"
                    ].get("missing", [])
                    raise ValueError(
                        f"Font coverage is incomplete for {obj['label']!r}: "
                        + ", ".join(item["codepoint"] for item in missing)
                    )
                if chosen["fallback_used"]:
                    hints.append(
                        {
                            "action": "font_fallback",
                            "from": style.font_file or line.get("font_file"),
                            "to": chosen["font_file"],
                        }
                    )
                _propose_card_line_fields(
                    card_plans,
                    proposed,
                    pending_drafts,
                    obj,
                    line_index,
                    {
                        "size": style.size,
                        "color": style.color,
                        "weight": style.weight,
                        "align": style.align,
                        "leading": style.leading,
                        "font_file": chosen["font_file"],
                    },
                )
                if card_plan["mode"] == "create":
                    _propose(
                        proposed,
                        f"sequences/{seq.id}/tracks/{obj['track']}/clips/"
                        f"{obj['clip']}/asset",
                        card_plan["asset"],
                    )
    for asset_id in sorted(pending_drafts):
        draft = pending_drafts[asset_id]
        if not any(
            plan["asset"] == asset_id and plan["mode"] == "create"
            for plan in card_plans.values()
        ):
            continue
        _propose(proposed, f"assets/{asset_id}", draft)
    if card_asset_map:
        metadata_extra["asset_map"] = card_asset_map
    if target_cues:
        style_name, existing_style, creates_new = _caption_style_name(
            seq, style, target_cue_keys, old_paths
        )
        existing_styles = {item.name: item for item in seq.styles}
        for obj in target_cues:
            cue = _cue_for_object(seq, obj)
            base_style = existing_style or existing_styles.get(style.name)
            primary = (
                style.font_file
                if style.font_file is not None
                else (base_style.font_file if base_style is not None else None)
            )
            chosen = choose_font_for_text(
                root_path,
                cue.text,
                primary,
                font_index=style.font_index,
                fallback_fonts=request.fallback_fonts,
                materialize=materialize,
            )
            warnings.extend(chosen["warnings"])
            coverage_rows.append(
                {
                    "target": obj["id"],
                    "cue": obj["cue_key"],
                    "text": cue.text,
                    "font_file": chosen["font_file"],
                    "coverage": chosen["coverage"],
                    "fallback_used": chosen["fallback_used"],
                    "ok": chosen["ok"],
                }
            )
            if not chosen["ok"] and request.require_coverage:
                missing = chosen["coverage"].get("remaining_missing") or chosen[
                    "coverage"
                ].get("missing", [])
                raise ValueError(
                    f"Font coverage is incomplete for {obj['label']!r}: "
                    + ", ".join(item["codepoint"] for item in missing)
                )
            if chosen["fallback_used"]:
                hints.append(
                    {
                        "action": "font_fallback",
                        "from": primary,
                        "to": chosen["font_file"],
                    }
                )
            desired = _caption_style_record(
                seq,
                style_name,
                style,
                existing_style,
                chosen["font_file"],
                style.font_index,
            )
            _propose_style_record(
                proposed,
                old_paths,
                seq,
                style_name,
                existing_styles,
                desired,
                OWNED_STYLE_FIELDS,
            )
            _propose(
                proposed,
                f"sequences/{seq.id}/cues/{obj['cue_key']}/style",
                style_name,
            )
        metadata_extra["style"] = style.model_dump(mode="json")
        metadata_extra["style_names"] = [style_name]
        metadata_extra["creates_style"] = creates_new



def _build_replace_text(
    *,
    project: Project,
    root_path: Path,
    seq: Sequence,
    targets: list[dict[str, Any]],
    request: TypographyRequest,
    instance: str,
    old: dict[str, Any] | None,
    old_paths: set[str],
    proposed: dict[str, Any],
    warnings: list[str],
    coverage_rows: list[dict[str, Any]],
    hints: list[dict[str, Any]],
    metadata_extra: dict[str, Any],
    materialize: bool,
) -> None:
    if request.style is not None or request.style_ref is not None:
        raise ValueError("replace_text does not accept style; apply style separately")
    if request.svg is not None or request.svg_markup is not None:
        raise ValueError("replace_text does not accept SVG artwork")
    new_text = request.text if request.text is not None else ""
    if not new_text:
        raise ValueError("replace_text requires non-empty text")
    card_plans, card_asset_map = _card_asset_plan(
        project, seq, targets, old, old_paths, instance
    )
    pending_drafts = {}
    for obj in targets:
        if obj["kind"] == "card":
            line_indexes = _line_indexes(obj, request, request.target.get("line"))
            card_plan = card_plans[(obj["track"], obj["clip"])]
            for line_index in line_indexes:
                line = _card_line_current(
                    project, card_plan["source_asset"], line_index
                )
                primary = (
                    request.font_file
                    if request.font_file is not None
                    else line.get("font_file")
                )
                chosen = choose_font_for_text(
                    root_path,
                    new_text,
                    primary,
                    font_index=0,
                    fallback_fonts=request.fallback_fonts,
                    materialize=materialize,
                )
                warnings.extend(chosen["warnings"])
                coverage_rows.append(
                    {
                        "target": obj["id"],
                        "line": line_index,
                        "text": new_text,
                        "font_file": chosen["font_file"],
                        "coverage": chosen["coverage"],
                        "fallback_used": chosen["fallback_used"],
                        "ok": chosen["ok"],
                    }
                )
                if not chosen["ok"] and request.require_coverage:
                    missing = chosen["coverage"].get("remaining_missing") or chosen[
                        "coverage"
                    ].get("missing", [])
                    raise ValueError(
                        f"Font coverage is incomplete for {obj['label']!r}: "
                        + ", ".join(item["codepoint"] for item in missing)
                    )
                if chosen["fallback_used"]:
                    hints.append(
                        {
                            "action": "font_fallback",
                            "from": primary,
                            "to": chosen["font_file"],
                        }
                    )
                _propose_card_line_fields(
                    card_plans,
                    proposed,
                    pending_drafts,
                    obj,
                    line_index,
                    {"text": new_text, "font_file": chosen["font_file"]},
                )
                if card_plan["mode"] == "create":
                    _propose(
                        proposed,
                        f"sequences/{seq.id}/tracks/{obj['track']}/clips/"
                        f"{obj['clip']}/asset",
                        card_plan["asset"],
                    )
                if request.font_file is not None or chosen["fallback_used"]:
                    metadata_extra.setdefault("font_references", []).append(
                        _font_reference(root_path, chosen["font_file"], chosen["coverage"].get("font"))
                    )
        else:
            if request.font_index and request.font_file is None:
                raise ValueError("font_index requires font_file for captions")
            cue = _cue_for_object(seq, obj)
            if cue.emphasis:
                longest = max(part.end for part in cue.emphasis)
                if len(new_text) < longest:
                    raise ValueError(
                        "Replacement caption text is shorter than an emphasized run; "
                        "adjust emphasis first"
                    )
            existing_style = next(
                item for item in seq.styles if item.name == cue.style
            )
            primary = (
                request.font_file
                if request.font_file is not None
                else existing_style.font_file
            )
            font_index = (
                request.font_index
                if request.font_file is not None
                else existing_style.font_index
            )
            chosen = choose_font_for_text(
                root_path,
                new_text,
                primary,
                font_index=font_index,
                fallback_fonts=request.fallback_fonts,
                materialize=materialize,
            )
            warnings.extend(chosen["warnings"])
            coverage_rows.append(
                {
                    "target": obj["id"],
                    "cue": obj["cue_key"],
                    "text": new_text,
                    "font_file": chosen["font_file"],
                    "coverage": chosen["coverage"],
                    "fallback_used": chosen["fallback_used"],
                    "ok": chosen["ok"],
                }
            )
            if not chosen["ok"] and request.require_coverage:
                missing = chosen["coverage"].get("remaining_missing") or chosen[
                    "coverage"
                ].get("missing", [])
                raise ValueError(
                    f"Font coverage is incomplete for {obj['label']!r}: "
                    + ", ".join(item["codepoint"] for item in missing)
                )
            if chosen["fallback_used"]:
                hints.append(
                    {
                        "action": "font_fallback",
                        "from": primary,
                        "to": chosen["font_file"],
                    }
                )
            _propose(
                proposed, f"sequences/{seq.id}/cues/{obj['cue_key']}/text", new_text
            )
            font_changed = (
                request.font_file is not None
                or chosen["fallback_used"]
                or chosen["font_file"] != existing_style.font_file
                or (request.font_file is not None and font_index != existing_style.font_index)
            )
            if font_changed:
                existing_styles = {item.name: item for item in seq.styles}
                target_cue_keys = [item["cue_key"] for item in targets if item["kind"] == "caption"]
                style_name, style_record, creates_new = _caption_style_name(
                    seq,
                    _title_style_from_caption(seq, existing_style),
                    target_cue_keys,
                    old_paths,
                )
                desired_data = (style_record or existing_style).model_dump(mode="json")
                desired_data.update(
                    {"font_file": chosen["font_file"], "font_index": font_index}
                )
                if style_name != existing_style.name and style_record is None:
                    desired_data["name"] = style_name
                desired = Style.model_validate(desired_data)
                _propose_style_record(
                    proposed,
                    old_paths,
                    seq,
                    style_name,
                    existing_styles,
                    desired,
                    ("font_file", "font_index"),
                )
                if style_name != existing_style.name:
                    _propose(
                        proposed,
                        f"sequences/{seq.id}/cues/{obj['cue_key']}/style",
                        style_name,
                    )
                metadata_extra.setdefault("font_references", []).append(
                    _font_reference(root_path, chosen["font_file"], chosen["coverage"].get("font"))
                )
    for asset_id in sorted(pending_drafts):
        _propose(proposed, f"assets/{asset_id}", pending_drafts[asset_id])
    if card_asset_map:
        metadata_extra["asset_map"] = card_asset_map



def _build_replace_art(
    *,
    project: Project,
    root_path: Path,
    seq: Sequence,
    targets: list[dict[str, Any]],
    request: TypographyRequest,
    instance: str,
    state: dict[str, Any],
    old: dict[str, Any] | None,
    old_paths: set[str],
    proposed: dict[str, Any],
    warnings: list[str],
    metadata_extra: dict[str, Any],
    asset_entry_updates: dict[str, Any],
    materialize: bool,
) -> None:
    if request.text is not None or request.style is not None or request.style_ref:
        raise ValueError("replace_art edits SVG artwork only")
    markup, raw, source_info = _svg_source_info(
        root_path, request.svg, request.svg_markup
    )
    base_width = request.width or seq.width
    base_height = request.height or seq.height
    raster = rasterize_svg(
        root_path,
        markup,
        base_width,
        base_height,
        scale=request.scale,
    )
    png_bytes = Path(raster["cache_file"]).read_bytes()
    png_sha = raster["png_sha256"]
    master = _preserve_svg_master(root_path, source_info, raw, materialize=materialize)
    rel_png = _materialize_png(root_path, png_bytes, png_sha, materialize=materialize)
    out_w, out_h = raster["width"], raster["height"]
    old_asset_map = (old.get("metadata", {}).get("asset_map") if old else {}) or {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for obj in targets:
        groups.setdefault(obj["asset"], []).append(obj)
    asset_map_update = dict(old_asset_map)
    for original_asset_id, group in groups.items():
        old_entry = None
        for obj in group:
            entry = old_asset_map.get(obj["clip"])
            if entry is not None:
                old_entry = entry
                break
        existing_asset = next(
            (a for a in project.assets if a.id == original_asset_id), None
        )
        if existing_asset is None:
            raise ValueError(
                f"Typography target asset no longer exists: {original_asset_id}"
            )
        if old_entry is not None:
            target_asset_id = old_entry["asset"]
            mode = old_entry["mode"]
        else:
            target_clips = {obj["clip"] for obj in group}
            refs = _asset_references(project, original_asset_id)
            outside = [ref for ref in refs if ref["clip"] not in target_clips]
            in_place = (
                existing_asset.kind == "image"
                and (request.scope == "asset" or not outside)
                and not (
                    request.asset_id is not None
                    and request.asset_id != original_asset_id
                )
            )
            if in_place:
                mode = "update"
                target_asset_id = original_asset_id
            else:
                mode = "create"
                if request.asset_id is not None:
                    target_asset_id = request.asset_id
                    if target_asset_id != original_asset_id and any(
                        a.id == target_asset_id for a in project.assets
                    ) and not (old and target_asset_id in old_paths):
                        raise ValueError(
                            f"Asset ID already exists: {target_asset_id}"
                        )
                else:
                    suffix = hashlib.sha256(
                        f"{instance}:{original_asset_id}".encode()
                    ).hexdigest()[:6]
                    target_asset_id = f"{original_asset_id}-art-{suffix}"
                    existing_ids = {a.id for a in project.assets}
                    counter = 2
                    while target_asset_id in existing_ids and not (
                        old and f"assets/{target_asset_id}" in old_paths
                    ):
                        target_asset_id = (
                            f"{original_asset_id}-art-{suffix}-{counter}"
                        )
                        counter += 1
        existing_target_asset = next(
            (a for a in project.assets if a.id == target_asset_id), None
        )
        if existing_target_asset is not None and mode == "update":
            if existing_target_asset.kind != "image":
                raise ValueError("In-place art update requires an image asset")
            asset_data = existing_target_asset.model_dump(mode="json")
            asset_data["path"] = rel_png
            asset_data["info"] = {
                **asset_data.get("info", {}),
                "width": out_w,
                "height": out_h,
                "fingerprint": png_sha,
                "alpha": True,
            }
            asset_data["streams"] = ["video"]
        else:
            tags = list(existing_target_asset.tags) if existing_target_asset else ["typography"]
            asset_data = {
                "id": target_asset_id,
                "kind": "image",
                "path": rel_png,
                "info": {
                    "width": out_w,
                    "height": out_h,
                    "fingerprint": png_sha,
                    "alpha": True,
                },
                "tags": tags,
                "streams": ["video"],
            }
            if existing_target_asset is not None and mode == "create":
                preserve = existing_target_asset.model_dump(mode="json")
                preserve.update(asset_data)
                asset_data = preserve
        asset = Asset.model_validate(asset_data)
        asset_data = asset.model_dump(mode="json")
        asset_path = f"assets/{target_asset_id}"
        if mode == "update" and asset_path not in old_paths:
            for field, value in (
                ("path", asset.path),
                ("info/width", asset.info.width),
                ("info/height", asset.info.height),
                ("info/fingerprint", asset.info.fingerprint),
                ("info/alpha", asset.info.alpha),
            ):
                _propose(proposed, f"{asset_path}/{field}", value)
        else:
            _propose(proposed, asset_path, asset_data)
        card_text = []
        font_refs = []
        for obj in group:
            if obj["kind"] == "card":
                if obj["text"]:
                    card_text.append(obj["text"])
                for ref in obj.get("font_references") or []:
                    reference = _font_reference(root_path, ref)
                    if reference is not None:
                        font_refs.append(reference)
            else:
                previous_entry = state["assets"].get(obj["asset"], {}) if isinstance(state["assets"], dict) else {}
                if not card_text and isinstance(previous_entry, dict):
                    if previous_entry.get("source_text"):
                        card_text.append(previous_entry["source_text"])
                    if previous_entry.get("label") and not font_refs:
                        font_refs.extend(
                            previous_entry.get("font_references", [])
                        )
            _propose(
                proposed,
                f"sequences/{seq.id}/tracks/{obj['track']}/clips/{obj['clip']}/asset",
                target_asset_id,
            )
            asset_map_update[obj["clip"]] = {
                "original_asset": old_entry["original_asset"]
                if old_entry
                else original_asset_id,
                "asset": target_asset_id,
                "mode": mode,
                "master": master,
                "png": rel_png,
            }
        source_text = "\n".join(dict.fromkeys(card_text))
        label = request.label or (
            source_text.splitlines()[0] if source_text else target_asset_id
        )
        asset_entry_updates[target_asset_id] = {
            "kind": "typography_asset",
            "asset": target_asset_id,
            "label": label,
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
            "font_references": [
                ref for ref in font_refs if isinstance(ref, dict) and ref.get("path")
            ],
            "requirements": raster["requirements"],
            "rasterizer": raster["rasterizer"],
            "original_asset": old_entry["original_asset"]
            if old_entry
            else original_asset_id,
            "instance": instance,
        }
    metadata_extra["asset_map"] = asset_map_update
    metadata_extra["svg"] = {
        "source": raster["source"],
        "master": master,
        "scale": raster["scale"],
        "width": out_w,
        "height": out_h,
        "requirements": raster["requirements"],
        "cache_key": raster["cache_key"],
        "cache_hit": raster["cache_hit"],
        "png_sha256": png_sha,
        "png_path": rel_png,
    }
    metadata_extra["raster"] = raster
    warnings.extend(raster["warnings"])



def _build_move(
    *,
    seq: Sequence,
    targets: list[dict[str, Any]],
    request: TypographyRequest,
    old: dict[str, Any] | None,
    proposed: dict[str, Any],
    metadata_extra: dict[str, Any],
) -> None:
    if (
        request.text is not None
        or request.style is not None
        or request.style_ref is not None
        or request.svg is not None
        or request.svg_markup is not None
    ):
        raise ValueError("move edits picture position only")
    base_positions = (old.get("metadata", {}).get("base_positions") if old else {}) or {}
    base_update = dict(base_positions)
    for obj in targets:
        clip = _clip_for_object(seq, obj)
        base = base_positions.get(clip.id) or {
            "x": clip.picture.x,
            "y": clip.picture.y,
        }
        base_update.setdefault(clip.id, dict(base))
        new_x = request.x if request.x is not None else base["x"] + request.dx
        new_y = request.y if request.y is not None else base["y"] + request.dy
        if not (0 <= new_x <= 1 and 0 <= new_y <= 1):
            raise ValueError("move result falls outside the normalized canvas")
        prefix = f"sequences/{seq.id}/tracks/{obj['track']}/clips/{obj['clip']}/picture"
        _propose(proposed, f"{prefix}/x", round(new_x, 9))
        _propose(proposed, f"{prefix}/y", round(new_y, 9))
    metadata_extra["base_positions"] = base_update




def _build_typography(
    project: Project,
    root: Path | str,
    request: TypographyRequest,
    *,
    reset: str | tuple[str, ...] | list[str] | None = None,
    materialize: bool = False,
) -> tuple[dict[str, Any], list[Operation], dict[str, Any]]:
    root_path = Path(root)
    seq = project.sequence(request.sequence)
    targets = _resolve_targets(
        project, root_path, seq, request.target, allow_multiple=request.all
    )
    target_keys = sorted({_target_key(obj) for obj in targets})
    identity = hashlib.sha256(
        json.dumps(
            {"action": request.action, "sequence": seq.id, "targets": target_keys},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf8")
    ).hexdigest()[:10]
    instance = request.instance or f"type-{request.action}-{identity}"
    state = _typography_state(root_path)
    old = state["instances"].get(instance)
    if old is not None:
        old_targets = old.get("metadata", {}).get("target_keys")
        if old_targets is not None and sorted(old_targets) != target_keys:
            raise ValueError(
                f"Instance {instance} belongs to targets {old_targets}, not {target_keys}"
            )
        old_action = old.get("action")
        if old_action is not None and old_action != request.action:
            raise ValueError(
                f"Instance {instance} was created by action {old_action}, not {request.action}"
            )
    old_fields = old.get("fields", []) if old else []
    old_paths = {field["path"] for field in old_fields}
    proposed: dict[str, Any] = {}
    warnings: list[str] = []
    coverage_rows: list[dict[str, Any]] = []
    hints: list[dict[str, Any]] = []
    metadata_extra: dict[str, Any] = {}
    asset_entry_updates: dict[str, Any] = {}

    allowed_kinds = {
        "restyle": {"card", "caption"},
        "replace_text": {"card", "caption"},
        "replace_art": {"card", "art"},
        "move": {"card", "art"},
    }[request.action]
    unsupported = [obj for obj in targets if obj["kind"] not in allowed_kinds]
    if unsupported:
        detail = ", ".join(f"{obj['id']} ({obj['kind']})" for obj in unsupported)
        raise ValueError(
            f"Action {request.action} does not support target kinds: {detail}"
        )

    if request.action == "restyle":
        _build_restyle(
            project=project,
            root_path=root_path,
            seq=seq,
            targets=targets,
            request=request,
            instance=instance,
            old=old,
            old_paths=old_paths,
            proposed=proposed,
            warnings=warnings,
            coverage_rows=coverage_rows,
            hints=hints,
            metadata_extra=metadata_extra,
            materialize=materialize,
        )
    elif request.action == "replace_text":
        _build_replace_text(
            project=project,
            root_path=root_path,
            seq=seq,
            targets=targets,
            request=request,
            instance=instance,
            old=old,
            old_paths=old_paths,
            proposed=proposed,
            warnings=warnings,
            coverage_rows=coverage_rows,
            hints=hints,
            metadata_extra=metadata_extra,
            materialize=materialize,
        )
    elif request.action == "replace_art":
        _build_replace_art(
            project=project,
            root_path=root_path,
            seq=seq,
            targets=targets,
            request=request,
            instance=instance,
            state=state,
            old=old,
            old_paths=old_paths,
            proposed=proposed,
            warnings=warnings,
            metadata_extra=metadata_extra,
            asset_entry_updates=asset_entry_updates,
            materialize=materialize,
        )
    elif request.action == "move":
        _build_move(
            seq=seq,
            targets=targets,
            request=request,
            old=old,
            proposed=proposed,
            metadata_extra=metadata_extra,
        )

    reset_patterns = _expand_type_reset(reset)
    merged, reconciled = _apply_proposed_document(
        project, proposed, old_fields, reset_patterns
    )
    operations = _operations_for_diff(project, merged) if merged != project else []
    if operations:
        applied = apply_edit(project, *operations, root=root_path)
        if applied.model_dump(exclude={"revision"}) != merged.model_dump(
            exclude={"revision"}
        ):
            raise ValueError(
                "Typography proposal could not be represented as one atomic operation batch"
            )
    current_doc = project.model_dump(mode="json")
    changes = []
    for path, value in reconciled["final"].items():
        exists, before = _doc_get(current_doc, path)
        if not exists or before != value:
            changes.append(
                {
                    "path": path,
                    "before": before if exists else None,
                    "after": value,
                }
            )
    affected_spans = [_obj_span_range(obj).model_dump() for obj in targets]
    start = min(item["start"] for item in affected_spans)
    end = max(item["end"] for item in affected_spans)
    target_rows = [
        {
            "id": obj["id"],
            "label": obj["label"],
            "kind": obj["kind"],
            "classification": obj["classification"],
            "clip": obj.get("clip"),
            "track": obj.get("track"),
            "cue": obj.get("cue_key"),
            "asset": obj.get("asset"),
            "span": obj["span"],
            "source": obj.get("source"),
            "bbox": obj.get("bbox"),
            "text": obj.get("text", ""),
        }
        for obj in targets
    ]
    hints.extend(
        [
            {
                "action": "preview_typography",
                "target": targets[0]["id"],
                "aspects": ["16:9", "9:16", "1:1"],
                "optional": True,
            },
            {
                "action": "inspect",
                "kind": "sheet",
                "window": {"start": start, "end": end},
                "optional": True,
            },
        ]
    )
    report = {
        "kind": "typography",
        "revision": project.revision,
        "instance": instance,
        "action": request.action,
        "label": request.label or f"{request.action} {targets[0]['label']}",
        "sequence": seq.id,
        "targets": target_rows,
        "operations": [op.model_dump(mode="json") for op in operations],
        "proposed_changes": changes,
        "generated_paths": sorted(reconciled["final"].keys()),
        "manual_overrides": reconciled["overrides"],
        "reset": reconciled["reset"],
        "affected": [{"start": start, "end": end, "frames": end - start}],
        "glyph_coverage": coverage_rows,
        "warnings": warnings,
        "hints": hints,
        "changed": bool(operations),
        "projected_revision": project.revision + (1 if operations else 0),
        "confidence": 0.92 if not warnings else 0.8,
        "provenance": {
            "module": "typography",
            "method": "editable-typography-records",
            "base_revision": project.revision,
            "svg_engine": ENGINE,
        },
        **metadata_extra,
    }
    sidecar = {
        "kind": "typography",
        "component": "editorial.typography",
        "version": "1.0.0",
        "action": request.action,
        "label": report["label"],
        "sequence": seq.id,
        "targets": target_rows,
        "fields": reconciled["fields"],
        "overrides": reconciled["overrides"],
        "affected": report["affected"],
        "metadata": {
            "instance": instance,
            "request": request.model_dump(mode="json"),
            "target_keys": target_keys,
            "updated_revision": merged.revision,
            **{
                key: metadata_extra[key]
                for key in (
                    "style",
                    "style_names",
                    "asset_map",
                    "base_positions",
                    "font_references",
                )
                if key in metadata_extra
            },
        },
        "updated_revision": merged.revision,
    }
    return report, operations, {
        "sidecar": sidecar,
        "merged": merged,
        "asset_entries": asset_entry_updates,
    }


def _clip_for_object(seq: Sequence, obj: dict[str, Any]) -> Clip:
    if not obj.get("clip"):
        raise ValueError("Caption objects are not clips")
    for track in seq.tracks:
        for clip in track.clips:
            if clip.id == obj["clip"]:
                return clip
    raise ValueError(f"Unknown clip: {obj['clip']}")


def _cue_for_object(seq: Sequence, obj: dict[str, Any]) -> Cue:
    for index, cue in enumerate(seq.cues):
        key = cue.id if cue.id is not None else f"@{index}"
        if key == obj["cue_key"]:
            return cue
    raise ValueError(f"Unknown caption cue: {obj['cue_key']}")


def _alignment_name(alignment: int) -> str:
    column = (alignment - 1) % 3
    return {0: "left", 1: "center", 2: "right"}[column]


def _title_style_from_caption(seq: Sequence, style: Style) -> TitleStyle:
    side = max(1, min(seq.width, seq.height))
    return TitleStyle.model_validate(
        {
            "name": style.name,
            "font": style.font,
            "font_file": style.font_file,
            "font_index": style.font_index,
            "size": min(1.0, max(0.001, style.size / side)),
            "color": style.color,
            "weight": "bold"
            if style.bold or (style.weight is not None and style.weight >= 600)
            else "regular",
            "align": _alignment_name(style.alignment),
            "leading": 1.2,
            "outline": min(0.2, max(0.0, style.outline / side)),
            "outline_color": style.outline_color,
            "shadow": min(0.2, max(0.0, style.shadow / side)),
            "shadow_color": style.shadow_color,
        }
    )


def plan_typography(
    project: Project, root: Path | str, request: TypographyRequest | dict[str, Any]
) -> dict[str, Any]:
    """Return a read-only typography edit proposal with operations and hints."""
    validated = (
        request
        if isinstance(request, TypographyRequest)
        else TypographyRequest.model_validate(request)
    )
    report, _, _ = _build_typography(project, root, validated, materialize=False)
    return {**report, "dry_run": True, "applied": False}


def apply_typography(
    store: Store,
    request: TypographyRequest | dict[str, Any],
    *,
    expected: int | None = None,
    dry_run: bool = False,
    reset: str | tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Apply a typography edit in one Store revision preserving manual overrides."""
    validated = (
        request
        if isinstance(request, TypographyRequest)
        else TypographyRequest.model_validate(request)
    )
    project = store.load()
    if expected is not None and project.revision != expected:
        raise ConflictError(f"Expected revision {expected}, found {project.revision}")
    root = store.path.parent
    report, operations, internal = _build_typography(
        project, root, validated, reset=reset, materialize=not dry_run
    )
    if dry_run:
        return {
            **report,
            "dry_run": True,
            "applied": False,
            "revision": project.revision,
            "projected_revision": project.revision + (1 if operations else 0),
        }
    new_project = store.commit(*operations, expected=expected) if operations else project
    state = _typography_state(root)
    stamp = new_project.revision
    internal["sidecar"]["updated_revision"] = stamp
    internal["sidecar"]["metadata"]["updated_revision"] = stamp
    state["instances"][report["instance"]] = internal["sidecar"]
    for asset_id, entry in internal["asset_entries"].items():
        entry = dict(entry)
        entry["updated_revision"] = stamp
        state["assets"][asset_id] = entry
    save_editorial_state(root, "typography.json", state)
    return {
        **report,
        "revision": new_project.revision,
        "previous_revision": project.revision,
        "projected_revision": new_project.revision,
        "dry_run": False,
        "applied": bool(operations),
        "changed": bool(operations),
        "undo_available": new_project.revision != project.revision,
    }

