"""Event replay, presence, snapshot, and client lifecycle for CollabSession."""


import json
import re

from ..model import Project
from ..timing import FrameRange
from ._models import (
    ClientError,
    ClientPresence,
    InvalidRequestError,
    SelectionState,
    SessionClosedError,
    TransportState,
)
from ._protocol import (
    _canonical_json,
    _copy,
    _project_digest,
    _protected_ids_for,
    _validate_frame_range,
    project_diff_resources,
)


class _CollabStateMixin:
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

