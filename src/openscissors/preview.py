"""Dependency accounting, reusable caches and obsolete-request control.

This module backs the incremental preview path:

* classified dependency snapshots keyed by content, render settings, fonts,
  time mappings and engine version;
* frame-region cache metadata and proxy seek helpers;
* content-addressed finished-segment cache with boundary safety checks;
* range preview and encoded delivery reuse helpers;
* a small request controller that cancels obsolete previews and never publishes
  a superseded revision as current.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from .cache import _read_active, active_job
from .ffmpeg_support import filter_complex_file_args
from .layers import content_digest, raster_signature
from .model import Project, Sequence
from .plan import region_reads
from .timing import FrameRange

ENGINE_VERSION = "openscissors-preview/2"
PRIMARY_KINDS = (
    "source_reads",
    "rasterized_layers",
    "compositions",
    "subtitles",
    "mix_buses",
    "encoded_segments",
)
FACTORS = ("content", "render_settings", "fonts", "time_mappings", "engine_version")
SEGMENT_CACHE_SUBDIR = "segments"
SEGMENT_FORMAT = "openscissors.segment-cache/1"
FRAME_META_FORMAT = "openscissors.frame-cache/1"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(value: Any) -> str:
    if isinstance(value, str):
        payload = value.encode("utf8")
    else:
        payload = _canonical(value).encode("utf8")
    return hashlib.sha256(payload).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dedupe_missing(entries: list[dict]) -> list[dict]:
    unique = {}
    for entry in entries:
        if isinstance(entry, dict):
            unique[_canonical(entry)] = entry
    return [unique[key] for key in sorted(unique)]


def _content_sources(dependencies: dict) -> list[dict]:
    """Collect resolved source paths and byte digests from a dependency snapshot."""
    entries: dict[str, str] = {}

    def add(item) -> None:
        if not isinstance(item, dict):
            return
        resolved = item.get("resolved")
        digest = item.get("sha256")
        if isinstance(resolved, str) and isinstance(digest, str):
            entries[resolved] = digest

    for info in dependencies.get("kinds", {}).values():
        if not isinstance(info, dict):
            continue
        for item in info.get("items", []):
            add(item)
            if isinstance(item, dict) and isinstance(item.get("source"), dict):
                add(item["source"])
    for font in dependencies.get("factor_detail", {}).get("fonts", []):
        add(font)
    return [
        {"path": path, "sha256": entries[path]} for path in sorted(entries)
    ]


def _sequence_of(project: Project, sequence: str | Sequence) -> Sequence:
    if isinstance(sequence, str):
        return project.sequence(sequence)
    return sequence


def _resolve_window(seq: Sequence, window: FrameRange | dict | None) -> FrameRange:
    if window is None:
        end = seq.duration_frames
        if end <= 0:
            raise ValueError("Cannot plan an empty sequence")
        return FrameRange(start=0, end=end)
    resolved = FrameRange.model_validate(window)
    if resolved.start < 0:
        raise ValueError("Window must start at or after frame zero")
    if resolved.end > seq.duration_frames:
        raise ValueError("Window exceeds sequence duration")
    return resolved


def _clip_time(clip) -> dict:
    return {
        "span": [clip.span.start, clip.span.end],
        "source_in": str(clip.source_in),
        "rate": str(clip.rate),
        "end_rate": None if clip.end_rate is None else str(clip.end_rate),
        "interpolation": clip.interpolation,
        "enabled": bool(clip.enabled),
    }


def _region_layers(seq: Sequence, region: FrameRange):
    tracks = [t for t in seq.tracks if t.kind == "video" and not t.muted]
    layers = [[c for c, _, _ in region_reads(t, region)] for t in tracks]
    hits = [
        gt
        for gt in seq.transitions
        if max(gt.start, region.start) < min(gt.end, region.end)
    ]
    if hits:
        index = {track.id: position for position, track in enumerate(tracks)}
        for gt in hits:
            for names, anchor in ((gt.outgoing, gt.at - 1), (gt.incoming, gt.at)):
                for name in names:
                    position = index.get(name)
                    if position is None:
                        continue
                    track = tracks[position]
                    clip = next(
                        (
                            c
                            for c in track.clips
                            if c.enabled and c.span.start <= anchor < c.span.end
                        ),
                        None,
                    )
                    if clip is None:
                        continue
                    clips = layers[position]
                    if all(c.id != clip.id for c in clips):
                        clips.append(clip)
                        clips.sort(key=lambda c: c.span.start)
    return layers, hits


def _kind(name: str, items_map: dict[str, dict], *, applies: bool) -> dict:
    if not applies:
        return {
            "key": _sha({"kind": name, "applies": False}),
            "items": [],
            "applies": False,
        }
    items = [items_map[key] for key in sorted(items_map)]
    return {
        "key": _sha({"kind": name, "applies": True, "items": items}),
        "items": items,
        "applies": True,
    }


def _factors(
    content: Any, settings: list, fonts: list, time_mappings: list
) -> dict:
    return {
        "content": _sha(content),
        "render_settings": _sha(settings),
        "fonts": _sha(fonts),
        "time_mappings": _sha(time_mappings),
        "engine_version": ENGINE_VERSION,
    }


def _image_identity(asset, root: Path) -> dict | None:
    if asset.kind != "image" or not asset.path:
        return None
    path = root / asset.path
    ident: dict[str, Any] = {"path": asset.path}
    if path.is_file():
        stat = path.stat()
        ident.update(
            resolved=str(path.resolve()),
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            sha256=content_digest(path),
        )
    else:
        ident.update(resolved=str(path), missing=True)
    if asset.info.fingerprint:
        ident["fingerprint"] = asset.info.fingerprint
    return ident


def _child_bundle(
    project: Project,
    child: Sequence,
    root: Path,
    preview: bool,
    seen: frozenset[str],
) -> dict:
    try:
        window = _resolve_window(child, None)
    except ValueError:
        digest = _sha({"sequence": child.id, "empty": child.model_dump(mode="json")})
        empty_scope = {
            "digest": digest,
            "kinds": {k: _kind(k, {}, applies=False) for k in PRIMARY_KINDS},
            "factors": {f: "" for f in FACTORS},
            "missing_assets": [],
        }
        return {
            "digest": digest,
            "scopes": {
                "video": empty_scope,
                "audio": empty_scope,
                "subtitles": empty_scope,
            },
        }
    bundle = _scope_bundle(project, child, window, root, preview, seen | {child.id})
    digest = _sha(
        {
            "sequence": child.id,
            "video": bundle["video"]["digest"],
            "audio": bundle["audio"]["digest"],
            "subtitles": bundle["subtitles"]["digest"],
        }
    )
    return {"digest": digest, "scopes": bundle}


def _video_scope(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
    preview: bool,
    seen: frozenset[str],
    *,
    scope_name: str,
) -> dict:
    assets = {a.id: a for a in project.assets}
    layers, hits = _region_layers(seq, window)
    key: list[Any] = [
        "rgb-v5",
        seq.background,
        seq.width,
        seq.height,
        str(seq.fps),
        window.start,
        window.end,
    ]
    source_items: dict[str, dict] = {}
    raster_items: dict[str, dict] = {}
    composition_items: dict[str, dict] = {}
    font_items: dict[str, dict] = {}
    missing: list[dict] = []
    time_parts: list[Any] = [
        {"fps": str(seq.fps), "window": [window.start, window.end]}
    ]
    setting_parts: list[Any] = [
        {"background": seq.background, "width": seq.width, "height": seq.height},
        {
            "tracks": [
                {"id": t.id, "muted": t.muted}
                for t in seq.tracks
                if t.kind == "video"
            ]
        },
    ]

    for group in layers:
        key.append("layer")
        for clip in group:
            clip_json = clip.model_dump_json()
            time_parts.append({"clip": clip.id, **_clip_time(clip)})
            setting_parts.append(
                {"clip": clip.id, "picture": clip.picture.model_dump(mode="json")}
            )
            if clip.transition is not None:
                setting_parts.append(
                    {
                        "clip_transition": clip.id,
                        "transition": clip.transition.model_dump(mode="json"),
                    }
                )
            if lut := clip.picture.grade.lut:
                lut_path = root / lut
                if lut_path.is_file():
                    stat = lut_path.stat()
                    lut_digest = content_digest(lut_path)
                    key.append(("lut", str(lut_path.resolve()), lut_digest))
                    lut_item = {
                        "id": f"video-lut:{clip.id}",
                        "kind": "source_reads",
                        "role": "lut",
                        "owner": clip.id,
                        "path": lut,
                        "resolved": str(lut_path.resolve()),
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "sha256": lut_digest,
                    }
                else:
                    key.append(("missing-lut", lut))
                    missing.append({"kind": "lut", "owner": clip.id, "path": lut})
                    lut_item = {
                        "id": f"video-lut:{clip.id}",
                        "kind": "source_reads",
                        "role": "lut",
                        "owner": clip.id,
                        "path": lut,
                        "missing": True,
                    }
                source_items[lut_item["id"]] = lut_item
            if clip.nested:
                child = next(
                    (s for s in project.sequences if s.id == clip.asset), None
                )
                if child is None:
                    missing.append(
                        {
                            "kind": "asset",
                            "asset": clip.asset,
                            "clip": clip.id,
                            "reason": "nested sequence not found",
                        }
                    )
                    key.extend((clip_json, "unresolved", clip.asset))
                    composition_items[f"nested:{clip.id}:{clip.asset}"] = {
                        "id": f"nested:{clip.id}:{clip.asset}",
                        "kind": "compositions",
                        "type": "unresolved_nested",
                        "clip": clip.id,
                        "sequence": clip.asset,
                        "missing": True,
                    }
                elif child.id in seen:
                    child_digest = _sha({"cycle": child.id})
                    key.extend((clip_json, "nested", child_digest))
                    composition_items[f"nested:{clip.id}:{child.id}"] = {
                        "id": f"nested:{clip.id}:{child.id}",
                        "kind": "compositions",
                        "type": "nested_sequence",
                        "clip": clip.id,
                        "sequence": child.id,
                        "digest": child_digest,
                        "cycle": True,
                    }
                else:
                    child_bundle = _child_bundle(project, child, root, preview, seen)
                    child_digest = child_bundle["digest"]
                    for scope_bundle in child_bundle["scopes"].values():
                        missing.extend(scope_bundle.get("missing_assets", []))
                    key.extend((clip_json, "nested", child_digest))
                    composition_items[f"nested:{clip.id}:{child.id}"] = {
                        "id": f"nested:{clip.id}:{child.id}",
                        "kind": "compositions",
                        "type": "nested_sequence",
                        "clip": clip.id,
                        "sequence": child.id,
                        "digest": child_digest,
                    }
                continue
            asset = assets.get(clip.asset)
            if asset is None:
                missing.append(
                    {
                        "kind": "asset",
                        "asset": clip.asset,
                        "clip": clip.id,
                        "reason": "unknown asset",
                    }
                )
                key.extend((clip_json, "unresolved", clip.asset))
                source_items[f"video-asset:{clip.asset}"] = {
                    "id": f"video-asset:{clip.asset}",
                    "kind": "source_reads",
                    "role": "video",
                    "asset": clip.asset,
                    "clips": [clip.id],
                    "missing": True,
                }
                continue
            if asset.kind != "media":
                raster_item = {
                    "id": f"raster:{asset.id}",
                    "kind": "rasterized_layers",
                    "asset_kind": asset.kind,
                    "asset": asset.id,
                    "width": seq.width,
                    "height": seq.height,
                    "asset_digest": _sha(asset.model_dump(mode="json")),
                }
                try:
                    signature = raster_signature(asset, seq.width, seq.height, root)
                except Exception as exc:
                    signature = f"missing:{type(exc).__name__}"
                    missing.append(
                        {
                            "kind": "raster",
                            "asset": asset.id,
                            "clip": clip.id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                raster_item["raster_signature"] = signature
                key.extend((clip_json, "native", signature))
                image_ident = _image_identity(asset, root)
                if image_ident is not None:
                    raster_item["source"] = image_ident
                    if image_ident.get("missing"):
                        missing.append(
                            {
                                "kind": "source",
                                "asset": asset.id,
                                "clip": clip.id,
                                "path": asset.path,
                            }
                        )
                raster_items[raster_item["id"]] = raster_item
                if asset.kind == "card" and asset.card is not None:
                    for index, line in enumerate(asset.card.lines):
                        if not line.font_file:
                            continue
                        font_id = f"card-font:{asset.id}:{line.font_file}"
                        font_item = {
                            "id": font_id,
                            "kind": "fonts",
                            "owner": asset.id,
                            "line": index,
                            "path": line.font_file,
                        }
                        font_path = root / line.font_file
                        if font_path.is_file():
                            stat = font_path.stat()
                            font_item.update(
                                resolved=str(font_path.resolve()),
                                size=stat.st_size,
                                mtime_ns=stat.st_mtime_ns,
                                sha256=content_digest(font_path),
                            )
                        else:
                            font_item["missing"] = True
                            missing.append(
                                {
                                    "kind": "font",
                                    "owner": asset.id,
                                    "path": line.font_file,
                                }
                            )
                        font_items[font_id] = font_item
                continue
            path = root / asset.path
            proxy = bool(preview and asset.proxy and (root / asset.proxy).is_file())
            if proxy:
                path = root / asset.proxy
            ident: dict[str, Any] = {
                "id": f"video-asset:{asset.id}",
                "kind": "source_reads",
                "role": "video",
                "asset": asset.id,
                "path": asset.path,
                "proxy": proxy,
                "rotation": asset.info.rotation,
            }
            if asset.proxy:
                ident["proxy_path"] = asset.proxy
            if asset.info.fingerprint:
                ident["fingerprint"] = asset.info.fingerprint
            if path.is_file():
                stat = path.stat()
                resolved = str(path.resolve())
                content_sha = content_digest(path)
                key.extend(
                    (
                        clip_json,
                        resolved,
                        stat.st_size,
                        stat.st_mtime_ns,
                        asset.info.rotation,
                    )
                )
                # Both preview dependency keys and video.region_spec keys
                # include the selected source bytes (original or proxy), so a
                # file rewritten in place with preserved size/mtime still
                # invalidates cached frames; metadata `sources` remains a
                # second check for legacy entries and later lookups.
                key.append(("content", content_sha))
                ident.update(
                    resolved=resolved,
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    sha256=content_sha,
                )
            else:
                key.extend((clip_json, "missing", str(path), asset.info.rotation))
                ident.update(resolved=str(path), missing=True)
                missing.append(
                    {
                        "kind": "source",
                        "asset": asset.id,
                        "clip": clip.id,
                        "path": asset.path,
                    }
                )
            existing = source_items.get(ident["id"])
            if existing is None:
                source_items[ident["id"]] = {"clips": [clip.id], **ident}
            else:
                existing["clips"] = sorted({*existing.get("clips", []), clip.id})

    for gt in hits:
        key.append(("group", gt.model_dump_json()))
        setting_parts.append(
            {
                "group_transition": gt.id,
                "transition": gt.transition.model_dump(mode="json"),
                "outgoing": list(gt.outgoing),
                "incoming": list(gt.incoming),
            }
        )
        time_parts.append(
            {
                "group_transition": gt.id,
                "start": gt.start,
                "end": gt.end,
                "at": gt.at,
            }
        )
        composition_items[f"group-transition:{gt.id}"] = {
            "id": f"group-transition:{gt.id}",
            "kind": "compositions",
            "type": "group_transition",
            "digest": _sha(gt.model_dump(mode="json")),
            "at": gt.at,
            "start": gt.start,
            "end": gt.end,
        }

    region_digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    content_detail = {
        "source_reads": [source_items[k] for k in sorted(source_items)],
        "rasterized_layers": [raster_items[k] for k in sorted(raster_items)],
        "compositions": [composition_items[k] for k in sorted(composition_items)],
    }
    font_list = [font_items[k] for k in sorted(font_items)]
    factors = _factors(content_detail, setting_parts, font_list, time_parts)
    kinds = {
        "source_reads": _kind("source_reads", source_items, applies=True),
        "rasterized_layers": _kind("rasterized_layers", raster_items, applies=True),
        "compositions": _kind("compositions", composition_items, applies=True),
        "subtitles": _kind("subtitles", {}, applies=False),
        "mix_buses": _kind("mix_buses", {}, applies=False),
        "encoded_segments": _kind("encoded_segments", {}, applies=False),
    }
    dependency_digest = _sha(
        {
            "kinds": {k: kinds[k]["key"] for k in PRIMARY_KINDS},
            "factors": factors,
        }
    )
    return {
        "engine_version": ENGINE_VERSION,
        "scope": scope_name,
        "sequence": seq.id,
        "window": {"start": window.start, "end": window.end},
        "digest": region_digest,
        "dependency_digest": dependency_digest,
        "kinds": kinds,
        "factors": factors,
        "factor_detail": {
            "content": content_detail,
            "render_settings": setting_parts,
            "fonts": font_list,
            "time_mappings": time_parts,
            "engine_version": ENGINE_VERSION,
        },
        "missing_assets": _dedupe_missing(missing),
    }


def _audio_scope(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
    preview: bool,
    seen: frozenset[str],
) -> dict:
    assets = {a.id: a for a in project.assets}
    source_items: dict[str, dict] = {}
    composition_items: dict[str, dict] = {}
    mix_items: dict[str, dict] = {}
    missing: list[dict] = []
    setting_parts: list[Any] = [
        {"sample_rate": seq.sample_rate},
        {"lufs": seq.lufs},
        {"normalize_loudness": seq.lufs is not None},
    ]
    time_parts: list[Any] = [
        {
            "fps": str(seq.fps),
            "window": [window.start, window.end],
            "window_samples": [
                seq.sample_at(window.start),
                seq.sample_at(window.end),
            ],
        },
        {"duration_frames": seq.duration_frames},
    ]
    mix_items["mix:master"] = {
        "id": "mix:master",
        "kind": "mix_buses",
        "scope": "sequence",
        "digest": _sha(
            {
                "mix": seq.master.model_dump(mode="json"),
                "lufs": seq.lufs,
                "sample_rate": seq.sample_rate,
            }
        ),
    }
    for track in seq.tracks:
        if track.kind != "audio":
            continue
        track_id = f"mix:track:{track.id}"
        mix_items[track_id] = {
            "id": track_id,
            "kind": "mix_buses",
            "scope": "track",
            "track": track.id,
            "muted": bool(track.muted),
            "digest": _sha(
                {
                    "mix": track.mix.model_dump(mode="json"),
                    "muted": bool(track.muted),
                    "duck_by": track.duck_by,
                }
            ),
        }
        if track.muted:
            continue
        for clip in track.clips:
            overlap = clip.span.start < window.end and clip.span.end > window.start
            if not overlap:
                continue
            mix_id = f"mix:clip:{track.id}:{clip.id}"
            mix_items[mix_id] = {
                "id": mix_id,
                "kind": "mix_buses",
                "scope": "clip",
                "track": track.id,
                "clip": clip.id,
                "enabled": bool(clip.enabled),
                "digest": _sha(
                    {
                        "mix": clip.mix.model_dump(mode="json"),
                        "enabled": bool(clip.enabled),
                        "span": clip.span.model_dump(mode="json"),
                        "source_in": str(clip.source_in),
                        "rate": str(clip.rate),
                        "end_rate": None
                        if clip.end_rate is None
                        else str(clip.end_rate),
                        "asset": clip.asset,
                        "nested": bool(clip.nested),
                    }
                ),
            }
            if not clip.enabled:
                continue
            time_parts.append(
                {"track": track.id, "clip": clip.id, **_clip_time(clip)}
            )
            if clip.nested:
                child = next(
                    (s for s in project.sequences if s.id == clip.asset), None
                )
                if child is None:
                    missing.append(
                        {
                            "kind": "asset",
                            "asset": clip.asset,
                            "clip": clip.id,
                            "track": track.id,
                            "reason": "nested sequence not found",
                        }
                    )
                    composition_items[f"nested:{clip.id}:{clip.asset}"] = {
                        "id": f"nested:{clip.id}:{clip.asset}",
                        "kind": "compositions",
                        "type": "unresolved_nested",
                        "clip": clip.id,
                        "sequence": clip.asset,
                        "missing": True,
                    }
                elif child.id in seen:
                    child_digest = _sha({"cycle": child.id})
                    composition_items[f"nested:{clip.id}:{child.id}"] = {
                        "id": f"nested:{clip.id}:{child.id}",
                        "kind": "compositions",
                        "type": "nested_sequence",
                        "clip": clip.id,
                        "sequence": child.id,
                        "digest": child_digest,
                        "cycle": True,
                    }
                else:
                    child_bundle = _child_bundle(project, child, root, False, seen)
                    child_digest = child_bundle["digest"]
                    for scope_bundle in child_bundle["scopes"].values():
                        missing.extend(scope_bundle.get("missing_assets", []))
                    composition_items[f"nested:{clip.id}:{child.id}"] = {
                        "id": f"nested:{clip.id}:{child.id}",
                        "kind": "compositions",
                        "type": "nested_sequence",
                        "clip": clip.id,
                        "sequence": child.id,
                        "digest": child_digest,
                    }
                continue
            asset = assets.get(clip.asset)
            if asset is None:
                missing.append(
                    {
                        "kind": "asset",
                        "asset": clip.asset,
                        "clip": clip.id,
                        "track": track.id,
                        "reason": "unknown asset",
                    }
                )
                source_items[f"audio-asset:{clip.asset}"] = {
                    "id": f"audio-asset:{clip.asset}",
                    "kind": "source_reads",
                    "role": "audio",
                    "asset": clip.asset,
                    "clips": [clip.id],
                    "missing": True,
                }
                continue
            if asset.kind != "media":
                source_items[f"audio-asset:{asset.id}"] = {
                    "id": f"audio-asset:{asset.id}",
                    "kind": "source_reads",
                    "role": "audio",
                    "asset": asset.id,
                    "asset_kind": asset.kind,
                    "clips": [clip.id],
                    "asset_digest": _sha(asset.model_dump(mode="json")),
                }
                continue
            path = root / asset.path
            item: dict[str, Any] = {
                "id": f"audio-asset:{asset.id}",
                "kind": "source_reads",
                "role": "audio",
                "asset": asset.id,
                "path": asset.path,
            }
            if asset.info.fingerprint:
                item["fingerprint"] = asset.info.fingerprint
            if path.is_file():
                stat = path.stat()
                item.update(
                    resolved=str(path.resolve()),
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    sha256=content_digest(path),
                )
            else:
                item["missing"] = True
                missing.append(
                    {
                        "kind": "source",
                        "asset": asset.id,
                        "clip": clip.id,
                        "path": asset.path,
                    }
                )
            existing = source_items.get(item["id"])
            if existing is None:
                source_items[item["id"]] = {"clips": [clip.id], **item}
            else:
                existing["clips"] = sorted({*existing.get("clips", []), clip.id})

    content_detail = {
        "source_reads": [source_items[k] for k in sorted(source_items)],
        "compositions": [composition_items[k] for k in sorted(composition_items)],
    }
    factors = _factors(content_detail, setting_parts, [], time_parts)
    kinds = {
        "source_reads": _kind("source_reads", source_items, applies=True),
        "rasterized_layers": _kind("rasterized_layers", {}, applies=False),
        "compositions": _kind("compositions", composition_items, applies=True),
        "subtitles": _kind("subtitles", {}, applies=False),
        "mix_buses": _kind("mix_buses", mix_items, applies=True),
        "encoded_segments": _kind("encoded_segments", {}, applies=False),
    }
    digest = _sha(
        {
            "kinds": {k: kinds[k]["key"] for k in PRIMARY_KINDS},
            "factors": factors,
        }
    )
    return {
        "engine_version": ENGINE_VERSION,
        "scope": "audio",
        "sequence": seq.id,
        "window": {"start": window.start, "end": window.end},
        "digest": digest,
        "dependency_digest": digest,
        "kinds": kinds,
        "factors": factors,
        "factor_detail": {
            "content": content_detail,
            "render_settings": setting_parts,
            "fonts": [],
            "time_mappings": time_parts,
            "engine_version": ENGINE_VERSION,
        },
        "missing_assets": _dedupe_missing(missing),
    }


def _subtitle_scope(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
) -> dict:
    cue_items: dict[str, dict] = {}
    style_items: dict[str, dict] = {}
    font_items: dict[str, dict] = {}
    missing: list[dict] = []
    for style in seq.styles:
        style_items[f"subtitle-style:{style.name}"] = {
            "id": f"subtitle-style:{style.name}",
            "kind": "subtitles",
            "type": "style",
            "digest": _sha(style.model_dump(mode="json")),
            "font": style.font,
            "font_file": style.font_file,
        }
        if style.font_file:
            font_id = f"subtitle-font:{style.font_file}"
            font_item = {
                "id": font_id,
                "kind": "subtitles",
                "type": "font",
                "path": style.font_file,
                "style": style.name,
            }
            font_path = root / style.font_file
            if font_path.is_file():
                stat = font_path.stat()
                font_item.update(
                    resolved=str(font_path.resolve()),
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    sha256=content_digest(font_path),
                )
            else:
                font_item["missing"] = True
                missing.append(
                    {
                        "kind": "font",
                        "owner": f"style:{style.name}",
                        "path": style.font_file,
                    }
                )
            font_items[font_id] = font_item
    for index, cue in enumerate(seq.cues):
        if not (cue.span.start < window.end and cue.span.end > window.start):
            continue
        cue_id = (
            f"subtitle-cue:{cue.id}"
            if cue.id
            else f"subtitle-cue:index:{index}"
        )
        cue_items[cue_id] = {
            "id": cue_id,
            "kind": "subtitles",
            "type": "cue",
            "digest": _sha(cue.model_dump(mode="json")),
            "span": {"start": cue.span.start, "end": cue.span.end},
            "text": cue.text,
            "style": cue.style,
        }
    setting_parts: list[Any] = [
        {"width": seq.width, "height": seq.height, "fps": str(seq.fps)}
    ]
    time_parts: list[Any] = [
        {
            "fps": str(seq.fps),
            "window": [window.start, window.end],
            "burn_start": window.start,
        },
        {
            "cues": [
                {
                    "id": item["id"],
                    "span": item["span"],
                }
                for item in (cue_items[k] for k in sorted(cue_items))
            ]
        },
    ]
    items: dict[str, dict] = {**cue_items, **style_items, **font_items}
    content_detail = {
        "cues": [cue_items[k] for k in sorted(cue_items)],
        "styles": [style_items[k] for k in sorted(style_items)],
        "fonts": [font_items[k] for k in sorted(font_items)],
    }
    factors = _factors(
        content_detail,
        setting_parts,
        [font_items[k] for k in sorted(font_items)],
        time_parts,
    )
    kinds = {
        "source_reads": _kind("source_reads", {}, applies=False),
        "rasterized_layers": _kind("rasterized_layers", {}, applies=False),
        "compositions": _kind("compositions", {}, applies=False),
        "subtitles": _kind("subtitles", items, applies=True),
        "mix_buses": _kind("mix_buses", {}, applies=False),
        "encoded_segments": _kind("encoded_segments", {}, applies=False),
    }
    digest = _sha(
        {
            "kinds": {k: kinds[k]["key"] for k in PRIMARY_KINDS},
            "factors": factors,
        }
    )
    return {
        "engine_version": ENGINE_VERSION,
        "scope": "subtitles",
        "sequence": seq.id,
        "window": {"start": window.start, "end": window.end},
        "digest": digest,
        "dependency_digest": digest,
        "kinds": kinds,
        "factors": factors,
        "factor_detail": {
            "content": content_detail,
            "render_settings": setting_parts,
            "fonts": [font_items[k] for k in sorted(font_items)],
            "time_mappings": time_parts,
            "engine_version": ENGINE_VERSION,
        },
        "missing_assets": _dedupe_missing(missing),
    }


def _scope_bundle(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
    preview: bool,
    seen: frozenset[str],
) -> dict:
    return {
        "video": _video_scope(
            project, seq, window, root, preview, seen, scope_name="video"
        ),
        "audio": _audio_scope(project, seq, window, root, preview, seen),
        "subtitles": _subtitle_scope(project, seq, window, root),
    }


def region_dependencies(
    project: Project,
    sequence: str | Sequence,
    region: FrameRange,
    root: Path | str,
    *,
    preview: bool = True,
    _seen: frozenset[str] | None = None,
) -> dict:
    """Classified dependencies and the exact preview region digest for a span."""
    root = Path(root)
    seq = _sequence_of(project, sequence)
    span = FrameRange.model_validate(region)
    if span.start < 0 or span.end <= span.start:
        raise ValueError("Invalid dependency region")
    seen = frozenset({seq.id}) if _seen is None else _seen | {seq.id}
    return _video_scope(
        project, seq, span, root, preview, seen, scope_name="region"
    )


def video_dependencies(
    project: Project,
    sequence: str | Sequence,
    root: Path | str,
    *,
    window: FrameRange | None = None,
    preview: bool = False,
    _seen: frozenset[str] | None = None,
) -> dict:
    root = Path(root)
    seq = _sequence_of(project, sequence)
    resolved = _resolve_window(seq, window)
    seen = frozenset({seq.id}) if _seen is None else _seen | {seq.id}
    return _video_scope(
        project, seq, resolved, root, preview, seen, scope_name="video"
    )


def audio_dependencies(
    project: Project,
    sequence: str | Sequence,
    root: Path | str,
    *,
    window: FrameRange | None = None,
    preview: bool = False,
    _seen: frozenset[str] | None = None,
) -> dict:
    root = Path(root)
    seq = _sequence_of(project, sequence)
    resolved = _resolve_window(seq, window)
    seen = frozenset({seq.id}) if _seen is None else _seen | {seq.id}
    return _audio_scope(project, seq, resolved, root, preview, seen)


def subtitle_dependencies(
    project: Project,
    sequence: str | Sequence,
    root: Path | str,
    *,
    window: FrameRange | None = None,
) -> dict:
    root = Path(root)
    seq = _sequence_of(project, sequence)
    resolved = _resolve_window(seq, window)
    return _subtitle_scope(project, seq, resolved, root)


def _segment_items(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
    preview: bool,
) -> tuple[list[dict], list[dict]]:
    try:
        from .segmented import partition

        segments = partition(project, seq, window, root)
    except Exception as exc:
        return [], [
            {
                "kind": "partition",
                "error": f"{type(exc).__name__}: {exc}",
                "sequence": seq.id,
            }
        ]
    settings = default_segment_settings(seq)
    items = []
    for index, segment in enumerate(segments):
        deps = region_dependencies(
            project, seq, segment.span, root, preview=preview
        )
        key = segment_key(
            project,
            seq,
            segment.span,
            root,
            native=segment.native,
            settings=settings,
            dependencies=deps,
        )
        items.append(
            {
                "id": f"segment:{index}:{segment.start}-{segment.end}",
                "kind": "encoded_segments",
                "span": segment.span.model_dump(mode="json"),
                "native": segment.native,
                "key": key,
                "sequence": seq.id,
            }
        )
    return items, []


def sequence_dependencies(
    project: Project,
    sequence: str | Sequence,
    root: Path | str,
    *,
    window: FrameRange | None = None,
    preview: bool = False,
    segment_keys: list[dict] | None = None,
    _seen: frozenset[str] | None = None,
) -> dict:
    """Aggregate video, audio, subtitle and segment dependencies for a window."""
    root = Path(root)
    seq = _sequence_of(project, sequence)
    resolved = _resolve_window(seq, window)
    seen = frozenset({seq.id}) if _seen is None else _seen | {seq.id}
    bundle = _scope_bundle(project, seq, resolved, root, preview, seen)
    merged: dict[str, dict[str, dict]] = {k: {} for k in PRIMARY_KINDS}
    applies = {k: False for k in PRIMARY_KINDS}
    missing: list[dict] = []
    for scope_name in ("video", "audio", "subtitles"):
        scoped = bundle[scope_name]
        missing.extend(scoped.get("missing_assets", []))
        for kind in PRIMARY_KINDS:
            info = scoped["kinds"][kind]
            if info["applies"]:
                applies[kind] = True
                for item in info["items"]:
                    merged[kind][item["id"]] = item
    if segment_keys is not None:
        applies["encoded_segments"] = True
        for index, entry in enumerate(segment_keys):
            item = dict(entry)
            item.setdefault("id", f"segment:{index}")
            item.setdefault("kind", "encoded_segments")
            merged["encoded_segments"][item["id"]] = item
    else:
        items, segment_missing = _segment_items(
            project, seq, resolved, root, preview
        )
        missing.extend(segment_missing)
        if items:
            applies["encoded_segments"] = True
            for item in items:
                merged["encoded_segments"][item["id"]] = item
    kinds = {
        kind: _kind(kind, merged[kind], applies=applies[kind])
        for kind in PRIMARY_KINDS
    }
    factors = {
        "content": _sha(
            {
                name: bundle[name]["factors"]["content"]
                for name in ("video", "audio", "subtitles")
            }
        ),
        "render_settings": _sha(
            {
                name: bundle[name]["factors"]["render_settings"]
                for name in ("video", "audio", "subtitles")
            }
        ),
        "fonts": _sha(
            {
                "video": bundle["video"]["factors"]["fonts"],
                "subtitles": bundle["subtitles"]["factors"]["fonts"],
            }
        ),
        "time_mappings": _sha(
            {
                name: bundle[name]["factors"]["time_mappings"]
                for name in ("video", "audio", "subtitles")
            }
        ),
        "engine_version": ENGINE_VERSION,
    }
    digest = _sha(
        {
            "kinds": {k: kinds[k]["key"] for k in PRIMARY_KINDS},
            "factors": factors,
        }
    )
    return {
        "engine_version": ENGINE_VERSION,
        "scope": "sequence",
        "sequence": seq.id,
        "window": {"start": resolved.start, "end": resolved.end},
        "digest": digest,
        "kinds": kinds,
        "factors": factors,
        "scopes": {
            name: {
                "digest": bundle[name]["digest"],
                "kinds": {
                    k: bundle[name]["kinds"][k]["key"] for k in PRIMARY_KINDS
                },
                "factors": bundle[name]["factors"],
                "missing_assets": bundle[name].get("missing_assets", []),
            }
            for name in ("video", "audio", "subtitles")
        },
        "missing_assets": _dedupe_missing(missing),
        "summary": [
            {
                "kind": kind,
                "applies": kinds[kind]["applies"],
                "items": len(kinds[kind]["items"]),
                "key": kinds[kind]["key"],
            }
            for kind in PRIMARY_KINDS
        ],
    }


def compare_dependencies(before: dict, after: dict) -> dict:
    """Explain which dependency kinds and key factors changed between snapshots."""
    changes: dict[str, dict] = {}
    changed_kinds: list[str] = []
    for kind in PRIMARY_KINDS:
        b_info = before.get("kinds", {}).get(
            kind, {"key": None, "items": [], "applies": False}
        )
        a_info = after.get("kinds", {}).get(
            kind, {"key": None, "items": [], "applies": False}
        )
        b_map = {item["id"]: item for item in b_info.get("items", [])}
        a_map = {item["id"]: item for item in a_info.get("items", [])}
        added = sorted(set(a_map) - set(b_map))
        removed = sorted(set(b_map) - set(a_map))
        modified = sorted(
            key
            for key in set(b_map) & set(a_map)
            if _canonical(b_map[key]) != _canonical(a_map[key])
        )
        changed = (
            b_info.get("key") != a_info.get("key")
            or bool(added or removed or modified)
            or b_info.get("applies") != a_info.get("applies")
        )
        if changed:
            changed_kinds.append(kind)
        changes[kind] = {
            "changed": changed,
            "applies": {
                "before": bool(b_info.get("applies", False)),
                "after": bool(a_info.get("applies", False)),
            },
            "before_key": b_info.get("key"),
            "after_key": a_info.get("key"),
            "added": added,
            "removed": removed,
            "modified": modified,
        }
    factor_changes: dict[str, dict] = {}
    changed_factors: list[str] = []
    before_factors = before.get("factors", {})
    after_factors = after.get("factors", {})
    for factor in FACTORS:
        changed = before_factors.get(factor) != after_factors.get(factor)
        if changed:
            changed_factors.append(factor)
        factor_changes[factor] = {
            "changed": changed,
            "before": before_factors.get(factor),
            "after": after_factors.get(factor),
        }
    explanation: list[str] = []
    for kind in changed_kinds:
        entry = changes[kind]
        parts = []
        if entry["added"]:
            parts.append(f"added {len(entry['added'])} ({', '.join(entry['added'][:5])})")
        if entry["removed"]:
            parts.append(
                f"removed {len(entry['removed'])} ({', '.join(entry['removed'][:5])})"
            )
        if entry["modified"]:
            parts.append(
                f"modified {len(entry['modified'])} "
                f"({', '.join(entry['modified'][:5])})"
            )
        if not parts:
            parts.append("key changed")
        explanation.append(f"{kind}: " + "; ".join(parts))
    for factor in changed_factors:
        explanation.append(f"factor {factor} changed")
    digest_changed = (
        before.get("digest") != after.get("digest")
        or bool(changed_kinds or changed_factors)
    )
    missing = _dedupe_missing(
        [
            *before.get("missing_assets", []),
            *after.get("missing_assets", []),
        ]
    )
    return {
        "digest": {
            "before": before.get("digest"),
            "after": after.get("digest"),
            "changed": digest_changed,
        },
        "changed_kinds": changed_kinds,
        "unchanged_kinds": [k for k in PRIMARY_KINDS if k not in changed_kinds],
        "changed_factors": changed_factors,
        "changes": changes,
        "factor_changes": factor_changes,
        "explanation": explanation,
        "missing_assets": missing,
    }


def project_digest(project: Project) -> str:
    """Content digest of a project independent of its revision counter."""
    data = project.model_dump(mode="json")
    data.pop("revision", None)
    return _sha(data)


class FrameCache:
    """Preview frame-region cache wrapper with metadata and explanations."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.directory = self.root / ".osc" / "frames"

    def path(self, digest: str) -> Path:
        return self.directory / f"{digest}.zip"

    def meta_path(self, digest: str) -> Path:
        return self.directory / f"{digest}.meta.json"

    def lookup(self, digest: str, *, verify_engine: bool = True) -> dict:
        target = self.path(digest)
        if not target.is_file():
            return {
                "cached": False,
                "reason": "missing",
                "message": f"no cached frame region for key {digest[:12]}",
                "digest": digest,
                "path": str(target),
                "zip_bytes": 0,
                "metadata": None,
            }
        size = target.stat().st_size
        meta_path = self.meta_path(digest)
        if not meta_path.is_file():
            return {
                "cached": True,
                "reason": "legacy_hit",
                "message": "cached frame region exists without dependency metadata",
                "digest": digest,
                "path": str(target),
                "zip_bytes": size,
                "metadata": None,
            }
        try:
            metadata = json.loads(meta_path.read_text(encoding="utf8"))
            if not isinstance(metadata, dict):
                raise ValueError("metadata is not an object")
        except (OSError, ValueError) as exc:
            return {
                "cached": False,
                "reason": "corrupt_metadata",
                "message": f"unreadable frame cache metadata: {exc}",
                "digest": digest,
                "path": str(target),
                "zip_bytes": size,
                "metadata": None,
            }
        if metadata.get("format") != FRAME_META_FORMAT:
            return {
                "cached": False,
                "reason": "format_mismatch",
                "message": "frame cache metadata format does not match",
                "digest": digest,
                "path": str(target),
                "zip_bytes": size,
                "metadata": metadata,
            }
        if verify_engine and metadata.get("engine_version") != ENGINE_VERSION:
            return {
                "cached": False,
                "reason": "engine_version_changed",
                "message": (
                    f"frame region was rendered by "
                    f"{metadata.get('engine_version')!r}; current engine is "
                    f"{ENGINE_VERSION!r}"
                ),
                "digest": digest,
                "path": str(target),
                "zip_bytes": size,
                "metadata": metadata,
            }
        if metadata.get("digest") not in (None, digest):
            return {
                "cached": False,
                "reason": "digest_mismatch",
                "message": "frame cache metadata digest does not match its key",
                "digest": digest,
                "path": str(target),
                "zip_bytes": size,
                "metadata": metadata,
            }
        sources = metadata.get("sources")
        if isinstance(sources, list):
            for entry in sources:
                if not isinstance(entry, dict):
                    continue
                source_path = entry.get("path")
                expected = entry.get("sha256")
                if not isinstance(source_path, str) or not isinstance(
                    expected, str
                ):
                    continue
                try:
                    current = content_digest(Path(source_path))
                except OSError:
                    return {
                        "cached": False,
                        "reason": "missing_media",
                        "message": (
                            "cached frame region source is unavailable: "
                            f"{source_path}"
                        ),
                        "digest": digest,
                        "path": str(target),
                        "zip_bytes": size,
                        "metadata": metadata,
                    }
                if current != expected:
                    return {
                        "cached": False,
                        "reason": "content_changed",
                        "message": (
                            "cached frame region source content changed: "
                            f"{source_path}"
                        ),
                        "digest": digest,
                        "path": str(target),
                        "zip_bytes": size,
                        "metadata": metadata,
                    }
        return {
            "cached": True,
            "reason": "hit",
            "message": "frame region cache hit",
            "digest": digest,
            "path": str(target),
            "zip_bytes": size,
            "metadata": metadata,
        }

    def write_meta(
        self, digest: str, dependencies: dict, *, extra: dict | None = None
    ) -> dict:
        self.directory.mkdir(parents=True, exist_ok=True)
        metadata = {
            "format": FRAME_META_FORMAT,
            "engine_version": ENGINE_VERSION,
            "digest": digest,
            "sequence": dependencies.get("sequence"),
            "window": dependencies.get("window"),
            "factors": dependencies.get("factors", {}),
            "dependencies": {
                kind: dependencies["kinds"][kind]["key"]
                for kind in PRIMARY_KINDS
                if kind in dependencies.get("kinds", {})
            },
            "missing_assets": dependencies.get("missing_assets", []),
            "sources": _content_sources(dependencies),
        }
        if extra:
            metadata.update(extra)
        target = self.meta_path(digest)
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf8",
            dir=self.directory,
            prefix=f".{digest}.",
            suffix=".meta.tmp",
            delete=False,
        )
        temp_path = Path(handle.name)
        try:
            with handle:
                json.dump(metadata, handle, sort_keys=True, indent=2)
                handle.write("\n")
            os.replace(temp_path, target)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        return metadata

    def invalidate(self, digest: str) -> dict:
        removed = []
        for path in (self.path(digest), self.meta_path(digest)):
            if path.is_file():
                path.unlink(missing_ok=True)
                removed.append(path.name)
        return {"digest": digest, "removed": removed}

    def entries(self) -> list[dict]:
        if not self.directory.is_dir():
            return []
        result = []
        for path in sorted(self.directory.iterdir()):
            if not path.is_file() or path.suffix != ".zip":
                continue
            digest = path.stem
            meta_path = self.meta_path(digest)
            engine_version = None
            has_meta = meta_path.is_file()
            if has_meta:
                try:
                    metadata = json.loads(meta_path.read_text(encoding="utf8"))
                    if isinstance(metadata, dict):
                        engine_version = metadata.get("engine_version")
                except (OSError, ValueError):
                    has_meta = False
            result.append(
                {
                    "digest": digest,
                    "zip_bytes": path.stat().st_size,
                    "has_metadata": has_meta,
                    "engine_version": engine_version,
                }
            )
        return result

    def prune(
        self, valid_digests: list[str] | set[str] | None = None, *, dry_run: bool = False
    ) -> dict:
        live = _read_active(self.root)
        if live and not dry_run:
            kinds = sorted({entry.get("kind", "job") for entry in live})
            raise ValueError(
                "Active jobs are using the project cache: "
                + ", ".join(kinds)
                + ". Wait for them to finish or rerun with --dry-run"
            )
        valid = None if valid_digests is None else set(valid_digests)
        removed = []
        removed_bytes = 0
        kept = 0
        if self.directory.is_dir():
            for path in sorted(self.directory.iterdir()):
                if not path.is_file():
                    continue
                if path.name.endswith(".meta.json"):
                    digest = path.name[: -len(".meta.json")]
                elif path.name.endswith(".zip"):
                    digest = path.name[: -len(".zip")]
                else:
                    continue
                if valid is not None and digest in valid:
                    kept += 1
                    continue
                size = path.stat().st_size
                if not dry_run:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        continue
                removed.append(
                    {"digest": digest, "file": path.name, "bytes": size}
                )
                removed_bytes += size
        return {
            "dry_run": dry_run,
            "valid": None if valid is None else sorted(valid),
            "removed": removed,
            "removed_files": len(removed),
            "removed_bytes": removed_bytes,
            "kept_files": kept,
            "active_jobs": live,
        }

    def seek_frame(
        self,
        project: Project,
        sequence: str | Sequence,
        frame: int,
        *,
        root: Path | str | None = None,
        preview: bool = True,
        stats: dict | None = None,
    ) -> dict:
        """Return one RGB frame, reusing or filling the aligned preview region."""
        started = time.perf_counter()
        cache_root = self.root if root is None else Path(root)
        if cache_root != self.root:
            cache = FrameCache(cache_root)
        else:
            cache = self
        seq = _sequence_of(project, sequence)
        if (
            not isinstance(frame, int)
            or isinstance(frame, bool)
            or frame < 0
            or frame >= seq.duration_frames
        ):
            raise ValueError("Frame is outside the sequence")
        step = max(1, round(seq.fps * 2))
        start = frame // step * step
        region = FrameRange(
            start=start, end=min(start + step, seq.duration_frames)
        )
        dependencies = region_dependencies(
            project, seq, region, cache_root, preview=preview
        )
        digest = dependencies["digest"]
        lookup = cache.lookup(digest)
        cache_hit = bool(lookup["cached"])
        previous_reason = lookup["reason"]
        local_stats = {"hits": 0, "misses": 0}
        if not cache_hit:
            from .video import frames as video_frames
            from .video import region_spec

            # Remove any stale entry (corrupt metadata, changed source bytes)
            # before rendering so video.frames cannot reuse an old region zip.
            cache.invalidate(digest)
            spec_digest = None
            use_video_cache = False
            if preview:
                _, _, spec_digest = region_spec(
                    project, seq, region, cache_root, preview=True
                )
                use_video_cache = spec_digest == digest
            if use_video_cache:
                for _ in video_frames(
                    project,
                    seq,
                    region,
                    cache_root,
                    preview=True,
                    stats=local_stats,
                ):
                    pass
            else:
                if preview and spec_digest is not None and spec_digest != digest:
                    # The legacy frame key differs (for example a content-keyed
                    # LUT or repaired source); drop it so the render is fresh.
                    cache.invalidate(spec_digest)
                cache.directory.mkdir(parents=True, exist_ok=True)
                handle = tempfile.NamedTemporaryFile(
                    dir=cache.directory,
                    prefix=f".{digest}.",
                    suffix=".zip.part",
                    delete=False,
                )
                temp_zip = Path(handle.name)
                handle.close()
                try:
                    render_stats: dict = {}
                    with zipfile.ZipFile(
                        temp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=1
                    ) as archive:
                        for number, data in zip(
                            range(region.start, region.end),
                            video_frames(
                                project,
                                seq,
                                region,
                                cache_root,
                                preview=preview,
                                stats=render_stats,
                            ),
                            strict=True,
                        ):
                            archive.writestr(str(number), data)
                    os.replace(temp_zip, cache.path(digest))
                except BaseException:
                    temp_zip.unlink(missing_ok=True)
                    raise
                local_stats = {"hits": 0, "misses": 1}
            cache.write_meta(digest, dependencies)
            lookup = cache.lookup(digest)
            if not lookup["cached"]:
                raise ValueError(
                    "Frame region render did not populate cache: "
                    + lookup["message"]
                )
        else:
            local_stats = {"hits": 1, "misses": 0}
        if stats is not None:
            stats.update(local_stats)
        with zipfile.ZipFile(lookup["path"]) as archive:
            data = archive.read(str(frame))
        elapsed = (time.perf_counter() - started) * 1000
        if cache_hit:
            code = "cache_hit"
            message = "warm preview region reused from content-addressed cache"
        else:
            code = "cold_render"
            message = (
                f"rendered aligned region [{region.start},{region.end}) because "
                f"cache lookup reported {previous_reason}"
            )
        return {
            "frame": frame,
            "sequence": seq.id,
            "region": {
                "start": region.start,
                "end": region.end,
                "frames": region.length,
            },
            "digest": digest,
            "cached": cache_hit,
            "rendered": not cache_hit,
            "bytes": len(data),
            "width": seq.width,
            "height": seq.height,
            "channel_order": "rgb24",
            "rgb": data,
            "explanation": {
                "code": code,
                "reason": lookup["reason"],
                "previous_reason": previous_reason if not cache_hit else None,
                "message": message,
            },
            "elapsed_ms": round(elapsed, 3),
        }


