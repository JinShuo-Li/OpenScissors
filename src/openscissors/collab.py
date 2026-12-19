"""Local multi-client timeline collaboration built on the Store revision model.

This is a single-host session protocol, not a distributed CRDT. A broker
serializes optimistic operation batches against Store revisions, records a
durable append-only event log, coordinates advisory per-track locks and
undo/redo ownership, and exposes explicit conflict rebase/propose/reapply and
branch merge options.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Literal
from uuid import uuid4

from filelock import FileLock
from pydantic import Field, model_validator

from .edit import Batch
from .edit import apply as apply_edit
from .model import Project
from .store import HISTORY_LIMIT, Document, Store
from .store import ConflictError as StoreConflictError
from .timing import FrameRange, Record


class CollabError(ValueError):
    """Base error with a stable protocol code and optional details."""

    code = "collab_error"

    def __init__(self, message: str, *, details: dict | None = None, conflict=None):
        super().__init__(message)
        self.details = details or {}
        self.conflict = conflict

    def payload(self) -> dict:
        data = {"code": self.code, "message": str(self)}
        if self.details:
            data["details"] = self.details
        return data


class ClientError(CollabError):
    code = "client_error"


class InvalidRequestError(CollabError):
    code = "invalid_request"


class RevisionConflictError(CollabError):
    code = "revision_conflict"


class LockConflictError(CollabError):
    code = "lock_conflict"


class OwnershipConflictError(CollabError):
    code = "ownership_conflict"


class OperationRejectedError(CollabError):
    code = "operation_rejected"


class ResolutionError(CollabError):
    code = "resolution_error"


class SessionClosedError(CollabError):
    code = "session_closed"


class SelectionState(Record):
    """Ephemeral shared selection state for one client."""

    sequence: str = "main"
    tracks: tuple[str, ...] = ()
    clips: tuple[str, ...] = ()
    range: FrameRange | None = None

    @model_validator(mode="after")
    def _unique(self):
        if len(set(self.tracks)) != len(self.tracks):
            raise ValueError("Selection tracks must be unique")
        if len(set(self.clips)) != len(self.clips):
            raise ValueError("Selection clips must be unique")
        return self


class TransportState(Record):
    """Ephemeral shared transport and playhead state."""

    frame: int = Field(default=0, ge=0)
    playing: bool = False
    loop: bool = True
    rate: float = Field(default=1.0, gt=0.0, le=16.0)
    range: FrameRange | None = None


class ClientPresence(Record):
    client_id: str = Field(min_length=1)
    user: str = ""
    selection: SelectionState = SelectionState()
    transport: TransportState = TransportState()
    updated_seq: int = 0


class TrackLock(Record):
    id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    user: str = ""
    sequence: str = "main"
    track: str = Field(min_length=1)
    span: FrameRange | None = None
    label: str = ""
    protected_ids: tuple[str, ...] = ()


def _canonical_json(data) -> str:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _copy(data):
    return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))


def _project_digest(project: Project) -> str:
    import hashlib

    return hashlib.sha256(project.model_dump_json().encode()).hexdigest()


def _snapshot_index(project: Project):
    tracks = {}
    clips = {}
    sequences = {}
    for seq in project.sequences:
        sequences[seq.id] = seq.model_dump(mode="json", exclude={"tracks"})
        for track in seq.tracks:
            tracks[(seq.id, track.id)] = track.model_dump(
                mode="json", exclude={"clips"}
            )
            for clip in track.clips:
                clips[(seq.id, track.id, clip.id)] = clip.model_dump(mode="json")
    return sequences, tracks, clips


def project_diff_resources(
    before: Project | None, after: Project
) -> tuple[list[str], list[str], list[str]]:
    """Return changed track IDs, clip IDs and resource keys between snapshots."""
    track_ids: set[str] = set()
    clip_ids: set[str] = set()
    resources: set[str] = set()
    after_seq, after_tracks, after_clips = _snapshot_index(after)
    if before is None:
        for seq_id in after_seq:
            resources.add(f"sequence:{seq_id}")
        for (_seq_id, track_id), _ in after_tracks.items():
            track_ids.add(track_id)
            resources.add(f"track:{track_id}")
        for (_seq_id, track_id, clip_id), _ in after_clips.items():
            track_ids.add(track_id)
            clip_ids.add(clip_id)
            resources.add(f"clip:{clip_id}")
        for asset in after.assets:
            resources.add(f"asset:{asset.id}")
        if after.observations:
            resources.add("observations")
        if after.components:
            resources.add("components")
        if after.sequences:
            resources.add("project")
        return sorted(track_ids), sorted(clip_ids), sorted(resources)
    before_seq, before_tracks, before_clips = _snapshot_index(before)
    for key in set(before_tracks) | set(after_tracks):
        seq_id, track_id = key
        if before_tracks.get(key) != after_tracks.get(key):
            track_ids.add(track_id)
            resources.add(f"track:{track_id}")
    for key in set(before_clips) | set(after_clips):
        seq_id, track_id, clip_id = key
        if before_clips.get(key) != after_clips.get(key):
            track_ids.add(track_id)
            clip_ids.add(clip_id)
            resources.add(f"track:{track_id}")
            resources.add(f"clip:{clip_id}")
    for key in set(before_seq) | set(after_seq):
        seq_id = key
        if before_seq.get(key) != after_seq.get(key):
            resources.add(f"sequence:{seq_id}")
    before_assets = {a.id: a.model_dump(mode="json") for a in before.assets}
    after_assets = {a.id: a.model_dump(mode="json") for a in after.assets}
    for key in set(before_assets) | set(after_assets):
        if before_assets.get(key) != after_assets.get(key):
            resources.add(f"asset:{key}")
    if [o.model_dump(mode="json") for o in before.observations] != [
        o.model_dump(mode="json") for o in after.observations
    ]:
        resources.add("observations")
    if [c.model_dump(mode="json") for c in before.components] != [
        c.model_dump(mode="json") for c in after.components
    ]:
        resources.add("components")
    return sorted(track_ids), sorted(clip_ids), sorted(resources)


def _find_clip(project: Project | None, sequence: str, track_id: str, clip_id: str):
    if project is None:
        return None
    try:
        seq = project.sequence(sequence)
    except ValueError:
        return None
    for track in seq.tracks:
        if track.id != track_id:
            continue
        for clip in track.clips:
            if clip.id == clip_id:
                return clip
    return None


_CLIP_OPS = {
    "move",
    "trim",
    "split",
    "join",
    "replace",
    "remove",
    "bind",
    "picture",
    "transition",
    "enable",
    "slip",
    "roll",
    "slide",
    "retime",
    "retime_segments",
}


def operation_effects(project: Project, operations) -> dict:
    """Conservatively describe tracks, spans, clips and resources an edit touches."""
    tracks: set[str] = set()
    clips: set[str] = set()
    spans: list[tuple[str, str, FrameRange | None]] = []
    resources: set[str] = set()

    def add_span(sequence: str, track: str, span: FrameRange | None) -> None:
        tracks.add(track)
        resources.add(f"track:{track}")
        spans.append((sequence, track, span))

    for op in operations:
        kind = getattr(op, "op", "")
        if kind in _CLIP_OPS:
            sequence = getattr(op, "sequence", "main")
            track_id = getattr(op, "track", "")
            clip_id = getattr(op, "clip_id", "")
            tracks.add(track_id)
            clips.add(clip_id)
            resources.add(f"track:{track_id}")
            resources.add(f"clip:{clip_id}")
            clip = _find_clip(project, sequence, track_id, clip_id)
            span = clip.span if clip is not None else None
            spans.append((sequence, track_id, span))
            if kind == "move" and clip is not None:
                at = getattr(op, "at", clip.span.start)
                spans.append(
                    (
                        sequence,
                        track_id,
                        FrameRange(start=at, end=at + clip.span.length),
                    )
                )
            elif kind == "trim":
                spans.append((sequence, track_id, op.span))
            elif kind == "retime":
                if clip is not None and getattr(op, "duration", None):
                    start = clip.span.start
                    spans.append(
                        (
                            sequence,
                            track_id,
                            FrameRange(start=start, end=start + op.duration),
                        )
                    )
                if getattr(op, "ripple", False):
                    spans.append((sequence, track_id, None))
            elif kind == "remove" and getattr(op, "ripple", False):
                spans.append((sequence, track_id, None))
            elif kind in ("roll", "slide"):
                spans.append((sequence, track_id, None))
            elif kind == "retime_segments":
                for other_id in getattr(op, "replace", ()):
                    clips.add(other_id)
                    resources.add(f"clip:{other_id}")
                    other = _find_clip(project, sequence, track_id, other_id)
                    if other is not None:
                        spans.append((sequence, track_id, other.span))
                for segment in getattr(op, "segments", ()):
                    clips.add(segment.id)
                    resources.add(f"clip:{segment.id}")
                    spans.append((sequence, track_id, segment.span))
            elif kind == "split":
                clip_obj = getattr(op, "clip_id", None)
                if clip_obj is not None:
                    clips.add(getattr(op, "right_id", clip_obj))
                    resources.add(f"clip:{getattr(op, 'right_id', clip_obj)}")
        elif kind in ("insert", "overwrite", "lift", "extract"):
            sequence = getattr(op, "sequence", "main")
            track_id = getattr(op, "track", "")
            span = (
                op.clip.span if kind in ("insert", "overwrite") else op.span
            )
            if kind in ("insert", "overwrite"):
                clips.add(op.clip.id)
                resources.add(f"clip:{op.clip.id}")
            add_span(sequence, track_id, span)
        elif kind == "place":
            sequence = getattr(op, "sequence", "main")
            add_span(sequence, op.track, op.clip.span)
            clips.add(op.clip.id)
            resources.add(f"clip:{op.clip.id}")
        elif kind in ("track", "lock"):
            sequence = getattr(op, "sequence", "main")
            add_span(sequence, op.track, None)
        elif kind == "range":
            sequence = getattr(op, "sequence", "main")
            selected = list(op.tracks)
            if not selected:
                try:
                    selected = [t.id for t in project.sequence(sequence).tracks]
                except ValueError:
                    selected = []
            for track_id in selected:
                for span in op.spans:
                    add_span(sequence, track_id, span)
        elif kind == "component":
            selection = op.selection
            sequence = selection.sequence
            try:
                seq = project.sequence(sequence)
            except ValueError:
                seq = None
            target_tracks = list(selection.tracks)
            if not target_tracks and seq is not None:
                by_clip = {
                    clip.id: track.id for track in seq.tracks for clip in track.clips
                }
                for clip_id in selection.clips:
                    if clip_id in by_clip and by_clip[clip_id] not in target_tracks:
                        target_tracks.append(by_clip[clip_id])
            if not target_tracks and seq is not None:
                target_tracks = [track.id for track in seq.tracks]
            for track_id in target_tracks:
                add_span(sequence, track_id, selection.range)
            for clip_id in selection.clips:
                clips.add(clip_id)
                resources.add(f"clip:{clip_id}")
            for asset_id in selection.assets:
                resources.add(f"asset:{asset_id}")
            for observation in selection.observations:
                resources.add(f"observation:{observation}")
            resources.add("components")
        elif kind in ("register", "update_asset"):
            resources.add(f"asset:{op.asset.id}")
        elif kind == "observation":
            resources.add(f"observation:{op.observation.id}")
            resources.add("observations")
        elif kind == "analysis":
            resources.add(f"asset:{op.asset}")
            resources.add("observations")
        elif kind == "mix":
            sequence = getattr(op, "sequence", "main")
            if op.track:
                tracks.add(op.track)
                resources.add(f"track:{op.track}")
                if op.clip_id:
                    clips.add(op.clip_id)
                    resources.add(f"clip:{op.clip_id}")
                    clip = _find_clip(project, sequence, op.track, op.clip_id)
                    spans.append(
                        (sequence, op.track, clip.span if clip else None)
                    )
                else:
                    spans.append((sequence, op.track, None))
            else:
                resources.add("master")
        elif kind in (
            "captions",
            "background",
            "mark",
            "select",
            "protect",
            "group_transition",
        ):
            sequence = getattr(op, "sequence", "main")
            resources.add(f"sequence:{sequence}")
            if kind == "protect":
                resources.add(f"protected:{op.protection.id}")
        elif kind == "sequence":
            resources.add(f"sequence:{op.value.id}")
        else:
            resources.add("project")
    for track_id in tracks:
        resources.add(f"track:{track_id}")
    for clip_id in clips:
        resources.add(f"clip:{clip_id}")
    return {
        "tracks": sorted(tracks),
        "clips": sorted(clips),
        "spans": spans,
        "resources": sorted(resources),
    }


def _spans_for(effect: dict, sequence: str, track_id: str):
    selected = [
        span
        for seq, track, span in effect["spans"]
        if seq == sequence and track == track_id
    ]
    if not selected:
        selected = [None]
    return selected


def _spans_intersect(
    left: FrameRange | None, right: FrameRange | None
) -> bool:
    if left is None or right is None:
        return True
    return left.intersect(right) is not None


def _validate_frame_range(value) -> FrameRange | None:
    if value is None:
        return None
    if isinstance(value, FrameRange):
        return value
    return FrameRange.model_validate(value)


def _protected_ids_for(project: Project, sequence: str, track: str, span):
    try:
        seq = project.sequence(sequence)
    except ValueError:
        return []
    return sorted(
        protection.id
        for protection in seq.protected
        if (not protection.tracks or track in protection.tracks)
        and (span is None or protection.span.intersect(span) is not None)
    )


class CollabSession:
    """Serialized local collaboration state around one Store file."""

    PROTOCOL = "openscissors.collab/1"
    EVENT_FORMAT = "openscissors.collab.event/1"
    SNAPSHOT_FORMAT = "openscissors.collab.snapshot/1"
    HISTORY_LIMIT = 32

    def __init__(
        self,
        store: Store,
        *,
        session_id: str | None = None,
        log_path: Path | str | None = None,
        root: Path | str | None = None,
    ):
        self.store = store
        self.root = Path(root or store.path.parent).resolve()
        self._lock = threading.RLock()
        self._subscribers: list = []
        if session_id is not None and (
            not isinstance(session_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", session_id)
        ):
            raise ValueError("Invalid collaboration session_id")
        if log_path is None:
            sid = session_id or uuid4().hex
            self.log_path = (
                self.root / ".osc" / "collab" / f"{sid}.jsonl"
            ).resolve()
            self.session_id = sid
        else:
            candidate = Path(log_path)
            if not candidate.is_absolute():
                candidate = self.root / candidate
            self.log_path = candidate.resolve()
            self.session_id = session_id or ""
        self._reset_state()
        if self.log_path.exists():
            self._load_log(session_id)
            current = self.store.load()
            replayed = self._replayed_revision
            if replayed is None or current.revision == replayed:
                self._last_project = current
                self._observed_revision = current.revision
            else:
                self._last_project = None
                self._observed_revision = replayed
                with self._lock:
                    self._sync_external()
        else:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.session_id:
                self.session_id = uuid4().hex
            document = self.store.document()
            self._last_project = document.current
            self._observed_revision = document.current.revision
            self._emit(
                "session_opened",
                protocol=self.PROTOCOL,
                base_revision=document.current.revision,
                undo_depth=len(document.undo),
                redo_depth=len(document.redo),
            )

    def _reset_state(self):
        self._seq = 0
        self._events: list[dict] = []
        self._clients: dict[str, dict] = {}
        self._presence: dict[str, dict] = {}
        self._locks: dict[str, dict] = {}
        self._conflicts: dict[str, dict] = {}
        self._branches: dict[str, dict] = {}
        self._undo_owners: list[dict | None] = []
        self._redo_owners: list[dict | None] = []
        self._revision_events: dict[int, dict] = {}
        self._lock_counter = 0
        self._conflict_counter = 0
        self._seen_clients: set[str] = set()
        self._closed = False
        self._replayed_revision: int | None = None
        self._last_project: Project | None = None
        self._observed_revision = 0

    def _load_log(self, provided_session_id: str | None):
        raw_events = []
        with self.log_path.open("r", encoding="utf8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                event = json.loads(line)
                if not isinstance(event, dict) or not isinstance(event.get("seq"), int):
                    raise ValueError("Invalid collaboration event log")
                raw_events.append(event)
        if not raw_events or raw_events[0].get("kind") != "session_opened":
            raise ValueError("Collaboration log must start with session_opened")
        logged_id = raw_events[0].get("session_id")
        if not isinstance(logged_id, str) or not logged_id:
            raise ValueError("Collaboration log is missing a session_id")
        if provided_session_id is not None and provided_session_id != logged_id:
            raise ValueError(
                f"Log session_id {logged_id} does not match {provided_session_id}"
            )
        self.session_id = logged_id
        for index, event in enumerate(raw_events, 1):
            if event["seq"] != index:
                raise ValueError("Collaboration log sequence numbers are not contiguous")
            if event.get("session_id") != logged_id:
                raise ValueError("Collaboration event session_id mismatch")
            self._events.append(event)
            self._seq = index
            self._apply_event(event)

    def _apply_event(self, event: dict):
        kind = event.get("kind")
        if kind == "session_opened":
            self._replayed_revision = int(event.get("base_revision", 0))
            self._undo_owners = [None] * int(event.get("undo_depth", 0))
            self._redo_owners = [None] * int(event.get("redo_depth", 0))
        elif kind in ("client_joined", "client_rejoined"):
            client_id = event["client_id"]
            self._clients[client_id] = {
                "client_id": client_id,
                "user": event.get("user", ""),
                "metadata": _copy(event.get("metadata", {})),
                "joined_seq": event["seq"],
            }
            presence = _copy(event["presence"])
            presence["updated_seq"] = event["seq"]
            self._presence[client_id] = presence
            self._seen_clients.add(client_id)
        elif kind == "client_left":
            client_id = event["client_id"]
            self._clients.pop(client_id, None)
            self._presence.pop(client_id, None)
            for lock_id in event.get("released_locks", []):
                self._locks.pop(lock_id, None)
        elif kind == "presence_updated":
            presence = _copy(event["presence"])
            presence["updated_seq"] = event["seq"]
            client_id = event["client_id"]
            if client_id in self._clients:
                self._presence[client_id] = presence
        elif kind == "lock_acquired":
            lock = _copy(event["lock"])
            self._locks[lock["id"]] = lock
            match = re.fullmatch(r"lock-(\d+)", lock["id"])
            if match:
                self._lock_counter = max(self._lock_counter, int(match.group(1)))
        elif kind == "lock_released":
            for lock_id in event.get("lock_ids", []):
                self._locks.pop(lock_id, None)
        elif kind == "operation_applied":
            revision = event["revision"]
            self._replayed_revision = revision
            self._revision_events[revision] = {
                "event_seq": event["seq"],
                "client_id": event.get("client_id"),
                "user": event.get("user", ""),
                "source": event.get("source", "apply"),
                "operations": _copy(event.get("operations", [])),
                "tracks": list(event.get("tracks", [])),
                "clips": list(event.get("clips", [])),
                "resources": list(event.get("resources", [])),
                "conflict_id": event.get("conflict_id"),
                "branch": event.get("branch"),
            }
            owner = {
                "client_id": event.get("client_id"),
                "user": event.get("user", ""),
                "event_seq": event["seq"],
                "revision": revision,
            }
            self._undo_owners.append(owner)
            self._redo_owners = []
            self._align_owners(
                event.get("undo_depth"), event.get("redo_depth"), from_commit=True
            )
        elif kind == "operation_noop":
            pass
        elif kind == "operation_rejected":
            pass
        elif kind == "conflict_created":
            conflict = _copy(event["conflict"])
            self._conflicts[conflict["id"]] = conflict
            match = re.fullmatch(r"conflict-(\d+)", conflict["id"])
            if match:
                self._conflict_counter = max(
                    self._conflict_counter, int(match.group(1))
                )
        elif kind == "conflict_resolved":
            conflict = self._conflicts.get(event["conflict_id"])
            if conflict is not None:
                conflict["status"] = event["status"]
                conflict["resolved_seq"] = event["seq"]
                conflict["resolution"] = _copy(event.get("resolution"))
        elif kind == "undo_applied":
            revision = event["revision"]
            self._replayed_revision = revision
            self._revision_events[revision] = {
                "event_seq": event["seq"],
                "client_id": event.get("client_id"),
                "user": event.get("user", ""),
                "source": "undo",
                "operations": [],
                "tracks": list(event.get("tracks", [])),
                "clips": list(event.get("clips", [])),
                "resources": list(event.get("resources", [])),
            }
            popped = self._undo_owners.pop() if self._undo_owners else None
            owner = popped if popped is not None else event.get("owner")
            if popped is None and owner is None and event.get("owner") is not None:
                owner = event.get("owner")
            self._redo_owners.append(owner)
            self._align_owners(
                event.get("undo_depth"), event.get("redo_depth"), from_commit=False
            )
        elif kind == "redo_applied":
            revision = event["revision"]
            self._replayed_revision = revision
            self._revision_events[revision] = {
                "event_seq": event["seq"],
                "client_id": event.get("client_id"),
                "user": event.get("user", ""),
                "source": "redo",
                "operations": [],
                "tracks": list(event.get("tracks", [])),
                "clips": list(event.get("clips", [])),
                "resources": list(event.get("resources", [])),
            }
            popped = self._redo_owners.pop() if self._redo_owners else None
            owner = popped if popped is not None else event.get("owner")
            self._undo_owners.append(owner)
            self._align_owners(
                event.get("undo_depth"), event.get("redo_depth"), from_commit=False
            )
        elif kind == "external_change":
            revision = event["revision"]
            self._replayed_revision = revision
            self._revision_events[revision] = {
                "event_seq": event["seq"],
                "client_id": None,
                "user": "",
                "source": "external",
                "operations": [],
                "tracks": list(event.get("tracks", [])),
                "clips": list(event.get("clips", [])),
                "resources": list(event.get("resources", [])),
            }
            self._align_owners(
                event.get("undo_depth"), event.get("redo_depth"), from_commit=False
            )
        elif kind == "branch_created":
            name = event["name"]
            self._branches[name] = {
                "name": name,
                "base_revision": event.get("base_revision"),
                "revision": event.get("revision"),
                "operations": [],
                "resources": [],
                "client_id": event.get("client_id"),
                "user": event.get("user", ""),
                "created_seq": event["seq"],
            }
        elif kind == "branch_edited":
            branch = self._branches.setdefault(
                event["name"],
                {
                    "name": event["name"],
                    "base_revision": event.get("base_revision"),
                    "revision": event.get("previous_revision"),
                    "operations": [],
                    "resources": [],
                    "client_id": event.get("client_id"),
                    "user": event.get("user", ""),
                },
            )
            branch["revision"] = event.get("revision")
            branch["operations"] = [
                *branch.get("operations", []),
                *[_copy(op) for op in event.get("operations", [])],
            ]
            branch["resources"] = sorted(
                set(branch.get("resources", [])) | set(event.get("resources", []))
            )
        elif kind == "branch_deleted":
            self._branches.pop(event.get("name"), None)
        elif kind == "session_closed":
            self._closed = True

    def _align_owners(self, undo_depth, redo_depth, *, from_commit: bool):
        if undo_depth is not None:
            target = int(undo_depth)
            if from_commit:
                if len(self._undo_owners) > target:
                    while len(self._undo_owners) > target:
                        self._undo_owners.pop(0)
                elif len(self._undo_owners) < target:
                    while len(self._undo_owners) < target:
                        self._undo_owners.append(None)
            else:
                if len(self._undo_owners) > target:
                    while len(self._undo_owners) > target:
                        if target >= self.HISTORY_LIMIT:
                            self._undo_owners.pop(0)
                        else:
                            self._undo_owners.pop()
                elif len(self._undo_owners) < target:
                    while len(self._undo_owners) < target:
                        self._undo_owners.append(None)
        if redo_depth is not None:
            target = int(redo_depth)
            if target == 0:
                self._redo_owners = []
            elif len(self._redo_owners) > target:
                while len(self._redo_owners) > target:
                    self._redo_owners.pop(0)
            elif len(self._redo_owners) < target:
                while len(self._redo_owners) < target:
                    self._redo_owners.append(None)

    def _align_to_document(self, undo_depth: int, redo_depth: int):
        self._align_owners(undo_depth, redo_depth, from_commit=False)

    def _emit(self, kind: str, **fields) -> dict:
        seq = self._seq + 1
        event = {
            "seq": seq,
            "kind": kind,
            "session_id": self.session_id,
            "revision": fields.get(
                "revision",
                self._observed_revision,
            ),
            **fields,
        }
        event["format"] = self.EVENT_FORMAT
        line = _canonical_json(event) + "\n"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf8") as handle:
            handle.write(line)
            handle.flush()
            import os

            os.fsync(handle.fileno())
        self._seq = seq
        self._events.append(event)
        self._apply_event(event)
        for listener in list(self._subscribers):
            try:
                listener(_copy(event))
            except Exception:
                pass
        return event

    @property
    def event_seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def subscribe(self, listener):
        with self._lock:
            self._subscribers.append(listener)

        def unsubscribe():
            with self._lock:
                if listener in self._subscribers:
                    self._subscribers.remove(listener)

        return unsubscribe

    def _snapshot_unlocked(self) -> dict:
        project = self._last_project
        if project is None:
            project = self.store.load()
            self._last_project = project
        actual_branches = self.store.branches()
        branch_names = sorted(set(actual_branches) | set(self._branches))
        branches = []
        for name in branch_names:
            state = self._branches.get(name, {})
            branch_project = actual_branches.get(name)
            branches.append(
                {
                    "name": name,
                    "revision": branch_project.revision
                    if branch_project is not None
                    else state.get("revision"),
                    "base_revision": state.get("base_revision"),
                    "operations": _copy(state.get("operations", [])),
                    "resources": list(state.get("resources", [])),
                }
            )
        locks = []
        for lock in sorted(self._locks.values(), key=lambda item: item["id"]):
            entry = _copy(lock)
            entry["protected_ids"] = _protected_ids_for(
                project,
                entry.get("sequence", "main"),
                entry.get("track", ""),
                _validate_frame_range(entry.get("span")),
            )
            locks.append(entry)
        body = {
            "format": self.SNAPSHOT_FORMAT,
            "protocol": self.PROTOCOL,
            "session_id": self.session_id,
            "event_seq": self._seq,
            "closed": self._closed,
            "revision": project.revision,
            "project_digest": _project_digest(project),
            "project": project.model_dump(mode="json"),
            "clients": [
                _copy(self._clients[key]) for key in sorted(self._clients)
            ],
            "presence": [
                _copy(self._presence[key]) for key in sorted(self._presence)
            ],
            "locks": locks,
            "conflicts": [
                _copy(self._conflicts[key]) for key in sorted(self._conflicts)
            ],
            "branches": branches,
            "history": {
                "undo": _copy(self._undo_owners),
                "redo": _copy(self._redo_owners),
                "undo_depth": len(self._undo_owners),
                "redo_depth": len(self._redo_owners),
            },
            "revision_events": {
                str(revision): _copy(self._revision_events[revision])
                for revision in sorted(self._revision_events)
            },
        }
        body["snapshot_digest"] = __import__("hashlib").sha256(
            _canonical_json(body).encode()
        ).hexdigest()
        return body

    def snapshot(self) -> dict:
        with self._lock:
            self._sync_external()
            return self._snapshot_unlocked()

    def _require_open(self):
        if self._closed:
            raise SessionClosedError("Collaboration session is closed")

    def _require_client(self, client_id: str) -> dict:
        if not isinstance(client_id, str) or client_id not in self._clients:
            raise ClientError(
                f"Client is not joined in this session: {client_id!r}",
                details={"client_id": client_id},
            )
        return self._clients[client_id]

    def _sync_external(self):
        current = self.store.load()
        if current.revision == self._observed_revision:
            if self._last_project is None:
                self._last_project = current
            return
        previous_revision = self._observed_revision
        old = self._last_project
        if old is not None and old.revision != previous_revision:
            old = None
        document = self.store.document()
        tracks, clips, resources = project_diff_resources(old, current)
        self._last_project = current
        self._observed_revision = current.revision
        self._emit(
            "external_change",
            revision=current.revision,
            previous_revision=previous_revision,
            tracks=tracks,
            clips=clips,
            resources=resources,
            undo_depth=len(document.undo),
            redo_depth=len(document.redo),
        )

    def _normalize_client_presence(
        self,
        client_id: str,
        user: str,
        selection=None,
        transport=None,
    ) -> ClientPresence:
        if selection is None:
            selection_state = SelectionState()
        elif isinstance(selection, SelectionState):
            selection_state = selection
        else:
            selection_state = SelectionState.model_validate(selection)
        if transport is None:
            transport_state = TransportState()
        elif isinstance(transport, TransportState):
            transport_state = transport
        else:
            transport_state = TransportState.model_validate(transport)
        return ClientPresence(
            client_id=client_id,
            user=user,
            selection=selection_state,
            transport=transport_state,
        )

    def join(
        self,
        client_id: str,
        *,
        user: str = "",
        metadata: dict | None = None,
        selection=None,
        transport=None,
        after_seq: int | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            if not isinstance(client_id, str) or not client_id:
                raise InvalidRequestError("client_id must be a non-empty string")
            if client_id in self._clients:
                raise ClientError(
                    f"Client is already joined: {client_id}",
                    details={"client_id": client_id},
                )
            if metadata is not None and not isinstance(metadata, dict):
                raise InvalidRequestError("metadata must be a JSON object")
            try:
                clean_metadata = _copy(metadata or {})
            except (TypeError, ValueError) as exc:
                raise InvalidRequestError(f"metadata must be JSON: {exc}") from exc
            presence = self._normalize_client_presence(
                client_id, user, selection, transport
            )
            presence_doc = presence.model_dump(mode="json")
            presence_doc["updated_seq"] = self._seq + 1
            self._emit(
                "client_joined",
                client_id=client_id,
                user=user,
                metadata=clean_metadata,
                presence=presence_doc,
            )
            result = {
                "client_id": client_id,
                "user": user,
                "session_id": self.session_id,
                "protocol": self.PROTOCOL,
                "event_seq": self._seq,
                "snapshot": self._snapshot_unlocked(),
            }
            if after_seq is not None:
                result["events"] = self.events(after_seq=after_seq)
            return result

    def leave(self, client_id: str) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            self._require_client(client_id)
            released = sorted(
                lock_id
                for lock_id, lock in self._locks.items()
                if lock["client_id"] == client_id
            )
            self._emit(
                "client_left",
                client_id=client_id,
                released_locks=released,
            )
            return {
                "client_id": client_id,
                "released_locks": released,
                "event_seq": self._seq,
                "snapshot": self._snapshot_unlocked(),
            }

    def rejoin(
        self,
        client_id: str,
        *,
        user: str = "",
        selection=None,
        transport=None,
        after_seq: int | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            if not isinstance(client_id, str) or not client_id:
                raise InvalidRequestError("client_id must be a non-empty string")
            if client_id in self._clients:
                raise ClientError(
                    f"Client is already joined: {client_id}",
                    details={"client_id": client_id},
                )
            presence = self._normalize_client_presence(
                client_id, user, selection, transport
            )
            presence_doc = presence.model_dump(mode="json")
            presence_doc["updated_seq"] = self._seq + 1
            self._emit(
                "client_rejoined",
                client_id=client_id,
                user=user,
                metadata={},
                presence=presence_doc,
            )
            replay_from = 0 if after_seq is None else int(after_seq)
            return {
                "client_id": client_id,
                "user": user,
                "session_id": self.session_id,
                "protocol": self.PROTOCOL,
                "event_seq": self._seq,
                "replay_from": replay_from,
                "events": self.events(after_seq=replay_from),
                "snapshot": self._snapshot_unlocked(),
            }

    def update_presence(
        self,
        client_id: str,
        *,
        selection=None,
        transport=None,
        frame: int | None = None,
        playhead: int | None = None,
        playing: bool | None = None,
        loop: bool | None = None,
        rate: float | None = None,
        range=None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            current = self._presence[client_id]
            current_selection = selection
            if current_selection is None:
                selection_doc = _copy(current["selection"])
            elif isinstance(current_selection, SelectionState):
                selection_doc = current_selection.model_dump(mode="json")
            else:
                selection_doc = SelectionState.model_validate(
                    current_selection
                ).model_dump(mode="json")
            transport_doc = _copy(current["transport"])
            if transport is not None:
                if isinstance(transport, TransportState):
                    transport_doc = transport.model_dump(mode="json")
                elif isinstance(transport, dict):
                    transport_doc.update(transport)
                else:
                    raise InvalidRequestError(
                        "transport must be a TransportState or JSON object"
                    )
            if frame is not None and playhead is not None and frame != playhead:
                raise InvalidRequestError("frame and playhead disagree")
            effective_frame = frame if frame is not None else playhead
            if effective_frame is not None:
                transport_doc["frame"] = effective_frame
            if playing is not None:
                transport_doc["playing"] = playing
            if loop is not None:
                transport_doc["loop"] = loop
            if rate is not None:
                transport_doc["rate"] = rate
            if range is not None:
                transport_doc["range"] = (
                    range.model_dump(mode="json")
                    if isinstance(range, FrameRange)
                    else _validate_frame_range(range).model_dump(mode="json")
                )
            selection_state = SelectionState.model_validate(selection_doc)
            transport_state = TransportState.model_validate(transport_doc)
            presence = ClientPresence(
                client_id=client_id,
                user=client["user"],
                selection=selection_state,
                transport=transport_state,
            )
            presence_doc = presence.model_dump(mode="json")
            presence_doc["updated_seq"] = self._seq + 1
            self._emit("presence_updated", client_id=client_id, presence=presence_doc)
            return {
                "client_id": client_id,
                "presence": _copy(self._presence[client_id]),
                "event_seq": self._seq,
            }

    def events(
        self,
        *,
        after_seq: int | None = None,
        kinds: list[str] | tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        with self._lock:
            threshold = 0 if after_seq is None else int(after_seq)
            selected = [event for event in self._events if event["seq"] > threshold]
            if kinds:
                allowed = set(kinds)
                selected = [
                    event for event in selected if event["kind"] in allowed
                ]
            if limit is not None:
                if not isinstance(limit, int) or limit < 0:
                    raise ValueError("limit must be a non-negative integer")
                selected = selected[-limit:] if limit else []
            return [_copy(event) for event in selected]

    def _check_locks(self, client_id: str, effect: dict):
        conflicts = []
        for lock in sorted(self._locks.values(), key=lambda item: item["id"]):
            if lock["client_id"] == client_id:
                continue
            sequence = lock.get("sequence", "main")
            track = lock["track"]
            if track not in effect["tracks"]:
                continue
            lock_span = _validate_frame_range(lock.get("span"))
            for span in _spans_for(effect, sequence, track):
                if _spans_intersect(lock_span, span):
                    conflicts.append(_copy(lock))
                    break
        if conflicts:
            owners = ", ".join(
                f"{lock['id']} ({lock['client_id']})" for lock in conflicts
            )
            raise LockConflictError(
                f"Track or span is locked by another client: {owners}",
                details={"locks": conflicts, "tracks": effect["tracks"]},
            )

    def _reject(self, client: dict, reason: str, message: str, **extra):
        self._emit(
            "operation_rejected",
            client_id=client.get("client_id"),
            user=client.get("user", ""),
            reason=reason,
            message=message,
            **extra,
        )

    def _project_summary(self, document_project: Project, ops) -> dict:
        try:
            candidate = apply_edit(document_project, *ops, root=self.root)
        except ValueError as exc:
            return {
                "applicable": False,
                "base_revision": document_project.revision,
                "changed": False,
                "error": str(exc),
                "changed_tracks": [],
                "changed_clips": [],
                "resources": [],
            }
        tracks, clips, resources = project_diff_resources(
            document_project, candidate
        )
        return {
            "applicable": True,
            "base_revision": document_project.revision,
            "changed": candidate != document_project,
            "error": None,
            "changed_tracks": tracks,
            "changed_clips": clips,
            "resources": resources,
        }

    def project_operations(
        self,
        operations,
        *,
        base_revision: int | None = None,
        client_id: str | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            if client_id is not None:
                self._require_client(client_id)
            ops = Batch.validate_python(operations)
            ops_json = [op.model_dump(mode="json") for op in ops]
            current = self._last_project
            if base_revision is None or base_revision == current.revision:
                base_project = current
            else:
                base_project = None
                for candidate in (
                    current,
                    *self.store.document().undo,
                    *self.store.document().redo,
                ):
                    if candidate.revision == base_revision:
                        base_project = candidate
                        break
                if base_project is None:
                    raise ValueError(f"Unknown base revision: {base_revision}")
            summary = self._project_summary(base_project, ops)
            effect = operation_effects(base_project, ops)
            conflict_resources: list[str] = []
            if base_project.revision < current.revision:
                between = set()
                for revision in range(
                    base_project.revision + 1, current.revision + 1
                ):
                    event = self._revision_events.get(revision)
                    if event is not None:
                        between.update(event["resources"])
                conflict_resources = sorted(set(effect["resources"]) & between)
            return {
                "status": "projected",
                "base_revision": base_project.revision,
                "current_revision": current.revision,
                "operations": ops_json,
                "applicable": summary["applicable"],
                "projected": summary,
                "tracks": effect["tracks"],
                "clips": effect["clips"],
                "resources": effect["resources"],
                "conflict_resources": conflict_resources,
            }

    def _create_conflict(
        self,
        client: dict,
        ops_json: list[dict],
        *,
        expected_revision: int,
        current_revision: int,
        reason: str,
        effect: dict,
        overlapping_resources: list[str],
        conflicting_events: list[int],
        missing_revisions: list[int],
        projected: dict,
        kind: str = "operations",
        branch: str | None = None,
    ) -> dict:
        conflict_id = f"conflict-{self._conflict_counter + 1}"
        conflict = {
            "id": conflict_id,
            "kind": kind,
            "status": "open",
            "client_id": client["client_id"],
            "user": client["user"],
            "branch": branch,
            "reason": reason,
            "expected_revision": expected_revision,
            "current_revision": current_revision,
            "base_revision": current_revision,
            "operations": _copy(ops_json),
            "tracks": effect["tracks"],
            "clips": effect["clips"],
            "resources": effect["resources"],
            "overlapping_resources": overlapping_resources,
            "conflicting_events": conflicting_events,
            "missing_revisions": missing_revisions,
            "projected": projected,
            "created_seq": self._seq + 1,
            "resolved_seq": None,
            "resolution": None,
        }
        self._emit("conflict_created", conflict=conflict)
        return _copy(self._conflicts[conflict_id])

    def _commit_preserving_branches(self, ops, expected_revision: int):
        """Commit through edit.apply/Store files while retaining branch snapshots.

        The baseline Store.commit writes a Document without branches; keeping
        the branch map here lets collaboration branches survive active edits
        and undo/redo without modifying the shared store module.
        """
        with self.store.lock:
            document = self.store._read(expected_revision)
            result = apply_edit(document.current, *ops, root=self.root)
            if result == document.current:
                return result, document
            updated = Document(
                current=result,
                undo=(*document.undo, document.current)[-HISTORY_LIMIT:],
                branches=document.branches,
            )
            self.store._write(updated)
            return result, updated

    def _history_preserving_branches(self, action: str, expected_revision: int):
        with self.store.lock:
            document = self.store._read(expected_revision)
            stack = document.undo if action == "undo" else document.redo
            if not stack:
                raise OperationRejectedError(f"Nothing to {action}")
            result = stack[-1].model_copy(
                update={"revision": document.current.revision + 1}
            )
            fields = {"undo": document.undo, "redo": document.redo}
            fields[action] = stack[:-1]
            other = "redo" if action == "undo" else "undo"
            fields[other] = (*getattr(document, other), document.current)
            updated = Document(
                current=result,
                branches=document.branches,
                **fields,
            )
            self.store._write(updated)
            return result, updated

    def _commit_logged(
        self,
        client: dict,
        ops,
        *,
        expected_revision: int,
        source: str,
        conflict_id: str | None = None,
        branch: str | None = None,
        rebased_from: int | None = None,
    ) -> dict:
        previous_project = self._last_project
        if previous_project is None:
            previous_project = self.store.load()
        ops_json = [op.model_dump(mode="json") for op in ops]
        try:
            result, document = self._commit_preserving_branches(
                ops, expected_revision
            )
        except StoreConflictError as exc:
            raise _ExternalRace(str(exc)) from exc
        if result == previous_project:
            self._emit(
                "operation_noop",
                client_id=client["client_id"],
                user=client["user"],
                source=source,
                expected_revision=expected_revision,
                revision=result.revision,
                operations=ops_json,
                conflict_id=conflict_id,
                branch=branch,
            )
            return {
                "status": "noop",
                "changed": False,
                "revision": result.revision,
                "previous_revision": previous_project.revision,
                "event_seq": self._seq,
                "source": source,
                "operations": ops_json,
                "tracks": [],
                "clips": [],
                "conflict": None,
            }
        tracks, clips, resources = project_diff_resources(previous_project, result)
        self._last_project = result
        self._observed_revision = result.revision
        self._emit(
            "operation_applied",
            client_id=client["client_id"],
            user=client["user"],
            source=source,
            operations=ops_json,
            expected_revision=expected_revision,
            base_revision=previous_project.revision,
            previous_revision=previous_project.revision,
            revision=result.revision,
            tracks=tracks,
            clips=clips,
            resources=resources,
            undo_depth=len(document.undo),
            redo_depth=len(document.redo),
            conflict_id=conflict_id,
            branch=branch,
            rebased_from=rebased_from,
        )
        status = {
            "rebase": "rebased",
            "reapply": "reapplied",
            "branch_merge": "merged",
            "branch_promote": "promoted",
        }.get(source, "applied")
        return {
            "status": status,
            "changed": True,
            "revision": result.revision,
            "previous_revision": previous_project.revision,
            "expected_revision": expected_revision,
            "base_revision": previous_project.revision,
            "rebased_from": rebased_from,
            "event_seq": self._seq,
            "source": source,
            "operations": ops_json,
            "tracks": tracks,
            "clips": clips,
            "conflict": None,
            "conflict_id": conflict_id,
            "branch": branch,
        }

    def _stale_conflict(
        self,
        client: dict,
        ops,
        ops_json: list[dict],
        *,
        expected_revision: int,
        policy: str,
        effect: dict,
    ) -> dict | None:
        current = self._last_project
        between_resources: set[str] = set()
        conflicting_events: list[int] = []
        missing: list[int] = []
        for revision in range(expected_revision + 1, current.revision + 1):
            event = self._revision_events.get(revision)
            if event is None:
                missing.append(revision)
                continue
            between_resources.update(event.get("resources", []))
            if event.get("event_seq") is not None:
                conflicting_events.append(event["event_seq"])
        overlap = sorted(set(effect["resources"]) & between_resources)
        projected = self._project_summary(current, ops)
        if missing:
            reason = "history_unavailable"
        elif overlap:
            reason = "resource_conflict"
        elif not projected["applicable"]:
            reason = "rebase_failed"
        else:
            reason = "stale_revision"
        if (
            policy == "rebase"
            and not missing
            and not overlap
            and projected["applicable"]
        ):
            try:
                result = self._commit_logged(
                    client,
                    ops,
                    expected_revision=current.revision,
                    source="rebase",
                    rebased_from=expected_revision,
                )
            except _ExternalRace:
                self._sync_external()
                return self._stale_conflict(
                    client,
                    ops,
                    ops_json,
                    expected_revision=expected_revision,
                    policy="propose",
                    effect=effect,
                )
            result["conflict"] = None
            result["expected_revision"] = expected_revision
            return result
        conflict = self._create_conflict(
            client,
            ops_json,
            expected_revision=expected_revision,
            current_revision=current.revision,
            reason=reason,
            effect=effect,
            overlapping_resources=overlap,
            conflicting_events=conflicting_events,
            missing_revisions=missing,
            projected=projected,
        )
        self._reject(
            client,
            "revision_conflict",
            (
                f"Expected revision {expected_revision}, current revision is "
                f"{current.revision} ({reason})"
            ),
            expected_revision=expected_revision,
            current_revision=current.revision,
            conflict_id=conflict["id"],
        )
        raise RevisionConflictError(
            (
                f"Expected revision {expected_revision}, current revision is "
                f"{current.revision} ({reason})"
            ),
            details={
                "reason": reason,
                "expected_revision": expected_revision,
                "current_revision": current.revision,
                "overlapping_resources": overlap,
            },
            conflict=conflict,
        )

    def submit(
        self,
        client_id: str,
        operations,
        *,
        expected_revision: int | None = None,
        policy: Literal["strict", "rebase", "propose"] = "strict",
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            if policy not in ("strict", "rebase", "propose"):
                raise InvalidRequestError(
                    "policy must be strict, rebase or propose"
                )
            ops = Batch.validate_python(operations)
            ops_json = [op.model_dump(mode="json") for op in ops]
            current = self._last_project
            expected = (
                current.revision
                if expected_revision is None
                else expected_revision
            )
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise InvalidRequestError("expected_revision must be an integer")
            effect = operation_effects(current, ops)
            try:
                self._check_locks(client_id, effect)
            except LockConflictError as exc:
                self._reject(
                    client,
                    "lock_conflict",
                    str(exc),
                    expected_revision=expected,
                    current_revision=current.revision,
                    operations=ops_json,
                )
                raise
            if expected == current.revision:
                try:
                    apply_edit(current, *ops, root=self.root)
                except ValueError as exc:
                    self._reject(
                        client,
                        "validation",
                        str(exc),
                        expected_revision=expected,
                        current_revision=current.revision,
                        operations=ops_json,
                    )
                    raise OperationRejectedError(
                        str(exc), details={"reason": "validation"}
                    ) from exc
                try:
                    return self._commit_logged(
                        client,
                        ops,
                        expected_revision=expected,
                        source="apply",
                    )
                except _ExternalRace:
                    self._sync_external()
                    current = self._last_project
                    if expected == current.revision:
                        try:
                            return self._commit_logged(
                                client,
                                ops,
                                expected_revision=expected,
                                source="apply",
                            )
                        except _ExternalRace as exc:
                            raise RevisionConflictError(str(exc)) from exc
                    return self._stale_conflict(
                        client,
                        ops,
                        ops_json,
                        expected_revision=expected,
                        policy=policy,
                        effect=operation_effects(current, ops),
                    )
            if expected > current.revision:
                projected = self._project_summary(current, ops)
                conflict = self._create_conflict(
                    client,
                    ops_json,
                    expected_revision=expected,
                    current_revision=current.revision,
                    reason="expected_revision_ahead",
                    effect=effect,
                    overlapping_resources=[],
                    conflicting_events=[],
                    missing_revisions=[],
                    projected=projected,
                )
                self._reject(
                    client,
                    "revision_conflict",
                    (
                        f"Expected revision {expected} is ahead of current "
                        f"revision {current.revision}"
                    ),
                    expected_revision=expected,
                    current_revision=current.revision,
                    conflict_id=conflict["id"],
                )
                raise RevisionConflictError(
                    (
                        f"Expected revision {expected} is ahead of current "
                        f"revision {current.revision}"
                    ),
                    details={
                        "reason": "expected_revision_ahead",
                        "expected_revision": expected,
                        "current_revision": current.revision,
                    },
                    conflict=conflict,
                )
            return self._stale_conflict(
                client,
                ops,
                ops_json,
                expected_revision=expected,
                policy=policy,
                effect=effect,
            )

    def resolve_conflict(
        self,
        conflict_id: str,
        client_id: str,
        *,
        action: Literal["apply", "transform", "discard"] = "apply",
        operations=None,
        force: bool = False,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            conflict = self._conflicts.get(conflict_id)
            if conflict is None:
                raise ResolutionError(
                    f"Unknown conflict: {conflict_id}",
                    details={"conflict_id": conflict_id},
                )
            if conflict.get("status") != "open":
                raise ResolutionError(
                    f"Conflict {conflict_id} is already {conflict.get('status')}"
                )
            if conflict.get("client_id") != client_id and not force:
                raise OwnershipConflictError(
                    f"Conflict {conflict_id} belongs to client "
                    f"{conflict.get('client_id')}",
                    details={"owner": conflict.get("client_id")},
                )
            if action not in ("apply", "transform", "discard"):
                raise ResolutionError(
                    "Resolution action must be apply, transform or discard"
                )
            if action == "discard":
                self._emit(
                    "conflict_resolved",
                    conflict_id=conflict_id,
                    status="discarded",
                    resolution={
                        "action": "discard",
                        "client_id": client_id,
                        "user": client["user"],
                        "operations": [],
                    },
                )
                return {
                    "status": "discarded",
                    "changed": False,
                    "revision": self._last_project.revision,
                    "conflict": _copy(self._conflicts[conflict_id]),
                    "event_seq": self._seq,
                }
            if action == "transform":
                if operations is None:
                    raise ResolutionError(
                        "Transform resolution requires operations"
                    )
                ops = Batch.validate_python(operations)
                ops_json = [op.model_dump(mode="json") for op in ops]
            else:
                if operations is not None:
                    raise ResolutionError(
                        "Apply resolution uses the conflict operations; "
                        "use action='transform' to supply new operations"
                    )
                ops = Batch.validate_python(conflict["operations"])
                ops_json = _copy(conflict["operations"])
            current = self._last_project
            effect = operation_effects(current, ops)
            owner_id = conflict["client_id"]
            owner = self._clients.get(owner_id, client)
            try:
                self._check_locks(owner_id, effect)
            except LockConflictError as exc:
                self._reject(
                    client,
                    "lock_conflict",
                    str(exc),
                    conflict_id=conflict_id,
                    operations=ops_json,
                )
                raise
            try:
                apply_edit(current, *ops, root=self.root)
            except ValueError as exc:
                self._reject(
                    client,
                    "validation",
                    str(exc),
                    conflict_id=conflict_id,
                    operations=ops_json,
                )
                raise ResolutionError(str(exc), details={"reason": "validation"}) from exc
            try:
                result = self._commit_logged(
                    owner,
                    ops,
                    expected_revision=current.revision,
                    source="reapply",
                    conflict_id=conflict_id,
                    branch=conflict.get("branch"),
                )
            except _ExternalRace:
                self._sync_external()
                current = self._last_project
                try:
                    apply_edit(current, *ops, root=self.root)
                    result = self._commit_logged(
                        owner,
                        ops,
                        expected_revision=current.revision,
                        source="reapply",
                        conflict_id=conflict_id,
                        branch=conflict.get("branch"),
                    )
                except (_ExternalRace, ValueError) as exc:
                    raise ResolutionError(str(exc)) from exc
            self._emit(
                "conflict_resolved",
                conflict_id=conflict_id,
                status="applied",
                resolution={
                    "action": action,
                    "client_id": client_id,
                    "user": client["user"],
                    "operations": ops_json,
                    "operation_event_seq": result["event_seq"],
                },
            )
            return {
                "status": "applied",
                "changed": result["changed"],
                "revision": result["revision"],
                "previous_revision": result["previous_revision"],
                "conflict": _copy(self._conflicts[conflict_id]),
                "operations": ops_json,
                "source": "reapply",
                "event_seq": result["event_seq"],
                "operation_event_seq": result["event_seq"],
            }

    def reapply_conflict(
        self,
        conflict_id: str,
        client_id: str,
        *,
        operations=None,
        force: bool = False,
    ) -> dict:
        action = "apply" if operations is None else "transform"
        return self.resolve_conflict(
            conflict_id,
            client_id,
            action=action,
            operations=operations,
            force=force,
        )

    def _locks_snapshot_unlocked(self) -> list[dict]:
        project = self._last_project or self.store.load()
        result = []
        for lock in sorted(self._locks.values(), key=lambda item: item["id"]):
            entry = _copy(lock)
            entry["protected_ids"] = _protected_ids_for(
                project,
                entry.get("sequence", "main"),
                entry.get("track", ""),
                _validate_frame_range(entry.get("span")),
            )
            result.append(entry)
        return result

    def acquire_lock(
        self,
        client_id: str,
        track: str,
        *,
        sequence: str = "main",
        span=None,
        label: str = "",
        lock_id: str | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            project = self._last_project
            try:
                seq = project.sequence(sequence)
            except ValueError as exc:
                raise OperationRejectedError(str(exc)) from exc
            if not any(item.id == track for item in seq.tracks):
                raise OperationRejectedError(f"Unknown track: {track}")
            parsed_span = _validate_frame_range(span)
            if parsed_span is not None:
                if seq.duration_frames and parsed_span.end > seq.duration_frames:
                    raise OperationRejectedError(
                        "Lock span exceeds sequence duration"
                    )
            for existing in self._locks.values():
                if (
                    existing["sequence"] != sequence
                    or existing["track"] != track
                ):
                    continue
                existing_span = _validate_frame_range(existing.get("span"))
                if not _spans_intersect(existing_span, parsed_span):
                    continue
                if existing["client_id"] == client_id:
                    if existing_span == parsed_span:
                        reuse = _copy(existing)
                        reuse["protected_ids"] = _protected_ids_for(
                            project, sequence, track, parsed_span
                        )
                        return {
                            "lock": reuse,
                            "reused": True,
                            "protected_ids": reuse["protected_ids"],
                            "event_seq": self._seq,
                            "locks": self._locks_snapshot_unlocked(),
                        }
                    raise LockConflictError(
                        f"Client already holds overlapping lock {existing['id']}",
                        details={"locks": [_copy(existing)]},
                    )
                raise LockConflictError(
                    f"Track {track} is locked by {existing['client_id']} "
                    f"({existing['id']})",
                    details={"locks": [_copy(existing)]},
                )
            if lock_id is not None:
                if (
                    not isinstance(lock_id, str)
                    or not lock_id
                    or lock_id in self._locks
                ):
                    raise InvalidRequestError("Invalid or duplicate lock_id")
                new_id = lock_id
            else:
                counter = self._lock_counter + 1
                while f"lock-{counter}" in self._locks:
                    counter += 1
                new_id = f"lock-{counter}"
            protected = _protected_ids_for(project, sequence, track, parsed_span)
            record = TrackLock(
                id=new_id,
                client_id=client_id,
                user=client["user"],
                sequence=sequence,
                track=track,
                span=parsed_span,
                label=label,
                protected_ids=tuple(protected),
            ).model_dump(mode="json")
            self._emit("lock_acquired", lock=record)
            return {
                "lock": _copy(self._locks[new_id]),
                "reused": False,
                "protected_ids": protected,
                "event_seq": self._seq,
                "locks": self._locks_snapshot_unlocked(),
            }

    def release_lock(
        self,
        client_id: str,
        *,
        lock_id: str | None = None,
        track: str | None = None,
        sequence: str = "main",
        force: bool = False,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            self._require_client(client_id)
            if lock_id is not None:
                lock = self._locks.get(lock_id)
                if lock is None:
                    raise OperationRejectedError(f"Unknown lock: {lock_id}")
                if lock["client_id"] != client_id and not force:
                    raise OwnershipConflictError(
                        f"Lock {lock_id} belongs to client {lock['client_id']}",
                        details={"owner": lock["client_id"]},
                    )
                ids = [lock_id]
            elif track is not None:
                ids = sorted(
                    key
                    for key, lock in self._locks.items()
                    if lock["track"] == track
                    and lock["sequence"] == sequence
                    and (force or lock["client_id"] == client_id)
                )
                if not ids:
                    raise OperationRejectedError(
                        f"No lock held on track {track} by {client_id}"
                    )
            else:
                raise InvalidRequestError("Provide lock_id or track")
            released = [_copy(self._locks[key]) for key in ids]
            self._emit("lock_released", lock_ids=ids)
            return {
                "released_ids": ids,
                "released": released,
                "event_seq": self._seq,
                "locks": self._locks_snapshot_unlocked(),
            }

    def locks(self) -> list[dict]:
        with self._lock:
            self._sync_external()
            return self._locks_snapshot_unlocked()

    def undo(
        self,
        client_id: str,
        *,
        expected_revision: int | None = None,
        force: bool = False,
    ) -> dict:
        return self._history_step("undo", client_id, expected_revision, force)

    def redo(
        self,
        client_id: str,
        *,
        expected_revision: int | None = None,
        force: bool = False,
    ) -> dict:
        return self._history_step("redo", client_id, expected_revision, force)

    def _history_step(
        self,
        action: str,
        client_id: str,
        expected_revision: int | None,
        force: bool,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            current = self._last_project
            expected = (
                current.revision
                if expected_revision is None
                else expected_revision
            )
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise InvalidRequestError("expected_revision must be an integer")
            if expected != current.revision:
                message = (
                    f"Expected revision {expected}, current revision is "
                    f"{current.revision}"
                )
                self._reject(
                    client,
                    "revision_conflict",
                    message,
                    expected_revision=expected,
                    current_revision=current.revision,
                    action=action,
                )
                raise RevisionConflictError(
                    message,
                    details={
                        "expected_revision": expected,
                        "current_revision": current.revision,
                    },
                )
            document = self.store.document()
            stack = document.undo if action == "undo" else document.redo
            if not stack:
                raise OperationRejectedError(f"Nothing to {action}")
            owners = self._undo_owners if action == "undo" else self._redo_owners
            if len(owners) != len(stack):
                self._align_to_document(len(document.undo), len(document.redo))
                owners = (
                    self._undo_owners if action == "undo" else self._redo_owners
                )
            owner = owners[-1] if owners else None
            if (
                owner is not None
                and owner.get("client_id") != client_id
                and not force
            ):
                message = (
                    f"Cannot {action}: latest {action} entry belongs to "
                    f"{owner.get('client_id')}"
                )
                self._reject(
                    client,
                    "ownership_conflict",
                    message,
                    expected_revision=expected,
                    current_revision=current.revision,
                    action=action,
                )
                raise OwnershipConflictError(
                    message, details={"owner": owner}
                )
            try:
                result, after_document = self._history_preserving_branches(
                    action, current.revision
                )
            except StoreConflictError as exc:
                self._sync_external()
                raise RevisionConflictError(str(exc)) from exc
            tracks, clips, resources = project_diff_resources(current, result)
            self._last_project = result
            self._observed_revision = result.revision
            event_kind = "undo_applied" if action == "undo" else "redo_applied"
            self._emit(
                event_kind,
                client_id=client["client_id"],
                user=client["user"],
                action=action,
                expected_revision=expected,
                previous_revision=current.revision,
                revision=result.revision,
                owner=_copy(owner),
                tracks=tracks,
                clips=clips,
                resources=resources,
                undo_depth=len(after_document.undo),
                redo_depth=len(after_document.redo),
            )
            return {
                "status": "undone" if action == "undo" else "redone",
                "action": action,
                "changed": True,
                "revision": result.revision,
                "previous_revision": current.revision,
                "expected_revision": expected,
                "owner": _copy(owner),
                "undo_depth": len(after_document.undo),
                "redo_depth": len(after_document.redo),
                "tracks": tracks,
                "clips": clips,
                "event_seq": self._seq,
            }

    def create_branch(
        self,
        client_id: str,
        name: str,
        *,
        expected_revision: int | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            current = self._last_project
            expected = (
                current.revision
                if expected_revision is None
                else expected_revision
            )
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise InvalidRequestError("expected_revision must be an integer")
            if expected != current.revision:
                message = (
                    f"Expected revision {expected}, current revision is "
                    f"{current.revision}"
                )
                self._reject(
                    client,
                    "revision_conflict",
                    message,
                    expected_revision=expected,
                    current_revision=current.revision,
                    action="create_branch",
                )
                raise RevisionConflictError(
                    message,
                    details={
                        "expected_revision": expected,
                        "current_revision": current.revision,
                    },
                )
            if not isinstance(name, str) or not name:
                raise InvalidRequestError("Branch name must be non-empty")
            try:
                branch = self.store.create_branch(name, expected=current.revision)
            except StoreConflictError as exc:
                self._sync_external()
                raise RevisionConflictError(str(exc)) from exc
            except ValueError as exc:
                raise OperationRejectedError(str(exc)) from exc
            self._emit(
                "branch_created",
                name=name,
                base_revision=current.revision,
                revision=branch.revision,
                client_id=client_id,
                user=client["user"],
            )
            return {
                "branch": name,
                "base_revision": current.revision,
                "revision": branch.revision,
                "event_seq": self._seq,
            }

    def edit_branch(
        self,
        client_id: str,
        name: str,
        operations,
        *,
        expected_revision: int | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            ops = Batch.validate_python(operations)
            ops_json = [op.model_dump(mode="json") for op in ops]
            branches = self.store.branches()
            if name not in branches:
                raise OperationRejectedError(f"Unknown branch: {name}")
            branch = branches[name]
            expected = (
                branch.revision
                if expected_revision is None
                else expected_revision
            )
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise InvalidRequestError("expected_revision must be an integer")
            if expected != branch.revision:
                message = (
                    f"Expected branch revision {expected}, found "
                    f"{branch.revision}"
                )
                self._reject(
                    client,
                    "revision_conflict",
                    message,
                    expected_revision=expected,
                    current_revision=branch.revision,
                    action="edit_branch",
                    branch=name,
                )
                raise RevisionConflictError(
                    message,
                    details={
                        "branch": name,
                        "expected_revision": expected,
                        "current_revision": branch.revision,
                    },
                )
            try:
                updated = self.store.branch_commit(
                    name, *ops, expected=expected
                )
            except StoreConflictError as exc:
                raise RevisionConflictError(str(exc)) from exc
            except ValueError as exc:
                self._reject(
                    client,
                    "validation",
                    str(exc),
                    operations=ops_json,
                    branch=name,
                )
                raise OperationRejectedError(str(exc)) from exc
            if updated == branch:
                return {
                    "branch": name,
                    "changed": False,
                    "revision": branch.revision,
                    "previous_revision": branch.revision,
                    "operations": ops_json,
                    "event_seq": self._seq,
                }
            tracks, clips, resources = project_diff_resources(branch, updated)
            self._emit(
                "branch_edited",
                name=name,
                base_revision=self._branches.get(name, {}).get("base_revision"),
                previous_revision=branch.revision,
                revision=updated.revision,
                client_id=client_id,
                user=client["user"],
                operations=ops_json,
                tracks=tracks,
                clips=clips,
                resources=resources,
            )
            return {
                "branch": name,
                "changed": True,
                "revision": updated.revision,
                "previous_revision": branch.revision,
                "operations": ops_json,
                "tracks": tracks,
                "clips": clips,
                "event_seq": self._seq,
            }

    def delete_branch(self, client_id: str, name: str) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            self._require_client(client_id)
            try:
                revision = self.store.branch_delete(name)
            except ValueError as exc:
                raise OperationRejectedError(str(exc)) from exc
            self._emit("branch_deleted", name=name, client_id=client_id)
            return {
                "branch": name,
                "deleted": True,
                "revision": revision,
                "event_seq": self._seq,
            }

    def merge_branch(
        self,
        client_id: str,
        name: str,
        *,
        mode: Literal["promote", "reapply"] = "promote",
        expected_revision: int | None = None,
        remove: bool = False,
    ) -> dict:
        with self._lock:
            self._require_open()
            self._sync_external()
            client = self._require_client(client_id)
            current = self._last_project
            expected = (
                current.revision
                if expected_revision is None
                else expected_revision
            )
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise InvalidRequestError("expected_revision must be an integer")
            if expected != current.revision:
                message = (
                    f"Expected revision {expected}, current revision is "
                    f"{current.revision}"
                )
                self._reject(
                    client,
                    "revision_conflict",
                    message,
                    expected_revision=expected,
                    current_revision=current.revision,
                    action="merge_branch",
                    branch=name,
                )
                raise RevisionConflictError(
                    message,
                    details={
                        "expected_revision": expected,
                        "current_revision": current.revision,
                    },
                )
            if mode not in ("promote", "reapply"):
                raise InvalidRequestError("mode must be promote or reapply")
            branches = self.store.branches()
            if name not in branches:
                raise OperationRejectedError(f"Unknown branch: {name}")
            if mode == "promote":
                try:
                    published = self.store.promote(
                        name, expected=current.revision, remove=remove
                    )
                except StoreConflictError as exc:
                    self._sync_external()
                    raise RevisionConflictError(str(exc)) from exc
                except ValueError as exc:
                    raise OperationRejectedError(str(exc)) from exc
                if published.revision == current.revision and published == current:
                    removed = name not in self.store.branches()
                    if removed:
                        self._emit("branch_deleted", name=name, client_id=client_id)
                    return {
                        "status": "noop",
                        "changed": False,
                        "mode": mode,
                        "branch": name,
                        "revision": current.revision,
                        "previous_revision": current.revision,
                        "removed": removed,
                        "event_seq": self._seq,
                    }
                document = self.store.document()
                tracks, clips, resources = project_diff_resources(current, published)
                self._last_project = published
                self._observed_revision = published.revision
                self._emit(
                    "operation_applied",
                    client_id=client_id,
                    user=client["user"],
                    source="branch_promote",
                    operations=[],
                    expected_revision=current.revision,
                    base_revision=current.revision,
                    previous_revision=current.revision,
                    revision=published.revision,
                    tracks=tracks,
                    clips=clips,
                    resources=resources,
                    undo_depth=len(document.undo),
                    redo_depth=len(document.redo),
                    branch=name,
                    rebased_from=None,
                )
                removed = name not in self.store.branches()
                if removed:
                    self._emit("branch_deleted", name=name, client_id=client_id)
                return {
                    "status": "promoted",
                    "changed": True,
                    "mode": mode,
                    "branch": name,
                    "revision": published.revision,
                    "previous_revision": current.revision,
                    "removed": removed,
                    "event_seq": self._seq,
                    "tracks": tracks,
                    "clips": clips,
                }
            branch_state = self._branches.get(name)
            if branch_state is None or not branch_state.get("operations"):
                raise OperationRejectedError(
                    f"Branch {name} has no collaboration-recorded operations to "
                    "reapply; use mode='promote' to publish its snapshot"
                )
            raw_ops = _copy(branch_state["operations"])
            ops = Batch.validate_python(raw_ops)
            ops_json = [op.model_dump(mode="json") for op in ops]
            effect = operation_effects(current, ops)
            try:
                self._check_locks(client_id, effect)
            except LockConflictError as exc:
                self._reject(
                    client,
                    "lock_conflict",
                    str(exc),
                    operations=ops_json,
                    branch=name,
                )
                raise
            branch_resources = set(branch_state.get("resources", []))
            active_resources: set[str] = set()
            missing: list[int] = []
            conflicting_events: list[int] = []
            base_revision = branch_state.get("base_revision")
            if base_revision is None:
                base_revision = current.revision
            for revision in range(base_revision + 1, current.revision + 1):
                event = self._revision_events.get(revision)
                if event is None:
                    missing.append(revision)
                    continue
                active_resources.update(event.get("resources", []))
                if event.get("event_seq") is not None:
                    conflicting_events.append(event["event_seq"])
            overlap = sorted(branch_resources & active_resources)
            projected = self._project_summary(current, ops)
            if missing:
                reason = "history_unavailable"
            elif overlap:
                reason = "resource_conflict"
            elif not projected["applicable"]:
                reason = "rebase_failed"
            else:
                reason = "stale_revision"
            auto = not missing and not overlap and projected["applicable"]
            if auto:
                try:
                    result = self._commit_logged(
                        client,
                        ops,
                        expected_revision=current.revision,
                        source="branch_merge",
                        branch=name,
                    )
                except _ExternalRace:
                    self._sync_external()
                    raise RevisionConflictError(
                        "Project changed during branch reapply; retry merge"
                    ) from None
                if remove:
                    self.store.branch_delete(name)
                    self._emit("branch_deleted", name=name, client_id=client_id)
                result["mode"] = mode
                result["removed"] = bool(
                    remove and name not in self.store.branches()
                )
                result["status"] = "merged" if result["changed"] else "noop"
                return result
            conflict = self._create_conflict(
                client,
                ops_json,
                expected_revision=current.revision,
                current_revision=current.revision,
                reason=reason,
                effect=effect,
                overlapping_resources=overlap,
                conflicting_events=conflicting_events,
                missing_revisions=missing,
                projected=projected,
                kind="merge",
                branch=name,
            )
            self._reject(
                client,
                "revision_conflict",
                f"Branch {name} reapply requires explicit resolution ({reason})",
                conflict_id=conflict["id"],
                branch=name,
                operations=ops_json,
            )
            raise RevisionConflictError(
                f"Branch {name} reapply requires explicit resolution ({reason})",
                details={
                    "branch": name,
                    "reason": reason,
                    "overlapping_resources": overlap,
                },
                conflict=conflict,
            )

    def close(self, client_id: str | None = None) -> dict:
        with self._lock:
            if self._closed:
                return {"closed": True, "event_seq": self._seq}
            if client_id is not None:
                self._require_client(client_id)
            self._emit("session_closed", client_id=client_id)
            return {
                "closed": True,
                "event_seq": self._seq,
                "snapshot": self._snapshot_unlocked(),
            }


class _ExternalRace(Exception):
    """Internal marker for a Store commit conflict caused by an external writer."""


def _validate_request(request: dict, allowed: set[str], required: set[str]):
    unknown = set(request) - {"action"} - allowed
    if unknown:
        raise InvalidRequestError(
            "Unknown request field(s): " + ", ".join(sorted(unknown))
        )
    missing = [name for name in sorted(required) if name not in request]
    if missing:
        raise InvalidRequestError(
            "Missing request field(s): " + ", ".join(missing)
        )


class CollabBroker:
    """Pure JSON request dispatcher for an in-process CollabSession."""

    def __init__(self, session: CollabSession):
        self.session = session

    def subscribe(self, listener):
        return self.session.subscribe(listener)

    def _dispatch(self, request: dict) -> dict:
        action = request.get("action")
        if not isinstance(action, str) or not action:
            raise InvalidRequestError("Request requires an action string")
        s = self.session
        if action == "join":
            _validate_request(
                request,
                {"client_id", "user", "metadata", "selection", "transport", "after_seq"},
                {"client_id"},
            )
            return s.join(
                request["client_id"],
                user=request.get("user", ""),
                metadata=request.get("metadata"),
                selection=request.get("selection"),
                transport=request.get("transport"),
                after_seq=request.get("after_seq"),
            )
        if action == "rejoin":
            _validate_request(
                request,
                {"client_id", "user", "selection", "transport", "after_seq"},
                {"client_id"},
            )
            return s.rejoin(
                request["client_id"],
                user=request.get("user", ""),
                selection=request.get("selection"),
                transport=request.get("transport"),
                after_seq=request.get("after_seq"),
            )
        if action == "leave":
            _validate_request(request, {"client_id"}, {"client_id"})
            return s.leave(request["client_id"])
        if action == "presence":
            _validate_request(
                request,
                {
                    "client_id",
                    "selection",
                    "transport",
                    "frame",
                    "playhead",
                    "playing",
                    "loop",
                    "rate",
                    "range",
                },
                {"client_id"},
            )
            return s.update_presence(
                request["client_id"],
                selection=request.get("selection"),
                transport=request.get("transport"),
                frame=request.get("frame"),
                playhead=request.get("playhead"),
                playing=request.get("playing"),
                loop=request.get("loop"),
                rate=request.get("rate"),
                range=request.get("range"),
            )
        if action == "snapshot":
            _validate_request(request, {"client_id"}, set())
            return s.snapshot()
        if action == "events":
            _validate_request(
                request, {"after_seq", "kinds", "limit"}, set()
            )
            events = s.events(
                after_seq=request.get("after_seq"),
                kinds=request.get("kinds"),
                limit=request.get("limit"),
            )
            return {"event_seq": s.event_seq, "events": events}
        if action == "submit":
            _validate_request(
                request,
                {"client_id", "operations", "expected_revision", "policy"},
                {"client_id", "operations"},
            )
            return s.submit(
                request["client_id"],
                request["operations"],
                expected_revision=request.get("expected_revision"),
                policy=request.get("policy", "strict"),
            )
        if action == "project":
            _validate_request(
                request,
                {"operations", "base_revision", "client_id"},
                {"operations"},
            )
            return s.project_operations(
                request["operations"],
                base_revision=request.get("base_revision"),
                client_id=request.get("client_id"),
            )
        if action == "resolve":
            _validate_request(
                request,
                {"conflict_id", "client_id", "resolution", "operations", "force"},
                {"conflict_id", "client_id"},
            )
            return s.resolve_conflict(
                request["conflict_id"],
                request["client_id"],
                action=request.get("resolution", "apply"),
                operations=request.get("operations"),
                force=request.get("force", False),
            )
        if action == "reapply":
            _validate_request(
                request,
                {"conflict_id", "client_id", "operations", "force"},
                {"conflict_id", "client_id"},
            )
            return s.reapply_conflict(
                request["conflict_id"],
                request["client_id"],
                operations=request.get("operations"),
                force=request.get("force", False),
            )
        if action in ("lock", "acquire_lock"):
            _validate_request(
                request,
                {
                    "client_id",
                    "track",
                    "sequence",
                    "span",
                    "range",
                    "label",
                    "lock_id",
                },
                {"client_id", "track"},
            )
            if "span" in request and "range" in request:
                raise InvalidRequestError("Provide span or range, not both")
            return s.acquire_lock(
                request["client_id"],
                request["track"],
                sequence=request.get("sequence", "main"),
                span=request.get("span", request.get("range")),
                label=request.get("label", ""),
                lock_id=request.get("lock_id"),
            )
        if action in ("unlock", "release_lock"):
            _validate_request(
                request,
                {"client_id", "lock_id", "track", "sequence", "force"},
                {"client_id"},
            )
            return s.release_lock(
                request["client_id"],
                lock_id=request.get("lock_id"),
                track=request.get("track"),
                sequence=request.get("sequence", "main"),
                force=request.get("force", False),
            )
        if action == "locks":
            _validate_request(request, set(), set())
            return {"locks": s.locks()}
        if action in ("undo", "redo"):
            _validate_request(
                request,
                {"client_id", "expected_revision", "force"},
                {"client_id"},
            )
            operation = s.undo if action == "undo" else s.redo
            return operation(
                request["client_id"],
                expected_revision=request.get("expected_revision"),
                force=request.get("force", False),
            )
        if action == "create_branch":
            _validate_request(
                request, {"client_id", "name", "expected_revision"}, {"client_id", "name"}
            )
            return s.create_branch(
                request["client_id"],
                request["name"],
                expected_revision=request.get("expected_revision"),
            )
        if action == "edit_branch":
            _validate_request(
                request,
                {"client_id", "name", "operations", "expected_revision"},
                {"client_id", "name", "operations"},
            )
            return s.edit_branch(
                request["client_id"],
                request["name"],
                request["operations"],
                expected_revision=request.get("expected_revision"),
            )
        if action == "merge_branch":
            _validate_request(
                request,
                {"client_id", "name", "mode", "expected_revision", "remove"},
                {"client_id", "name"},
            )
            return s.merge_branch(
                request["client_id"],
                request["name"],
                mode=request.get("mode", "promote"),
                expected_revision=request.get("expected_revision"),
                remove=request.get("remove", False),
            )
        if action == "delete_branch":
            _validate_request(
                request, {"client_id", "name"}, {"client_id", "name"}
            )
            return s.delete_branch(request["client_id"], request["name"])
        if action == "close":
            _validate_request(request, {"client_id"}, set())
            return s.close(request.get("client_id"))
        raise InvalidRequestError(f"Unknown collaboration action: {action}")

    def handle(self, request: dict) -> dict:
        if not isinstance(request, dict):
            return {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "Request must be a JSON object",
                },
            }
        try:
            result = self._dispatch(request)
        except CollabError as exc:
            response = {"ok": False, "error": exc.payload()}
            if exc.conflict is not None:
                response["conflict"] = exc.conflict
            return response
        except (ValueError, TypeError) as exc:
            return {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": str(exc),
                },
            }
        except OSError as exc:
            return {
                "ok": False,
                "error": {"code": "io_error", "message": str(exc)},
            }
        response = {"ok": True}
        response.update(result)
        return response


class FileCollabBroker:
    """Local file-backed broker: each request reloads the durable JSONL log.

    The broker uses an exclusive file lock and a fresh Store-backed session per
    request so independent local processes can share the log without guessing
    at concurrent in-memory state. It is still a single-host design with no
    distributed consensus, authentication or network transport.
    """

    def __init__(
        self,
        store_path: Path | str,
        log_path: Path | str,
        *,
        session_id: str | None = None,
        root: Path | str | None = None,
    ):
        self.store_path = Path(store_path).resolve()
        self.root = Path(root).resolve() if root is not None else self.store_path.parent
        raw_log = Path(log_path)
        if not raw_log.is_absolute():
            raw_log = self.root / raw_log
        self.log_path = raw_log.resolve()
        self.session_id = session_id or self.log_path.stem or "local"
        self.lock = FileLock(str(self.log_path) + ".lock", timeout=10)
        self._local = threading.RLock()

    def handle(self, request: dict) -> dict:
        with self._local, self.lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            session = CollabSession(
                Store(self.store_path),
                session_id=self.session_id,
                log_path=self.log_path,
                root=self.root,
            )
            return CollabBroker(session).handle(request)

    def events(self) -> list[dict]:
        with self._local, self.lock:
            if not self.log_path.is_file():
                return []
            events = []
            for line in self.log_path.read_text(encoding="utf8").splitlines():
                if line.strip():
                    events.append(json.loads(line))
            return events
