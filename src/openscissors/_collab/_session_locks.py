"""Track lock, undo/redo, and branch merge methods for CollabSession."""


from typing import Literal

from ..edit import Batch
from ..store import ConflictError as StoreConflictError
from ._models import (
    InvalidRequestError,
    LockConflictError,
    OperationRejectedError,
    OwnershipConflictError,
    RevisionConflictError,
    TrackLock,
    _ExternalRace,
)
from ._protocol import (
    _copy,
    _protected_ids_for,
    _spans_intersect,
    _validate_frame_range,
    operation_effects,
    project_diff_resources,
)


class _CollabLocksMixin:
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