class SegmentCache:
    """Content-addressed store for finished video segments."""

    def __init__(
        self, root: Path | str, directory: str = SEGMENT_CACHE_SUBDIR
    ):
        self.root = Path(root)
        self.directory = self.root / ".osc" / directory

    def meta_path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def lookup(
        self, key: str, *, verify: bool = True, verify_engine: bool = True
    ) -> dict:
        meta_path = self.meta_path(key)
        if not meta_path.is_file():
            return {
                "cached": False,
                "reason": "missing",
                "message": f"no finished segment cached for key {key[:12]}",
                "key": key,
                "path": None,
                "metadata": None,
                "bytes": 0,
            }
        try:
            metadata = json.loads(meta_path.read_text(encoding="utf8"))
            if not isinstance(metadata, dict):
                raise ValueError("metadata is not an object")
        except (OSError, ValueError) as exc:
            return {
                "cached": False,
                "reason": "corrupt_metadata",
                "message": f"unreadable segment metadata: {exc}",
                "key": key,
                "path": None,
                "metadata": None,
                "bytes": 0,
            }
        if metadata.get("format") != SEGMENT_FORMAT:
            return {
                "cached": False,
                "reason": "format_mismatch",
                "message": "segment cache metadata format does not match",
                "key": key,
                "path": None,
                "metadata": metadata,
                "bytes": 0,
            }
        if metadata.get("key") not in (None, key):
            return {
                "cached": False,
                "reason": "key_mismatch",
                "message": "segment cache metadata key does not match",
                "key": key,
                "path": None,
                "metadata": metadata,
                "bytes": 0,
            }
        if verify_engine and metadata.get("engine_version") != ENGINE_VERSION:
            return {
                "cached": False,
                "reason": "engine_version_changed",
                "message": (
                    f"segment was rendered by "
                    f"{metadata.get('engine_version')!r}; current engine is "
                    f"{ENGINE_VERSION!r}"
                ),
                "key": key,
                "path": None,
                "metadata": metadata,
                "bytes": 0,
            }
        filename = metadata.get("file")
        if (
            not isinstance(filename, str)
            or not filename
            or Path(filename).name != filename
        ):
            return {
                "cached": False,
                "reason": "corrupt_metadata",
                "message": "segment cache metadata has an invalid file name",
                "key": key,
                "path": None,
                "metadata": metadata,
                "bytes": 0,
            }
        media_path = self.directory / filename
        if not media_path.is_file():
            return {
                "cached": False,
                "reason": "missing_media",
                "message": f"cached segment media {filename} is missing",
                "key": key,
                "path": str(media_path),
                "metadata": metadata,
                "bytes": 0,
            }
        size = media_path.stat().st_size
        if verify:
            if metadata.get("bytes") not in (None, size):
                return {
                    "cached": False,
                    "reason": "digest_mismatch",
                    "message": "segment byte count does not match its metadata",
                    "key": key,
                    "path": str(media_path),
                    "metadata": metadata,
                    "bytes": size,
                }
            current = _file_sha256(media_path)
            if metadata.get("sha256") != current:
                return {
                    "cached": False,
                    "reason": "digest_mismatch",
                    "message": "segment checksum does not match its metadata",
                    "key": key,
                    "path": str(media_path),
                    "metadata": metadata,
                    "bytes": size,
                }
        return {
            "cached": True,
            "reason": "hit",
            "message": "finished segment reused from content-addressed cache",
            "key": key,
            "path": str(media_path),
            "metadata": metadata,
            "bytes": size,
        }

    def store(self, key: str, source: Path | str, metadata: dict) -> dict:
        source = Path(source)
        if not source.is_file():
            raise FileNotFoundError(f"Segment source does not exist: {source}")
        self.directory.mkdir(parents=True, exist_ok=True)
        extension = metadata.get("extension") or source.suffix or ".bin"
        if not extension.startswith("."):
            extension = "." + extension
        if any(sep in extension for sep in ("/", "\\")) or len(extension) > 16:
            raise ValueError(f"Invalid segment extension: {extension!r}")
        filename = f"{key}{extension}"
        target = self.directory / filename
        digest = _file_sha256(source)
        size = source.stat().st_size
        record = {
            **{
                k: v
                for k, v in metadata.items()
                if k not in ("format", "engine_version", "key", "file", "sha256", "bytes")
            },
            "format": SEGMENT_FORMAT,
            "engine_version": ENGINE_VERSION,
            "key": key,
            "file": filename,
            "sha256": digest,
            "bytes": size,
        }
        previous_meta = self.meta_path(key)
        previous_file = None
        if previous_meta.is_file():
            try:
                prior = json.loads(previous_meta.read_text(encoding="utf8"))
                if isinstance(prior, dict) and isinstance(prior.get("file"), str):
                    previous_file = prior["file"]
            except (OSError, ValueError):
                previous_file = None
        temp_media = Path(
            tempfile.NamedTemporaryFile(
                dir=self.directory,
                prefix=f".{key}.",
                suffix=".part",
                delete=False,
            ).name
        )
        try:
            shutil.copyfile(source, temp_media)
            os.replace(temp_media, target)
        except BaseException:
            temp_media.unlink(missing_ok=True)
            raise
        meta_temp = Path(
            tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf8",
                dir=self.directory,
                prefix=f".{key}.",
                suffix=".json.part",
                delete=False,
            ).name
        )
        try:
            with meta_temp.open("w", encoding="utf8") as handle:
                json.dump(record, handle, sort_keys=True, indent=2)
                handle.write("\n")
            os.replace(meta_temp, previous_meta)
        except BaseException:
            meta_temp.unlink(missing_ok=True)
            raise
        if previous_file and previous_file != filename:
            old = self.directory / previous_file
            if old.is_file() and Path(previous_file).name == previous_file:
                old.unlink(missing_ok=True)
        return {
            "key": key,
            "path": str(target),
            "metadata": record,
            "bytes": size,
            "sha256": digest,
            "stored": True,
        }

    def invalidate(self, key: str) -> dict:
        removed = []
        meta_path = self.meta_path(key)
        if meta_path.is_file():
            try:
                metadata = json.loads(meta_path.read_text(encoding="utf8"))
                filename = metadata.get("file") if isinstance(metadata, dict) else None
            except (OSError, ValueError):
                filename = None
            if isinstance(filename, str) and Path(filename).name == filename:
                media_path = self.directory / filename
                if media_path.is_file():
                    media_path.unlink(missing_ok=True)
                    removed.append(filename)
            meta_path.unlink(missing_ok=True)
            removed.append(meta_path.name)
        return {"key": key, "removed": removed}

    def entries(self) -> list[dict]:
        if not self.directory.is_dir():
            return []
        result = []
        for path in sorted(self.directory.glob("*.json")):
            if path.name.startswith("."):
                continue
            key = path.stem
            lookup = self.lookup(key, verify=False, verify_engine=False)
            metadata = lookup.get("metadata") or {}
            media_name = metadata.get("file")
            size = 0
            if isinstance(media_name, str):
                media_path = self.directory / media_name
                if media_path.is_file():
                    size = media_path.stat().st_size
            result.append(
                {
                    "key": key,
                    "file": media_name,
                    "bytes": size,
                    "sha256": metadata.get("sha256"),
                    "engine_version": metadata.get("engine_version"),
                    "span": metadata.get("span"),
                    "kind": metadata.get("kind"),
                    "valid": lookup["cached"],
                }
            )
        return result

    def inventory(self) -> dict:
        files = []
        total = 0
        if self.directory.is_dir():
            for path in sorted(self.directory.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    size = path.stat().st_size
                    files.append((path, size))
                    total += size
        return {
            "files": len(files),
            "bytes": total,
            "path": str(self.directory),
            "entries": len(self.entries()),
        }

    def prune(
        self, valid_keys: list[str] | set[str] | None = None, *, dry_run: bool = False
    ) -> dict:
        live = _read_active(self.root)
        if live and not dry_run:
            kinds = sorted({entry.get("kind", "job") for entry in live})
            raise ValueError(
                "Active jobs are using the project cache: "
                + ", ".join(kinds)
                + ". Wait for them to finish or rerun with --dry-run"
            )
        valid = None if valid_keys is None else set(valid_keys)
        removed_files = []
        removed_bytes = 0
        kept_keys = []
        if self.directory.is_dir():
            keep_files: set[str] = set()
            for meta_path in sorted(self.directory.glob("*.json")):
                if meta_path.name.startswith("."):
                    continue
                key = meta_path.stem
                metadata = None
                try:
                    loaded = json.loads(meta_path.read_text(encoding="utf8"))
                    if isinstance(loaded, dict):
                        metadata = loaded
                except (OSError, ValueError):
                    metadata = None
                if valid is not None and key in valid:
                    kept_keys.append(key)
                    filename = (metadata or {}).get("file")
                    if isinstance(filename, str) and Path(filename).name == filename:
                        keep_files.add(filename)
                    continue
                targets = [meta_path]
                if metadata is not None:
                    filename = metadata.get("file")
                    if isinstance(filename, str) and Path(filename).name == filename:
                        targets.append(self.directory / filename)
                for target in targets:
                    if not target.is_file():
                        continue
                    size = target.stat().st_size
                    if not dry_run:
                        try:
                            target.unlink()
                        except FileNotFoundError:
                            continue
                    removed_files.append(target.name)
                    removed_bytes += size
            known_media_suffixes = (".mkv", ".ts", ".mp4", ".bin")
            for path in sorted(self.directory.iterdir()):
                if not path.is_file() or path.name.startswith("."):
                    continue
                if path.name in keep_files:
                    continue
                meta_stem = path.name.rsplit(".", 1)[0]
                meta_exists = self.meta_path(meta_stem).is_file()
                if meta_exists and (valid is None or meta_stem in valid):
                    continue
                if path.suffix in known_media_suffixes:
                    size = path.stat().st_size
                    if not dry_run:
                        try:
                            path.unlink()
                        except FileNotFoundError:
                            continue
                    removed_files.append(path.name)
                    removed_bytes += size
        return {
            "dry_run": dry_run,
            "valid": None if valid is None else sorted(valid),
            "kept_keys": sorted(kept_keys),
            "removed_files": removed_files,
            "removed_count": len(removed_files),
            "removed_bytes": removed_bytes,
            "active_jobs": live,
        }


def _sequence_timebase(seq: Sequence) -> str:
    tick = 1 / seq.fps
    return f"{tick.numerator}/{tick.denominator}"


def default_segment_settings(seq: Sequence) -> dict:
    return {
        "kind": "lossless-video",
        "codec": "ffv1",
        "pixel_format": "yuv420p",
        "container": "mkv",
        "extension": ".mkv",
        "gop": None,
        "preset": None,
        "crf": None,
        "timebase": _sequence_timebase(seq),
        "fps": str(seq.fps),
        "mux_audio": False,
        "audio": "continuous-external",
        "burn_captions": False,
    }


def encoded_segment_settings(
    seq: Sequence,
    *,
    codec: str = "libx264",
    gop: int | None = 24,
    preset: str = "medium",
    crf: int | float | None = None,
    pixel_format: str = "yuv420p",
    timebase: str | None = None,
) -> dict:
    return {
        "kind": "encoded-video",
        "codec": codec,
        "pixel_format": pixel_format,
        "container": "mpegts",
        "extension": ".ts",
        "gop": gop,
        "preset": preset,
        "crf": crf,
        "timebase": timebase or _sequence_timebase(seq),
        "fps": str(seq.fps),
        "mux_audio": False,
        "audio": "continuous-external",
        "burn_captions": bool(seq.cues),
    }


def _normalize_segment_settings(
    seq: Sequence,
    settings: dict | None,
    *,
    encoded: bool | None = None,
) -> dict:
    if settings is None:
        base = (
            encoded_segment_settings(seq)
            if encoded
            else default_segment_settings(seq)
        )
    else:
        base = dict(settings)
        is_encoded = (
            encoded
            if encoded is not None
            else base.get("codec") in ("libx264", "h264")
            or base.get("kind") == "encoded-video"
        )
        defaults = (
            encoded_segment_settings(seq)
            if is_encoded
            else default_segment_settings(seq)
        )
        for key, value in defaults.items():
            base.setdefault(key, value)
    if base.get("codec") in ("libx264", "h264"):
        base["burn_captions"] = bool(seq.cues)
    elif base.get("codec") == "ffv1":
        base["burn_captions"] = False
    return base


def _segment_span(segment) -> FrameRange:
    if isinstance(segment, FrameRange):
        return segment
    if hasattr(segment, "span"):
        return segment.span
    return FrameRange.model_validate(segment)


def segment_key(
    project: Project,
    seq: Sequence,
    span: FrameRange | dict,
    root: Path | str,
    *,
    native: bool,
    settings: dict | None = None,
    dependencies: dict | None = None,
) -> str:
    root = Path(root)
    resolved_span = _segment_span(span)
    normalized = _normalize_segment_settings(seq, settings)
    deps = dependencies or region_dependencies(
        project, seq, resolved_span, root, preview=False
    )
    payload: dict[str, Any] = {
        "engine_version": ENGINE_VERSION,
        "sequence": seq.id,
        "span": {"start": resolved_span.start, "end": resolved_span.end},
        "native": bool(native),
        "settings": normalized,
        "dependencies": {
            "digest": deps["digest"],
            "kinds": {k: deps["kinds"][k]["key"] for k in PRIMARY_KINDS},
            "factors": deps["factors"],
        },
    }
    if normalized.get("burn_captions"):
        subtitles = subtitle_dependencies(project, seq, root, window=resolved_span)
        payload["subtitles"] = {
            "digest": subtitles["digest"],
            "kinds": {k: subtitles["kinds"][k]["key"] for k in PRIMARY_KINDS},
            "factors": subtitles["factors"],
        }
    return _sha(payload)


_STATEFUL_MIX_FIELDS = (
    "gain_keys",
    "denoise",
    "deess",
    "compress",
    "limit",
    "fade_in",
    "fade_out",
)


def _audio_continuity_problems(
    seq: Sequence, span: FrameRange, window: FrameRange
) -> list[str]:
    problems: list[str] = []
    cuts = [
        point
        for point in (span.start, span.end)
        if window.start < point < window.end
    ]
    for field in _STATEFUL_MIX_FIELDS:
        if getattr(seq.master, field):
            problems.append(f"master mix {field} is stateful across the program")
    if seq.lufs is not None:
        problems.append("program loudness normalization (lufs) spans the window")
    for track in seq.tracks:
        if track.kind != "audio" or track.muted:
            continue
        for field in _STATEFUL_MIX_FIELDS:
            if getattr(track.mix, field):
                problems.append(
                    f"track {track.id} mix {field} is stateful across the program"
                )
        if track.duck_by:
            problems.append(f"track {track.id} is ducked by {track.duck_by}")
        for clip in track.clips:
            if not clip.enabled:
                continue
            for field in _STATEFUL_MIX_FIELDS:
                if getattr(clip.mix, field):
                    problems.append(
                        f"audio clip {clip.id} mix {field} is stateful"
                    )
            for point in cuts:
                if clip.span.start < point < clip.span.end:
                    problems.append(
                        f"audio clip {clip.id} "
                        f"[{clip.span.start},{clip.span.end}) crosses segment "
                        f"boundary {point}"
                    )
    return sorted(dict.fromkeys(problems))


def _effect_boundary_problems(
    seq: Sequence, span: FrameRange, window: FrameRange
) -> list[str]:
    problems: list[str] = []
    cuts = [
        point
        for point in (span.start, span.end)
        if window.start < point < window.end
    ]

    def crosses(left: int, right: int) -> list[int]:
        return [point for point in cuts if left < point < right]

    from .segmented import transition_windows

    for left, right in transition_windows(seq):
        hit = crosses(left, right)
        if hit:
            problems.append(
                f"transition window [{left},{right}) crosses segment boundary "
                f"{hit[0]}"
            )
    for gt in seq.transitions:
        hit = crosses(gt.start, gt.end)
        if hit:
            problems.append(
                f"group transition {gt.id} [{gt.start},{gt.end}) crosses "
                f"segment boundary {hit[0]}"
            )
    for track in seq.tracks:
        if track.kind != "video" or track.muted:
            continue
        for clip in track.clips:
            if not clip.enabled:
                continue
            if clip.rate != 1 or clip.end_rate is not None:
                hit = crosses(clip.span.start, clip.span.end)
                if hit:
                    problems.append(
                        f"speed ramp clip {clip.id} "
                        f"[{clip.span.start},{clip.span.end}) crosses segment "
                        f"boundary {hit[0]}"
                    )
            if clip.nested:
                hit = crosses(clip.span.start, clip.span.end)
                if hit:
                    problems.append(
                        f"nested sequence clip {clip.id} "
                        f"[{clip.span.start},{clip.span.end}) crosses segment "
                        f"boundary {hit[0]}"
                    )
    return sorted(dict.fromkeys(problems))


def segment_safety(
    project: Project,
    seq: Sequence,
    segment,
    window: FrameRange,
    root: Path | str,
    *,
    settings: dict | None = None,
) -> dict:
    """Check codec, keyframe, timebase, audio and effect safety for reuse."""
    root = Path(root)
    span = _segment_span(segment)
    win = (
        window
        if isinstance(window, FrameRange)
        else FrameRange.model_validate(window)
    )
    normalized = _normalize_segment_settings(seq, settings)
    checks: list[dict] = []

    def add(name: str, ok: bool, reason: str | None = None, detail: str = "") -> None:
        checks.append(
            {
                "check": name,
                "ok": bool(ok),
                "reason": None if ok else reason,
                "detail": detail,
            }
        )

    if win.start <= span.start < span.end <= win.end:
        add(
            "span",
            True,
            detail=f"frames [{span.start},{span.end}) fit window [{win.start},{win.end})",
        )
    else:
        add(
            "span",
            False,
            f"Segment [{span.start},{span.end}) lies outside window "
            f"[{win.start},{win.end})",
        )

    codec = normalized.get("codec")
    is_intra = codec == "ffv1"
    is_inter = codec in ("libx264", "h264")
    if is_intra:
        add("codec", True, detail="lossless intra-frame FFV1")
    elif is_inter:
        add(
            "codec",
            True,
            detail=f"inter-frame {codec} with closed GOP {normalized.get('gop')}",
        )
    else:
        add(
            "codec",
            False,
            f"Unsupported segment codec {codec!r}; expected ffv1 or libx264",
        )

    if is_intra:
        add(
            "keyframes",
            True,
            detail="intra-frame codec: every frame is a keyframe",
        )
    elif is_inter:
        gop = normalized.get("gop")
        if not isinstance(gop, int) or isinstance(gop, bool) or gop <= 0:
            add(
                "keyframes",
                False,
                f"Inter-frame codec requires a positive integer GOP, got {gop!r}",
            )
        else:
            offset_start = span.start - win.start
            offset_end = span.end - win.start
            if offset_start % gop == 0 and offset_end % gop == 0:
                add(
                    "keyframes",
                    True,
                    detail=(
                        f"closed GOP {gop}: boundaries {span.start} and "
                        f"{span.end} align with window start {win.start}"
                    ),
                )
            else:
                add(
                    "keyframes",
                    False,
                    (
                        f"Segment [{span.start},{span.end}) is not GOP-aligned "
                        f"(gop {gop} from window start {win.start}); stream-copy "
                        f"reuse would split a closed GOP"
                    ),
                    detail=(
                        f"offsets {offset_start},{offset_end} mod {gop} = "
                        f"{offset_start % gop},{offset_end % gop}"
                    ),
                )
    else:
        add(
            "keyframes",
            False,
            "No supported codec for keyframe analysis",
        )

    expected_timebase = _sequence_timebase(seq)
    actual_timebase = normalized.get("timebase")
    actual_fps = normalized.get("fps", str(seq.fps))
    if actual_timebase == expected_timebase and actual_fps == str(seq.fps):
        add(
            "timebase",
            True,
            detail=f"timebase {expected_timebase} matches {seq.fps} fps sequence",
        )
    else:
        add(
            "timebase",
            False,
            (
                f"Segment timebase {actual_timebase!r} / fps {actual_fps!r} "
                f"does not match sequence timebase {expected_timebase!r} / "
                f"fps {str(seq.fps)!r}"
            ),
        )

    if not normalized.get("mux_audio", False):
        add(
            "audio_continuity",
            True,
            detail=(
                "audio is rendered once as a continuous graph outside video "
                "segments"
            ),
        )
    else:
        problems = _audio_continuity_problems(seq, span, win)
        if problems:
            add(
                "audio_continuity",
                False,
                "Per-segment audio muxing is unsafe: " + "; ".join(problems),
                detail="; ".join(problems),
            )
        else:
            add(
                "audio_continuity",
                True,
                detail=(
                    "no clip or stateful processor crosses a segment boundary "
                    "and no program loudness or master state applies"
                ),
            )

    effect_problems = _effect_boundary_problems(seq, span, win)
    if effect_problems:
        add(
            "effect_boundaries",
            False,
            "Effects cross an internal segment boundary: "
            + "; ".join(effect_problems),
            detail="; ".join(effect_problems),
        )
    else:
        add(
            "effect_boundaries",
            True,
            detail=(
                "transitions, speed ramps and nested compositions do not cross "
                "internal segment boundaries"
            ),
        )

    if normalized.get("burn_captions"):
        add(
            "captions",
            True,
            detail=(
                "captions burn into each encoded segment with cue timestamps "
                "clamped to the segment origin"
            ),
        )
    else:
        add(
            "captions",
            True,
            detail="captions burn once during final encode outside cached video segments",
        )

    safe = all(check["ok"] for check in checks)
    reasons = [
        {"check": check["check"], "reason": check["reason"]}
        for check in checks
        if not check["ok"]
    ]
    return {
        "safe": safe,
        "span": {"start": span.start, "end": span.end},
        "checks": checks,
        "reasons": reasons,
        "blocking_checks": [item["check"] for item in reasons],
    }


def _missing_project_assets(
    project: Project, seq: Sequence, window: FrameRange, root: Path
) -> list[dict]:
    missing = []
    assets = {a.id: a for a in project.assets}
    for track in seq.tracks:
        if track.muted:
            continue
        for clip in track.clips:
            if not clip.enabled or clip.nested:
                continue
            if not (clip.span.start < window.end and clip.span.end > window.start):
                continue
            asset = assets.get(clip.asset)
            if asset is None:
                missing.append(
                    {
                        "kind": "asset",
                        "asset": clip.asset,
                        "clip": clip.id,
                        "reason": "unknown asset",
                    }
                )
            elif asset.kind == "media":
                if not (root / asset.path).is_file():
                    missing.append(
                        {
                            "kind": "source",
                            "asset": asset.id,
                            "clip": clip.id,
                            "path": asset.path,
                            "reason": "media file is missing",
                        }
                    )
    return _dedupe_missing(missing)


def reuse_plan(
    before: Project,
    after: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
    settings: dict | None = None,
    preview: bool = False,
    cache: SegmentCache | None = None,
) -> dict:
    """Plan which finished segments can be reused between two revisions."""
    root = Path(root)
    after_seq = after.sequence(sequence)
    if not after_seq.duration_frames:
        raise ValueError("Cannot plan an empty sequence")
    win = _resolve_window(after_seq, window)
    try:
        before_seq = before.sequence(sequence)
    except ValueError:
        before_seq = None
    normalized = _normalize_segment_settings(after_seq, settings)
    cache = cache or SegmentCache(root)
    segments = []
    partition_error = None
    missing: list[dict] = []
    try:
        from .segmented import partition

        segments = partition(after, after_seq, win, root)
    except Exception as exc:
        partition_error = f"{type(exc).__name__}: {exc}"
        missing.extend(_missing_project_assets(after, after_seq, win, root))
    before_map = {}
    before_error = None
    if before_seq is not None and before_seq.duration_frames:
        try:
            from .segmented import partition as partition_before

            for segment in partition_before(before, before_seq, win, root):
                before_map[(segment.start, segment.end)] = segment
        except Exception as exc:
            before_error = f"{type(exc).__name__}: {exc}"

    entries = []
    reused = render_count = unsafe_count = 0
    reused_frames = rendered_frames = 0
    for index, segment in enumerate(segments):
        deps_after = region_dependencies(
            after, after_seq, segment.span, root, preview=preview
        )
        key_after = segment_key(
            after,
            after_seq,
            segment.span,
            root,
            native=segment.native,
            settings=normalized,
            dependencies=deps_after,
        )
        safety = segment_safety(
            after, after_seq, segment.span, win, root, settings=normalized
        )
        before_segment = before_map.get((segment.start, segment.end))
        span_match = (
            before_segment is not None
            and before_segment.native == segment.native
        )
        key_before = None
        diff = None
        if span_match and before_seq is not None:
            deps_before = region_dependencies(
                before, before_seq, segment.span, root, preview=preview
            )
            key_before = segment_key(
                before,
                before_seq,
                segment.span,
                root,
                native=before_segment.native,
                settings=normalized,
                dependencies=deps_before,
            )
            diff = compare_dependencies(deps_before, deps_after)
        lookup = (
            cache.lookup(key_after)
            if safety["safe"]
            else {"cached": False, "reason": "unsafe", "message": None}
        )
        entry = {
            "index": index,
            "span": segment.span.model_dump(mode="json"),
            "native": segment.native,
            "key_after": key_after,
            "key_before": key_before,
            "keys_match": bool(
                span_match and key_before is not None and key_before == key_after
            ),
            "safety": {
                "safe": safety["safe"],
                "reasons": safety["reasons"],
                "blocking_checks": safety["blocking_checks"],
            },
            "cached": bool(lookup["cached"]),
            "cache_reason": lookup["reason"],
            "missing_assets": deps_after.get("missing_assets", []),
        }
        if not safety["safe"]:
            decision = "unsafe"
            unsafe_count += 1
            reasons = [
                {
                    "code": "unsafe_boundary",
                    "check": item["check"],
                    "message": item["reason"],
                }
                for item in safety["reasons"]
            ]
            explanation = "segment reuse blocked: " + "; ".join(
                f"{item['check']}: {item['reason']}"
                for item in safety["reasons"]
            )
        elif entry["keys_match"]:
            if lookup["cached"]:
                decision = "reuse"
                reused += 1
                reused_frames += segment.span.length
                reasons = [
                    {
                        "code": "reuse",
                        "message": "segment dependencies unchanged and cached output is valid",
                    }
                ]
                explanation = (
                    "segment content and settings unchanged; reused finished "
                    "cached segment"
                )
            else:
                decision = "render"
                render_count += 1
                rendered_frames += segment.span.length
                reasons = []
                if lookup["reason"] != "missing":
                    reasons.append(
                        {"code": lookup["reason"], "message": lookup["message"]}
                    )
                reasons.append(
                    {
                        "code": "cache_miss",
                        "message": "segment unchanged but no valid cached output exists",
                    }
                )
                explanation = (
                    "segment unchanged but cache lookup reported "
                    f"{lookup['reason']}; render to populate cache"
                )
        else:
            decision = "render"
            render_count += 1
            rendered_frames += segment.span.length
            if not span_match:
                if before_error is not None:
                    message = (
                        "before revision could not be partitioned: "
                        + before_error
                    )
                elif before_seq is None:
                    message = "sequence is absent from the before revision"
                else:
                    message = (
                        "segment span or render strategy differs from the before "
                        "revision"
                    )
                reasons = [
                    {"code": "segment_boundaries_changed", "message": message}
                ]
                explanation = message
            else:
                changed_kinds = diff["changed_kinds"] if diff else []
                changed_factors = diff["changed_factors"] if diff else []
                summary_text = ", ".join(changed_kinds) or "key inputs"
                reasons = [
                    {
                        "code": "content_changed",
                        "message": f"segment dependencies changed: {summary_text}",
                        "changed_kinds": changed_kinds,
                        "changed_factors": changed_factors,
                    }
                ]
                explanation = (
                    f"segment dependencies changed ({summary_text}); render"
                )
        entry.update(
            {
                "decision": decision,
                "reasons": reasons,
                "explanation": explanation,
                "changed_kinds": diff["changed_kinds"] if diff else [],
                "changed_factors": diff["changed_factors"] if diff else [],
            }
        )
        entries.append(entry)
        missing.extend(deps_after.get("missing_assets", []))

    summary_reasons: list[dict] = []
    missing_unique = _dedupe_missing(missing)
    if partition_error:
        summary_reasons.append(
            {"code": "partition_error", "message": partition_error}
        )
    if missing_unique:
        summary_reasons.append(
            {
                "code": "missing_asset",
                "message": (
                    f"window references {len(missing_unique)} missing dependency "
                    "item(s); output cannot complete until relinked"
                ),
            }
        )
    for entry in entries:
        if entry["decision"] == "unsafe":
            summary_reasons.extend(entry["reasons"])
    all_changed: list[str] = sorted(
        {
            kind
            for entry in entries
            for kind in entry.get("changed_kinds", [])
        }
    )
    content_full_required = bool(
        partition_error or unsafe_count or not segments or reused == 0
    )
    full_render_required = bool(content_full_required or missing_unique)
    if content_full_required:
        decision = "full_render"
        if segments and not partition_error and unsafe_count == 0:
            summary_reasons.append(
                {
                    "code": "no_reusable_segments",
                    "message": (
                        "no segment was reusable; a full render is required"
                    ),
                    "changed_kinds": all_changed,
                }
            )
    elif reused == len(segments):
        decision = "reuse"
    else:
        decision = "partial"
    if decision == "reuse":
        explanation = (
            f"all {len(segments)} segments unchanged and cached; reuse both "
            "picture and finished segments"
        )
    elif decision == "partial":
        explanation = (
            f"{reused} of {len(segments)} segments reusable; render "
            f"{render_count} changed segments"
        )
    elif partition_error:
        explanation = f"cannot partition window for reuse: {partition_error}"
    elif unsafe_count:
        explanation = (
            f"{unsafe_count} segment(s) failed safety checks; a full render is "
            "required"
        )
    elif segments:
        explanation = (
            f"none of {len(segments)} segments were reusable; a full render is "
            "required"
        )
    else:
        explanation = "no segments were planned for this window"
    if missing_unique:
        explanation += (
            f"; {len(missing_unique)} missing dependency item(s) must be "
            "relinked before rendering"
        )
    summary = {
        "segments": len(segments),
        "reusable": reused,
        "render": render_count,
        "unsafe": unsafe_count,
        "reused_frames": reused_frames,
        "rendered_frames": rendered_frames,
        "decision": decision,
        "full_render_required": full_render_required,
        "reasons": summary_reasons,
        "explanation": explanation,
        "changed_kinds": all_changed,
    }
    return {
        "sequence": after_seq.id,
        "window": {"start": win.start, "end": win.end, "frames": win.length},
        "settings": normalized,
        "segments": entries,
        "summary": summary,
        "partition_error": partition_error,
        "before_partition_error": before_error,
        "missing_assets": missing_unique,
    }


def _validate_output(output: Path | str, overwrite: bool) -> Path:
    resolved = Path(output).resolve()
    if resolved.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {resolved}")
    if resolved.exists() and resolved.is_dir():
        raise IsADirectoryError(f"Output is a directory: {resolved}")
    if not resolved.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {resolved.parent}")
    return resolved


def render_with_reuse(
    project: Project,
    sequence: str,
    output: Path | str,
    *,
    root: Path | str = ".",
    window: FrameRange | None = None,
    preview: bool = False,
    reuse: bool = True,
    overwrite: bool = False,
    cancelled=None,
    progress=None,
    stats: dict | None = None,
    segmented: bool | None = None,
) -> dict:
    """Range preview or export, reusing frame regions and lossless segments."""
    root = Path(root)
    stats = stats if stats is not None else {}
    if preview:
        from .media import render as media_render

        p = media_render(
            project,
            sequence,
            output,
            root=root,
            window=window,
            preview=True,
            stats=stats,
            cancelled=cancelled,
            overwrite=overwrite,
            progress=progress,
            segmented=segmented,
        )
        return {
            "mode": "preview",
            "output": str(Path(output).resolve()),
            "window": p.window.model_dump(mode="json"),
            "frames": p.window.length,
            "stats": stats,
            "reuse": {
                "frame_cache": dict(stats),
                "explanation": (
                    "preview frames reuse aligned 2-second regions by content "
                    "digest; audio is mixed continuously"
                ),
            },
        }
    if not reuse:
        from .media import render as media_render

        p = media_render(
            project,
            sequence,
            output,
            root=root,
            window=window,
            preview=False,
            stats=stats,
            cancelled=cancelled,
            overwrite=overwrite,
            progress=progress,
            segmented=segmented,
        )
        return {
            "mode": "full",
            "output": str(Path(output).resolve()),
            "window": p.window.model_dump(mode="json"),
            "frames": p.window.length,
            "stats": stats,
            "reuse": None,
        }
    from .media import resolve_nested
    from .plan import plan as build_plan
    from .segmented import partition, render_segmented

    seq = _sequence_of(project, sequence)
    p = build_plan(seq, window)
    if p.width % 2 or p.height % 2:
        raise ValueError("H.264 4:2:0 output needs even dimensions")
    out = _validate_output(output, overwrite)
    with active_job(root, "render"):
        resolved_project, resolved_seq = resolve_nested(
            project, seq, root, cancelled
        )
        spans = partition(resolved_project, resolved_seq, p.window, root)
        stats["mode"] = "segmented"
        stats["segments"] = [span.model_dump(mode="json") for span in spans]
        render_segmented(
            resolved_project,
            resolved_seq,
            p,
            root,
            out,
            segments=spans,
            cancelled=cancelled,
            progress=progress,
            overwrite=overwrite,
            segment_cache=True,
            stats=stats,
        )
    cache_stats = stats.get("segment_cache", {})
    return {
        "mode": "reuse",
        "output": str(out),
        "window": p.window.model_dump(mode="json"),
        "frames": p.window.length,
        "stats": stats,
        "segments": [span.model_dump(mode="json") for span in spans],
        "reuse": {
            "segments": cache_stats.get("decisions", []),
            "hits": cache_stats.get("hits", 0),
            "misses": cache_stats.get("misses", 0),
            "unsafe": cache_stats.get("unsafe", 0),
            "stored": cache_stats.get("stored", 0),
            "explanation": (
                "unchanged lossless video segments are reused; audio and the "
                "final MP4 encode always run continuously"
            ),
        },
    }


def _run_with_cancel(
    args: list[str],
    *,
    cancelled,
    cwd: Path | None = None,
    stdin=None,
    stdout=None,
) -> str:
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        args,
        stdin=stdin if stdin is not None else subprocess.DEVNULL,
        stdout=stdout,
        stderr=log,
        cwd=cwd,
    ) as proc:
        while proc.poll() is None:
            if cancelled and cancelled.is_set():
                proc.kill()
                raise InterruptedError("Render cancelled")
            try:
                proc.wait(timeout=0.005)
            except subprocess.TimeoutExpired:
                continue
        if proc.wait():
            log.seek(0)
            raise ValueError(
                "Encoding failed: " + log.read().decode(errors="replace")[-2000:]
            )
    return ""


