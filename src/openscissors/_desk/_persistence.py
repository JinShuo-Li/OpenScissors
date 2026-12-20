"""Atomic JSON persistence and request-validation helpers for the review desk."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from .. import edit
from .._common import reject_json_constant as _reject_constant
from ..live import (
    LiveError,
    _copy,
)
from ..timing import FrameRange
from ._constants import (
    DESK_ANNOTATIONS_FORMAT,
    DESK_HANDOFFS_FORMAT,
    DESK_REFERENCE_FORMAT,
    IDENTIFIER,
    MAX_COMMENT,
)


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (
        json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    ).encode("utf8")
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def _read_json_file(path: Path):
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf8")
        return json.loads(text, parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Unreadable desk store {path.name}: {exc}") from exc


def _digest_of_project(project) -> str:
    return hashlib.sha256(project.model_dump_json().encode()).hexdigest()


def desk_paths(root: Path | str) -> tuple[Path, Path]:
    """Return the durable annotation and handoff store paths for a project."""
    base = Path(root).resolve() / ".osc" / "desk"
    return base / "annotations.json", base / "handoffs.json"


def _load_records(path: Path, format_name: str, key: str) -> list[dict]:
    data = _read_json_file(path)
    if data is None:
        return []
    if (
        not isinstance(data, dict)
        or data.get("format") != format_name
        or not isinstance(data.get(key), list)
    ):
        raise ValueError(f"Invalid desk store format in {path.name}")
    records = data[key]
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise ValueError(f"Invalid record in {path.name}")
    return records


def load_annotations(root: Path | str) -> list[dict]:
    """Load persisted desk annotations without starting a server."""
    annotations_path, _ = desk_paths(root)
    return _copy(_load_records(annotations_path, DESK_ANNOTATIONS_FORMAT, "annotations"))


def load_handoffs(root: Path | str) -> list[dict]:
    """Load persisted handoff records without starting a server."""
    _, handoffs_path = desk_paths(root)
    return _copy(_load_records(handoffs_path, DESK_HANDOFFS_FORMAT, "handoffs"))


def compact_reference(annotation: dict) -> dict:
    """Build the compact reviewer-to-agent reference from an annotation."""
    geometry = annotation["geometry"]
    geo = {
        "normalized": _copy(geometry["normalized"]),
        "pixel": _copy(geometry["pixel"]),
        "canvas": _copy(geometry["canvas"]),
    }
    if geometry.get("proxy"):
        geo["proxy"] = _copy(geometry["proxy"])
    reference = {
        "format": DESK_REFERENCE_FORMAT,
        "id": annotation["id"],
        "sequence": annotation["sequence"],
        "frame": annotation["frame"],
        "span": _copy(annotation["span"]),
        "timecode": annotation["timecode"],
        "revision": annotation["revision"],
        "comment": annotation["comment"],
        "object": _copy(annotation["object"]),
        "geometry": geo,
    }
    if annotation.get("source") is not None:
        reference["source"] = _copy(annotation["source"])
    if annotation.get("source_time") is not None:
        reference["source_time"] = _copy(annotation["source_time"])
    if annotation.get("transform") is not None:
        reference["transform"] = _copy(annotation["transform"])
    return reference


def _require_mapping(value, label: str) -> dict:
    if not isinstance(value, dict):
        raise LiveError(400, "invalid_request", f"{label} must be a JSON object")
    return value


def _unknown_fields(data: dict, allowed: set[str], label: str = "request") -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise LiveError(
            400, "invalid_request", f"Unknown {label} field(s): " + ", ".join(unknown)
        )


def _parse_client_id(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise LiveError(
            400,
            "invalid_request",
            "client_id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}",
        )
    return value


def _parse_comment(value) -> str:
    if not isinstance(value, str):
        raise LiveError(400, "invalid_annotation", "comment must be a string")
    if not value.strip():
        raise LiveError(400, "invalid_annotation", "comment must not be empty")
    if len(value) > MAX_COMMENT:
        raise LiveError(
            400,
            "invalid_annotation",
            f"comment must be at most {MAX_COMMENT} characters",
        )
    return value


def _metadata_only_operation(op) -> bool:
    ignored = (
        edit.Mark,
        edit.Select,
        edit.Protect,
        edit.Lock,
        edit.Register,
        edit.UpdateAsset,
        edit.CreateSequence,
        edit.AddTrack,
        edit.ObservationEdit,
        edit.AnalysisEdit,
    )
    return isinstance(op, ignored)


def _find_clip_in_sequence(seq, track_id: str | None, clip_id: str):
    for track in seq.tracks:
        if track_id is not None and track.id != track_id:
            continue
        for clip in track.clips:
            if clip.id == clip_id:
                return track, clip
    return None


def _operation_spans(seq, ops) -> tuple[list[FrameRange], bool]:
    """Return affected candidate spans and whether the whole sequence changed."""
    spans: list[FrameRange] = []
    full = False
    for op in ops:
        if _metadata_only_operation(op):
            continue
        if isinstance(op, edit.Trim):
            spans.append(op.span)
            pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
            if pair is not None:
                spans.append(pair[1].span)
        elif isinstance(op, edit.Move):
            pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
            if pair is None:
                full = True
            else:
                clip = pair[1]
                spans.append(clip.span)
                spans.append(
                    FrameRange(start=op.at, end=op.at + clip.span.length)
                )
        elif isinstance(op, (edit.Visual, edit.Enable)):
            pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
            if pair is None:
                full = True
            else:
                spans.append(pair[1].span)
        elif isinstance(op, edit.Mixdown):
            if op.clip_id and op.track:
                pair = _find_clip_in_sequence(seq, op.track, op.clip_id)
                if pair is None:
                    full = True
                else:
                    spans.append(pair[1].span)
            else:
                full = True
        elif isinstance(op, edit.Captions):
            cue_spans = [cue.span for cue in op.cues]
            if cue_spans:
                spans.extend(cue_spans)
            else:
                full = True
        else:
            full = True
    return spans, full

