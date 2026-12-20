"""Operation projection, commit, conflict, and resolution methods for CollabSession."""


from typing import Literal

from ..edit import Batch
from ..edit import apply as apply_edit
from ..model import Project
from ..store import HISTORY_LIMIT, Document
from ..store import ConflictError as StoreConflictError
from ._models import (
    InvalidRequestError,
    LockConflictError,
    OperationRejectedError,
    OwnershipConflictError,
    ResolutionError,
    RevisionConflictError,
    _ExternalRace,
)
from ._protocol import (
    _copy,
    _spans_for,
    _spans_intersect,
    _validate_frame_range,
    operation_effects,
    project_diff_resources,
)


class _CollabOpsMixin:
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