def _stage_captions(
    project: Project,
    seq: Sequence,
    root: Path,
    span: FrameRange,
    directory: Path,
) -> None:
    from .captions import encode, stage_fonts

    if not seq.cues:
        return
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "text.ass").write_text(
        encode(seq, "ass", root=root, burn_start=span.start), encoding="utf8"
    )
    stage_fonts(seq, root, directory / "fonts")


def _segment_encode_args(seq: Sequence, settings: dict, out: Path) -> list[str]:
    fps = f"{seq.fps.numerator}/{seq.fps.denominator}"
    codec = settings.get("codec")
    if codec not in ("libx264", "h264"):
        raise ValueError(f"Unsupported encoded segment codec: {codec!r}")
    gop = settings.get("gop")
    if not isinstance(gop, int) or isinstance(gop, bool) or gop <= 0:
        raise ValueError("Encoded segments require a positive integer GOP")
    args = [
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        str(settings.get("preset") or "medium"),
        "-pix_fmt",
        str(settings.get("pixel_format") or "yuv420p"),
        "-g",
        str(gop),
        "-keyint_min",
        str(gop),
        "-sc_threshold",
        "0",
        "-x264-params",
        f"keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0",
    ]
    if settings.get("crf") is not None:
        args.extend(["-crf", str(settings["crf"])])
    args.extend(["-r", fps, "-f", "mpegts", str(out)])
    return args


def _encode_native_encoded_segment(
    project: Project,
    seq: Sequence,
    span: FrameRange,
    root: Path,
    out: Path,
    settings: dict,
    segment_dir: Path,
    cancelled,
) -> None:
    from . import native

    sub = plan_region(seq, span)
    assets = list(dict.fromkeys(item.asset for item in sub.layers))
    if not assets:
        raise ValueError("Native segment needs at least one source")
    segment_dir.mkdir(parents=True, exist_ok=True)
    script_path = segment_dir / "filters.txt"
    graph = native.cuts(
        sub, {asset: index for index, asset in enumerate(assets)}, seq
    )
    burn = bool(settings.get("burn_captions") and seq.cues)
    if burn:
        _stage_captions(project, seq, root, span, segment_dir)
        graph = graph + ";[v]ass=text.ass:fontsdir=fonts[vout]"
    script_path.write_text(graph, encoding="utf8")
    label = "[vout]" if burn else "[v]"
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-filter_complex_threads",
        "1",
    ]
    for asset in assets:
        args.extend(
            ["-i", str((root / project.asset(asset).path).resolve(strict=True))]
        )
    args.extend(
        [
            *filter_complex_file_args(script_path),
            "-map",
            label,
            *_segment_encode_args(seq, settings, out),
        ]
    )
    _run_with_cancel(args, cancelled=cancelled, cwd=segment_dir)


def _encode_software_encoded_segment(
    project: Project,
    seq: Sequence,
    span: FrameRange,
    root: Path,
    out: Path,
    settings: dict,
    segment_dir: Path,
    cancelled,
    progress,
) -> int:
    from .video import frames as video_frames

    fps = f"{seq.fps.numerator}/{seq.fps.denominator}"
    segment_dir.mkdir(parents=True, exist_ok=True)
    burn = bool(settings.get("burn_captions") and seq.cues)
    if burn:
        _stage_captions(project, seq, root, span, segment_dir)
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{seq.width}x{seq.height}",
        "-framerate",
        fps,
        "-i",
        "pipe:0",
    ]
    if burn:
        args.extend(["-vf", "ass=text.ass:fontsdir=fonts"])
    args.extend(_segment_encode_args(seq, settings, out))
    count = 0
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stderr=log,
        cwd=segment_dir,
    ) as proc:
        try:
            with proc.stdin as pipe:
                for data in video_frames(
                    project, seq, span, root, preview=False
                ):
                    if cancelled and cancelled.is_set():
                        raise InterruptedError("Render cancelled")
                    pipe.write(data)
                    count += 1
                    if progress is not None:
                        progress(count)
        except BrokenPipeError:
            pass
        except BaseException:
            proc.kill()
            raise
        while proc.poll() is None:
            if cancelled and cancelled.is_set():
                proc.kill()
                raise InterruptedError("Render cancelled")
            try:
                proc.wait(timeout=0.005)
            except subprocess.TimeoutExpired:
                continue
        if proc.wait():
            log.seek(0)
            raise ValueError(
                "Encoding failed: " + log.read().decode(errors="replace")[-2000:]
            )
    return count


def plan_region(seq: Sequence, span: FrameRange):
    from .plan import plan as build_plan

    return build_plan(seq, span)


def _render_audio_wav(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
    out: Path,
    cancelled,
) -> None:
    from .sound import graph

    audio_clips = [
        clip
        for track in seq.tracks
        if track.kind == "audio" and not track.muted
        for clip in track.clips
        if clip.enabled and clip.span.start < window.end
    ]
    asset_inputs: dict[str, int] = {}
    for clip in audio_clips:
        if clip.asset not in asset_inputs:
            asset_inputs[clip.asset] = len(asset_inputs)
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-filter_complex_threads",
        "1",
    ]
    for asset_id in asset_inputs:
        args.extend(
            [
                "-i",
                str(
                    (root / project.asset(asset_id).path).resolve(strict=True)
                ),
            ]
        )
    audio_graph = graph(seq, asset_inputs, window.start, window.end)
    script = out.with_suffix(".filters.txt")
    script.write_text(audio_graph, encoding="utf8")
    args.extend(
        [
            *filter_complex_file_args(script),
            "-map",
            "[a]",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(seq.sample_rate),
            str(out),
        ]
    )
    _run_with_cancel(args, cancelled=cancelled)


def _encode_audio_m4a(
    wav: Path,
    out: Path,
    sample_rate: int,
    cancelled,
) -> None:
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        str(wav),
        "-vn",
        "-c:a",
        "aac",
        "-ar",
        str(sample_rate),
        "-movflags",
        "+faststart",
        str(out),
    ]
    _run_with_cancel(args, cancelled=cancelled)


def _mux_delivery(
    segment_paths: list[Path],
    audio_path: Path,
    destination: Path,
    cancelled,
) -> None:
    temp_dir = destination.parent
    concat_list = temp_dir / f"concat-{uuid.uuid4().hex}.txt"
    try:
        lines = []
        for path in segment_paths:
            escaped = str(path).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        concat_list.write_text("\n".join(lines) + "\n", encoding="utf8")
        args = [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(destination),
        ]
        _run_with_cancel(args, cancelled=cancelled)
    finally:
        concat_list.unlink(missing_ok=True)


def render_delivery_reuse(
    project: Project,
    sequence: str,
    output: Path | str,
    *,
    root: Path | str = ".",
    window: FrameRange | None = None,
    reuse: bool = True,
    codec: str = "libx264",
    gop: int | None = 24,
    preset: str = "medium",
    crf: int | float | None = None,
    pixel_format: str = "yuv420p",
    timebase: str | None = None,
    overwrite: bool = False,
    cancelled=None,
    progress=None,
    stats: dict | None = None,
    allow_fallback: bool = True,
) -> dict:
    """Export final MP4, reusing safe encoded video segments when possible."""
    from .media import render as media_render
    from .media import resolve_nested
    from .plan import plan as build_plan
    from .segmented import partition

    root = Path(root)
    stats = stats if stats is not None else {}
    out = _validate_output(output, overwrite)
    seq_orig = _sequence_of(project, sequence)
    p = build_plan(seq_orig, window)
    if p.width % 2 or p.height % 2:
        raise ValueError("H.264 4:2:0 output needs even dimensions")
    win = p.window
    total = win.length
    settings = _normalize_segment_settings(
        seq_orig,
        encoded_segment_settings(
            seq_orig,
            codec=codec,
            gop=gop,
            preset=preset,
            crf=crf,
            pixel_format=pixel_format,
            timebase=timebase,
        ),
        encoded=True,
    )

    def report(phase: str, rendered: int) -> None:
        if progress is not None:
            progress({"phase": phase, "rendered": rendered, "total": total})

    def full_render(
        fallback_reason: str,
        reasons: list[dict],
        planned_entries: list[dict] | None = None,
    ) -> dict:
        media_render(
            project,
            sequence,
            out,
            root=root,
            window=win,
            preview=False,
            stats=stats,
            cancelled=cancelled,
            overwrite=overwrite,
            progress=progress,
        )
        stats.update(
            {
                "mode": "full",
                "fallback": fallback_reason,
                "delivery": {
                    "segments": 0,
                    "reused": 0,
                    "encoded": 0,
                    "reused_frames": 0,
                    "encoded_frames": total,
                    "reasons": reasons,
                },
            }
        )
        return {
            "output": str(out),
            "window": {
                "start": win.start,
                "end": win.end,
                "frames": total,
                "seconds": float(total / seq_orig.fps),
            },
            "fps": str(seq_orig.fps),
            "frames": total,
            "mode": "full",
            "settings": settings,
            "audio": {
                "continuous": True,
                "codec": "aac",
                "sample_rate": seq_orig.sample_rate,
                "samples": seq_orig.sample_at(win.end)
                - seq_orig.sample_at(win.start),
            },
            "segments": planned_entries or [],
            "summary": {
                "segments": len(planned_entries or []),
                "reused": 0,
                "encoded": 0,
                "reused_frames": 0,
                "encoded_frames": total,
                "full_render_required": True,
                "reasons": reasons,
                "explanation": fallback_reason,
            },
            "fallback": fallback_reason,
            "cache": {"hits": 0, "misses": 0, "stored": 0},
        }

    if not reuse:
        return full_render(
            "reuse disabled; full render requested",
            [{"code": "reuse_disabled", "message": "reuse disabled"}],
        )

    with active_job(root, "render"):
        resolved_project, resolved_seq = resolve_nested(
            project, seq_orig, root, cancelled
        )
        spans = partition(resolved_project, resolved_seq, win, root)
        settings = _normalize_segment_settings(
            resolved_seq, settings, encoded=True
        )

        entries = []
        unsafe_reasons: list[dict] = []
        safe_entries = []
        cache = SegmentCache(root)
        for index, segment in enumerate(spans):
            if cancelled and cancelled.is_set():
                raise InterruptedError("Render cancelled")
            safety = segment_safety(
                resolved_project,
                resolved_seq,
                segment.span,
                win,
                root,
                settings=settings,
            )
            deps = region_dependencies(
                resolved_project,
                resolved_seq,
                segment.span,
                root,
                preview=False,
            )
            key = segment_key(
                resolved_project,
                resolved_seq,
                segment.span,
                root,
                native=segment.native,
                settings=settings,
                dependencies=deps,
            )
            entry = {
                "index": index,
                "span": segment.span.model_dump(mode="json"),
                "native": segment.native,
                "key": key,
                "safety": {
                    "safe": safety["safe"],
                    "reasons": safety["reasons"],
                },
                "decision": "encode",
                "cached": False,
                "reason": None,
                "explanation": None,
                "bytes": 0,
            }
            if not safety["safe"]:
                for reason in safety["reasons"]:
                    unsafe_reasons.append(
                        {
                            "code": "unsafe_boundary",
                            "check": reason["check"],
                            "message": reason["reason"],
                            "span": segment.span.model_dump(mode="json"),
                        }
                    )
                entry["decision"] = "unsafe"
                entry["reason"] = "unsafe"
                entry["explanation"] = (
                    "segment cannot be reused safely: "
                    + "; ".join(
                        f"{item['check']}: {item['reason']}"
                        for item in safety["reasons"]
                    )
                )
                entries.append(entry)
                continue
            safe_entries.append((segment, key, deps, entry))
            entries.append(entry)

        if unsafe_reasons:
            if not allow_fallback:
                detail = "; ".join(
                    f"{item['check']}: {item['message']}"
                    for item in unsafe_reasons
                )
                raise ValueError("Full render required: " + detail)
            return full_render(
                "unsafe segment boundaries require a full render: "
                + "; ".join(
                    f"{item['check']}: {item['message']}"
                    for item in unsafe_reasons
                ),
                unsafe_reasons,
                entries,
            )

        cache_hits = cache_misses = cache_stored = 0
        reused_frames = encoded_frames = 0
        done_frames = 0
        outputs: list[Path] = []
        with tempfile.TemporaryDirectory(dir=out.parent) as temp:
            tmpdir = Path(temp)
            segment_paths: list[Path] = []
            for segment, key, deps, entry in safe_entries:
                if cancelled and cancelled.is_set():
                    raise InterruptedError("Render cancelled")
                lookup = cache.lookup(key)
                if lookup["cached"]:
                    entry["decision"] = "reuse"
                    entry["cached"] = True
                    entry["reason"] = lookup["reason"]
                    entry["explanation"] = (
                        "encoded segment unchanged and cached output is valid; "
                        "reused for stream-copy delivery"
                    )
                    entry["bytes"] = lookup["bytes"]
                    cache_hits += 1
                    reused_frames += segment.span.length
                    done_frames += segment.span.length
                    report("encoding", done_frames)
                    segment_paths.append(Path(lookup["path"]))
                    outputs.append(Path(lookup["path"]))
                    continue
                report(
                    "encoding" if segment.native else "rendering",
                    done_frames,
                )
                index = entry["index"]
                target = tmpdir / f"segment-{index:04d}.ts"
                segment_dir = tmpdir / f"segment-{index:04d}"
                if segment.native:
                    _encode_native_encoded_segment(
                        resolved_project,
                        resolved_seq,
                        segment.span,
                        root,
                        target,
                        settings,
                        segment_dir,
                        cancelled,
                    )
                else:
                    _encode_software_encoded_segment(
                        resolved_project,
                        resolved_seq,
                        segment.span,
                        root,
                        target,
                        settings,
                        segment_dir,
                        cancelled,
                        lambda count, base=done_frames: report(
                            "rendering", base + count
                        ),
                    )
                if cancelled and cancelled.is_set():
                    raise InterruptedError("Render cancelled")
                stored = cache.store(
                    key,
                    target,
                    {
                        "kind": "encoded-video",
                        "sequence": resolved_seq.id,
                        "span": segment.span.model_dump(mode="json"),
                        "native": segment.native,
                        "settings": settings,
                        "dependencies": {
                            "digest": deps["digest"],
                            "kinds": {
                                k: deps["kinds"][k]["key"] for k in PRIMARY_KINDS
                            },
                            "factors": deps["factors"],
                        },
                        "extension": ".ts",
                    },
                )
                cache_misses += 1
                cache_stored += 1
                encoded_frames += segment.span.length
                done_frames += segment.span.length
                report("encoding", done_frames)
                entry["decision"] = "encoded"
                entry["cached"] = False
                entry["reason"] = lookup["reason"]
                entry["explanation"] = (
                    "segment missing or stale in cache ("
                    + str(lookup["reason"])
                    + "); encoded and stored atomically"
                )
                entry["bytes"] = stored["bytes"]
                segment_paths.append(Path(stored["path"]))
                outputs.append(Path(stored["path"]))

            if cancelled and cancelled.is_set():
                raise InterruptedError("Render cancelled")
            audio_deps = audio_dependencies(
                resolved_project,
                resolved_seq,
                root,
                window=win,
                preview=False,
            )
            audio_key = _sha(
                {
                    "engine_version": ENGINE_VERSION,
                    "kind": "delivery-audio/1",
                    "sequence": resolved_seq.id,
                    "sample_rate": resolved_seq.sample_rate,
                    "window": [win.start, win.end],
                    "settings": {"codec": "aac", "container": "m4a"},
                    "dependencies": {
                        "digest": audio_deps["digest"],
                        "kinds": {
                            kind: audio_deps["kinds"][kind]["key"]
                            for kind in PRIMARY_KINDS
                        },
                        "factors": audio_deps["factors"],
                    },
                }
            )
            audio_cache = SegmentCache(root, directory="mixes")
            audio_lookup = audio_cache.lookup(audio_key)
            audio_hit = bool(audio_lookup["cached"])
            if audio_hit:
                audio_path = Path(audio_lookup["path"])
                audio_decision = "reuse"
            else:
                wav_path = tmpdir / "audio.wav"
                _render_audio_wav(
                    resolved_project,
                    resolved_seq,
                    win,
                    root,
                    wav_path,
                    cancelled,
                )
                encoded_audio = tmpdir / "audio.m4a"
                _encode_audio_m4a(
                    wav_path,
                    encoded_audio,
                    resolved_seq.sample_rate,
                    cancelled,
                )
                if cancelled and cancelled.is_set():
                    raise InterruptedError("Render cancelled")
                stored_audio = audio_cache.store(
                    audio_key,
                    encoded_audio,
                    {
                        "kind": "audio-mix",
                        "sequence": resolved_seq.id,
                        "span": {"start": win.start, "end": win.end},
                        "sample_rate": resolved_seq.sample_rate,
                        "settings": {"codec": "aac", "container": "m4a"},
                        "dependencies": {
                            "digest": audio_deps["digest"],
                            "kinds": {
                                kind: audio_deps["kinds"][kind]["key"]
                                for kind in PRIMARY_KINDS
                            },
                            "factors": audio_deps["factors"],
                        },
                        "extension": ".m4a",
                    },
                )
                audio_path = Path(stored_audio["path"])
                audio_decision = "encode"
            report("encoding", total)
            destination = tmpdir / "output.mp4"
            _mux_delivery(
                segment_paths,
                audio_path,
                destination,
                cancelled,
            )
            if cancelled and cancelled.is_set():
                raise InterruptedError("Render cancelled")
            if overwrite and out.exists():
                os.replace(destination, out)
            else:
                os.link(destination, out)

    reused_count = cache_hits
    encoded_count = cache_misses
    audio_note = (
        "audio mix reused from the content-addressed mix cache"
        if audio_hit
        else "audio mixed continuously on one clock and encoded once"
    )
    summary = {
        "segments": len(spans),
        "reused": reused_count,
        "encoded": encoded_count,
        "reused_frames": reused_frames,
        "encoded_frames": encoded_frames,
        "full_render_required": False,
        "reasons": [],
        "explanation": (
            f"reused {reused_count} safe encoded segment(s) "
            f"({reused_frames} frames); encoded {encoded_count} changed "
            f"segment(s) ({encoded_frames} frames); {audio_note}"
        ),
    }
    result_summary = {
        "segments": len(spans),
        "hits": cache_hits,
        "misses": cache_misses,
        "stored": cache_stored,
    }
    stats["mode"] = "delivery-reuse"
    stats["delivery"] = result_summary
    report("finished", total)
    return {
        "output": str(out),
        "window": {
            "start": win.start,
            "end": win.end,
            "frames": total,
            "seconds": float(total / resolved_seq.fps),
        },
        "fps": str(resolved_seq.fps),
        "frames": total,
        "mode": "delivery-reuse",
        "settings": settings,
        "audio": {
            "continuous": True,
            "codec": "aac",
            "sample_rate": resolved_seq.sample_rate,
            "samples": resolved_seq.sample_at(win.end)
            - resolved_seq.sample_at(win.start),
            "decision": audio_decision,
            "key": audio_key,
            "reused": audio_hit,
            "cache_reason": audio_lookup["reason"],
        },
        "segments": entries,
        "summary": summary,
        "fallback": None,
        "cache": {
            "hits": cache_hits,
            "misses": cache_misses,
            "stored": cache_stored,
        },
    }


class PreviewRequest:
    def __init__(
        self,
        request_id: str,
        key: str,
        generation: int,
        project: Project,
        sequence: str,
        revision: int,
        digest: str,
        window: FrameRange,
        preview: bool,
        segmented: bool | None,
        root: Path,
        output: Path,
        staged: Path,
        overwrite: bool,
    ):
        self.id = request_id
        self.key = key
        self.generation = generation
        self.project = project
        self.sequence = sequence
        self.revision = revision
        self.digest = digest
        self.window = window
        self.preview = preview
        self.segmented = segmented
        self.root = root
        self.output = output
        self.staged: Path | None = staged
        self.overwrite = overwrite
        self.state = "queued"
        self.current = False
        self.stale = False
        self.stale_reason: str | None = None
        self.cancelled = False
        self.error: str | None = None
        self.published_path: str | None = None
        self.progress: dict | None = None
        self.stats: dict = {}
        self.superseded_by: str | None = None
        self.started = 0.0
        self.finished = 0.0
        self.cancel_event = threading.Event()
        self.reused = False

    def summary(self) -> dict:
        now = time.perf_counter()
        elapsed = None
        if self.started:
            end = self.finished or now
            elapsed = round((end - self.started) * 1000, 2)
        return {
            "request_id": self.id,
            "key": self.key,
            "generation": self.generation,
            "sequence": self.sequence,
            "revision": self.revision,
            "digest": self.digest,
            "window": self.window.model_dump(mode="json"),
            "preview": self.preview,
            "segmented": self.segmented,
            "output": str(self.output),
            "published_path": self.published_path,
            "state": self.state,
            "current": self.current,
            "stale": self.stale,
            "stale_reason": self.stale_reason,
            "cancelled": self.cancelled,
            "error": self.error,
            "progress": self.progress,
            "superseded_by": self.superseded_by,
            "elapsed_ms": elapsed,
            "stats": self.stats,
        }


def _snapshot_project(project: Project) -> Project:
    return Project.model_validate(project.model_dump(mode="json"))


def _default_preview_renderer(
    project: Project,
    sequence: str,
    output: Path,
    *,
    root: Path,
    window: FrameRange | None,
    preview: bool,
    segmented: bool | None,
    cancelled,
    progress,
    stats: dict,
):
    from .media import render as media_render

    return media_render(
        project,
        sequence,
        output,
        root=root,
        window=window,
        preview=preview,
        segmented=segmented,
        cancelled=cancelled,
        progress=progress,
        stats=stats,
        overwrite=True,
    )


class PreviewService:
    """Thread-safe preview request controller with staleness and cancellation."""

    def __init__(self, root: Path | str, *, renderer=None):
        self.root = Path(root)
        self._renderer = renderer or _default_preview_renderer
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._requests: dict[str, PreviewRequest] = {}
        self._orders: list[str] = []
        self._events: list[dict] = []
        self._generation = 0
        self._current_id: str | None = None
        self._counter = 0
        self._closed = False

    def _validate_output(self, output: Path, overwrite: bool) -> None:
        if output.exists() and not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        if output.exists() and output.is_dir():
            raise IsADirectoryError(f"Output is a directory: {output}")
        if not output.parent.is_dir():
            raise ValueError(f"Output directory does not exist: {output.parent}")

    def _discard(self, request: PreviewRequest) -> None:
        if request.staged is not None:
            try:
                Path(request.staged).unlink(missing_ok=True)
            except OSError:
                pass

    def _supersede_active_locked(self, request_id: str) -> None:
        for other in self._requests.values():
            if other.state in ("queued", "running"):
                other.cancel_event.set()
                other.superseded_by = request_id
                other.stale = True
                other.current = False
                other.stale_reason = "superseded by newer request"
                self._events.append(
                    {
                        "event": "cancel_requested",
                        "request_id": other.id,
                        "reason": other.stale_reason,
                        "superseded_by": request_id,
                    }
                )

    def _demote_current_locked(self, digest: str) -> None:
        previous = (
            self._requests.get(self._current_id)
            if self._current_id is not None
            else None
        )
        if previous is not None and previous.current:
            if previous.digest != digest:
                previous.stale = True
                previous.stale_reason = "project content changed"
                self._events.append(
                    {
                        "event": "stale",
                        "request_id": previous.id,
                        "reason": previous.stale_reason,
                    }
                )
            previous.current = False

    def _complete_reused_locked(
        self,
        *,
        key: str,
        digest: str,
        snapshot: Project,
        sequence: str,
        window: FrameRange,
        preview: bool,
        segmented: bool | None,
        output: Path,
        overwrite: bool,
        source_request: PreviewRequest,
        cancel_previous: bool,
    ) -> dict:
        self._counter += 1
        new_id = f"preview-{self._counter:04d}"
        if cancel_previous:
            self._supersede_active_locked(new_id)
        self._generation += 1
        generation = self._generation
        self._demote_current_locked(digest)
        reused = PreviewRequest(
            new_id,
            key,
            generation,
            snapshot,
            sequence,
            snapshot.revision,
            digest,
            window,
            bool(preview),
            segmented,
            self.root,
            output,
            None,
            overwrite,
        )
        reused.state = "done"
        reused.current = True
        reused.stale = False
        reused.stale_reason = None
        reused.published_path = str(output)
        reused.cancelled = False
        reused.reused = True
        reused.finished = time.perf_counter()
        reused.started = reused.finished
        self._requests[new_id] = reused
        self._orders.append(new_id)
        self._current_id = new_id
        self._events.append(
            {
                "event": "reused",
                "request_id": new_id,
                "source_request": source_request.id,
                "output": str(output),
                "key": key,
            }
        )
        self._events.append(
            {
                "event": "done",
                "request_id": new_id,
                "output": str(output),
                "key": key,
            }
        )
        self._condition.notify_all()
        return {
            **reused.summary(),
            "reused": True,
            "source_request": source_request.id,
        }

    def submit(
        self,
        project: Project,
        sequence: str,
        window: FrameRange | None = None,
        output: Path | str | None = None,
        *,
        preview: bool = True,
        segmented: bool | None = None,
        overwrite: bool = False,
        cancel_previous: bool = True,
    ) -> dict:
        if output is None:
            raise ValueError("PreviewService requires an output path")
        snapshot = _snapshot_project(project)
        seq = snapshot.sequence(sequence)
        if not seq.duration_frames:
            raise ValueError("Cannot plan an empty sequence")
        win = _resolve_window(seq, window)
        out = Path(output).resolve()
        digest = project_digest(snapshot)
        key = _sha(
            {
                "engine_version": ENGINE_VERSION,
                "digest": digest,
                "sequence": seq.id,
                "window": [win.start, win.end],
                "preview": bool(preview),
                "segmented": segmented,
            }
        )
        with self._condition:
            if self._closed:
                raise ValueError("PreviewService is closed")
            for request in list(self._requests.values()):
                if request.key != key:
                    continue
                if (
                    request.state in ("queued", "running")
                    and request.output == out
                ):
                    return {
                        **request.summary(),
                        "reused": True,
                        "source_request": request.id,
                    }
                if (
                    request.state == "done"
                    and request.published_path
                    and Path(request.published_path).is_file()
                ):
                    source = Path(request.published_path)
                    if source.resolve() == out and request.revision == snapshot.revision:
                        return {
                            **request.summary(),
                            "reused": True,
                            "source_request": request.id,
                        }
                    if source.resolve() != out:
                        self._validate_output(out, overwrite)
                        temp = out.with_name(
                            f".{out.name}.{uuid.uuid4().hex}.reuse"
                        )
                        try:
                            shutil.copyfile(source, temp)
                            os.replace(temp, out)
                        except BaseException:
                            temp.unlink(missing_ok=True)
                            raise
                    return self._complete_reused_locked(
                        key=key,
                        digest=digest,
                        snapshot=snapshot,
                        sequence=seq.id,
                        window=win,
                        preview=bool(preview),
                        segmented=segmented,
                        output=out,
                        overwrite=overwrite,
                        source_request=request,
                        cancel_previous=cancel_previous,
                    )
            self._validate_output(out, overwrite)
            self._counter += 1
            request_id = f"preview-{self._counter:04d}"
            self._generation += 1
            generation = self._generation
            staged = out.with_name(f".{out.name}.{request_id}.part{out.suffix or '.mp4'}")
            request = PreviewRequest(
                request_id,
                key,
                generation,
                snapshot,
                seq.id,
                snapshot.revision,
                digest,
                win,
                bool(preview),
                segmented,
                self.root,
                out,
                staged,
                overwrite,
            )
            if cancel_previous:
                self._supersede_active_locked(request_id)
            self._demote_current_locked(digest)
            self._requests[request_id] = request
            self._orders.append(request_id)
            self._events.append(
                {
                    "event": "submitted",
                    "request_id": request_id,
                    "key": key,
                    "digest": digest,
                }
            )
            thread = threading.Thread(
                target=self._run,
                args=(request,),
                daemon=True,
                name=f"preview-{request_id}",
            )
            thread.start()
            return {**request.summary(), "reused": False}

    def _run(self, request: PreviewRequest) -> None:
        with self._condition:
            if self._closed or request.cancel_event.is_set():
                self._discard(request)
                request.state = "cancelled"
                request.cancelled = True
                request.stale = True
                request.current = False
                request.stale_reason = (
                    request.stale_reason or "cancelled before starting"
                )
                request.finished = time.perf_counter()
                self._events.append(
                    {
                        "event": "cancelled",
                        "request_id": request.id,
                        "reason": request.stale_reason,
                    }
                )
                self._condition.notify_all()
                return
            request.state = "running"
            request.started = time.perf_counter()
            self._events.append(
                {"event": "started", "request_id": request.id}
            )
            self._condition.notify_all()

        stats: dict = {}
        let_progress = True

        def progress(info: dict) -> None:
            nonlocal let_progress
            if not let_progress:
                return
            with self._condition:
                request.progress = dict(info)

        staging = request.staged
        assert staging is not None
        try:
            self._renderer(
                request.project,
                request.sequence,
                staging,
                root=request.root,
                window=request.window,
                preview=request.preview,
                segmented=request.segmented,
                cancelled=request.cancel_event,
                progress=progress,
                stats=stats,
            )
        except InterruptedError:
            with self._condition:
                self._discard(request)
                request.state = "cancelled"
                request.cancelled = True
                request.stale = True
                request.current = False
                request.stale_reason = (
                    request.stale_reason or "render cancelled"
                )
                request.finished = time.perf_counter()
                self._events.append(
                    {
                        "event": "cancelled",
                        "request_id": request.id,
                        "reason": request.stale_reason,
                    }
                )
                self._condition.notify_all()
            return
        except BaseException as exc:
            with self._condition:
                self._discard(request)
                request.state = "failed"
                request.error = f"{type(exc).__name__}: {exc}"
                request.finished = time.perf_counter()
                self._events.append(
                    {
                        "event": "failed",
                        "request_id": request.id,
                        "error": request.error,
                    }
                )
                self._condition.notify_all()
            return

        with self._condition:
            request.stats = stats
            if request.generation != self._generation or request.cancel_event.is_set():
                self._discard(request)
                request.state = "cancelled"
                request.cancelled = True
                request.stale = True
                request.current = False
                request.stale_reason = (
                    request.stale_reason or "superseded by newer request"
                )
                request.finished = time.perf_counter()
                self._events.append(
                    {
                        "event": "discarded",
                        "request_id": request.id,
                        "reason": request.stale_reason,
                    }
                )
                self._condition.notify_all()
                return
            if not staging.is_file():
                self._discard(request)
                request.state = "failed"
                request.error = "Renderer did not produce an output file"
                request.finished = time.perf_counter()
                self._events.append(
                    {
                        "event": "failed",
                        "request_id": request.id,
                        "error": request.error,
                    }
                )
                self._condition.notify_all()
                return
            try:
                if request.output.exists() and not request.overwrite:
                    raise FileExistsError(
                        f"Output already exists: {request.output}"
                    )
                if request.overwrite:
                    os.replace(staging, request.output)
                else:
                    try:
                        os.link(staging, request.output)
                    except FileExistsError:
                        raise
                    staging.unlink(missing_ok=True)
            except OSError as exc:
                self._discard(request)
                request.state = "failed"
                request.error = f"{type(exc).__name__}: {exc}"
                request.finished = time.perf_counter()
                self._events.append(
                    {
                        "event": "failed",
                        "request_id": request.id,
                        "error": request.error,
                    }
                )
                self._condition.notify_all()
                return
            previous = (
                self._requests.get(self._current_id)
                if self._current_id is not None
                else None
            )
            if previous is not None and previous is not request:
                previous.current = False
            request.state = "done"
            request.current = True
            request.stale = False
            request.stale_reason = None
            request.published_path = str(request.output)
            request.staged = None
            request.finished = time.perf_counter()
            self._current_id = request.id
            self._events.append(
                {
                    "event": "done",
                    "request_id": request.id,
                    "output": request.published_path,
                    "key": request.key,
                }
            )
            self._condition.notify_all()

    def status(self, request_id: str) -> dict:
        with self._condition:
            request = self._requests.get(request_id)
            if request is None:
                raise KeyError(request_id)
            return request.summary()

    def wait(self, request_id: str, timeout: float | None = None) -> dict:
        with self._condition:
            request = self._requests.get(request_id)
            if request is None:
                raise KeyError(request_id)
            self._condition.wait_for(
                lambda: request.state in ("done", "failed", "cancelled")
                or self._closed,
                timeout=timeout,
            )
            return request.summary()

    def cancel(self, request_id: str) -> dict:
        with self._condition:
            request = self._requests.get(request_id)
            if request is None:
                raise KeyError(request_id)
            if request.state in ("queued", "running"):
                request.cancel_event.set()
                request.stale = True
                request.current = False
                request.stale_reason = (
                    request.stale_reason or "cancelled by request"
                )
                self._events.append(
                    {
                        "event": "cancel_requested",
                        "request_id": request.id,
                        "reason": request.stale_reason,
                    }
                )
                self._condition.notify_all()
            return request.summary()

    def cancel_obsolete(self, latest_project: Project) -> list[dict]:
        digest = project_digest(latest_project)
        affected: list[str] = []
        with self._condition:
            for request in self._requests.values():
                if request.digest == digest:
                    continue
                if request.state in ("queued", "running"):
                    request.cancel_event.set()
                    request.stale = True
                    request.current = False
                    request.stale_reason = "project content changed"
                    affected.append(request.id)
                    self._events.append(
                        {
                            "event": "cancel_requested",
                            "request_id": request.id,
                            "reason": request.stale_reason,
                        }
                    )
                elif request.state == "done" and not request.stale:
                    request.stale = True
                    request.current = False
                    request.stale_reason = "project content changed"
                    affected.append(request.id)
                    self._events.append(
                        {
                            "event": "stale",
                            "request_id": request.id,
                            "reason": request.stale_reason,
                        }
                    )
                    if self._current_id == request.id:
                        self._current_id = None
            self._condition.notify_all()
            return [self._requests[item].summary() for item in affected]

    def current(
        self,
        latest_project: Project | None = None,
        *,
        sequence: str | None = None,
        window: FrameRange | None = None,
    ) -> dict:
        with self._condition:
            request = (
                self._requests.get(self._current_id)
                if self._current_id is not None
                else None
            )
            if latest_project is not None:
                digest = project_digest(latest_project)
                if request is not None and request.digest != digest:
                    request.stale = True
                    request.current = False
                    request.stale_reason = "project content changed"
                    self._events.append(
                        {
                            "event": "stale",
                            "request_id": request.id,
                            "reason": request.stale_reason,
                        }
                    )
                    self._current_id = None
                    return {
                        "current": None,
                        "stale": True,
                        "stale_reason": request.stale_reason,
                        "last": request.summary(),
                        "latest_digest": digest,
                    }
                if request is None:
                    return {
                        "current": None,
                        "stale": True,
                        "stale_reason": "no published preview",
                        "last": None,
                        "latest_digest": digest,
                    }
                return {
                    "current": request.summary(),
                    "stale": False,
                    "stale_reason": None,
                    "last": request.summary(),
                    "latest_digest": digest,
                    "latest_revision": latest_project.revision,
                    "revision_matches": request.revision
                    == latest_project.revision,
                }
            if request is None:
                return {
                    "current": None,
                    "stale": False,
                    "stale_reason": None,
                    "last": None,
                }
            return {
                "current": request.summary(),
                "stale": False,
                "stale_reason": None,
                "last": request.summary(),
            }

    def requests(self) -> list[dict]:
        with self._condition:
            return [self._requests[key].summary() for key in self._orders]

    def events(self) -> list[dict]:
        with self._condition:
            return [dict(event) for event in self._events]

    def close(self) -> None:
        with self._condition:
            self._closed = True
            for request in self._requests.values():
                if request.state in ("queued", "running"):
                    request.cancel_event.set()
            self._condition.notify_all()
