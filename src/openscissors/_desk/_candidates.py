"""Candidate edit previews, fine-tuning, and accept/reject for DeskSession."""

from __future__ import annotations

import os
from uuid import uuid4

from .. import edit
from ..live import (
    LiveError,
    _copy,
    _json_range,
    _sha256_text,
)
from ..media import render as render_media
from ..store import ConflictError
from ..timing import FrameRange
from ._constants import (
    DESK_CANDIDATE_FORMAT,
    DESK_CANDIDATES_FORMAT,
    DESK_PROTOCOL,
    IDENTIFIER,
    MAX_CANDIDATES,
)
from ._persistence import (
    _digest_of_project,
    _operation_spans,
    _parse_client_id,
    _require_mapping,
    _unknown_fields,
)


class _DeskCandidatesMixin:
    def _parse_operations(self, raw):
        if not isinstance(raw, list) or not raw:
            raise LiveError(
                400,
                "invalid_operations",
                "operations must be a non-empty JSON array",
            )
        try:
            ops = edit.Batch.validate_python(raw)
        except ValueError as exc:
            raise LiveError(400, "invalid_operations", str(exc)) from exc
        ops_json = [op.model_dump(mode="json") for op in ops]
        return ops, ops_json


    def _candidate_title(self, value, fallback: str) -> str:
        if value is None:
            return fallback
        if not isinstance(value, str):
            raise LiveError(400, "invalid_request", "title must be a string")
        text = value.strip()
        if not text:
            raise LiveError(400, "invalid_request", "title must not be empty")
        if len(text) > 200:
            raise LiveError(
                400, "invalid_request", "title must be at most 200 characters"
            )
        return text


    def _candidate_description(self, value, fallback: str) -> str:
        if value is None:
            return fallback
        if not isinstance(value, str):
            raise LiveError(400, "invalid_request", "description must be a string")
        if len(value) > 2000:
            raise LiveError(
                400,
                "invalid_request",
                "description must be at most 2000 characters",
            )
        return value


    def _candidate_window(
        self,
        seq,
        name: str,
        ops,
        *,
        raw_window=None,
        raw_start=None,
        raw_end=None,
    ) -> FrameRange:
        if raw_window is not None and (
            raw_start is not None or raw_end is not None
        ):
            raise LiveError(
                400,
                "invalid_range",
                "Provide either window or start/end, not both",
            )
        if raw_window is not None:
            return self._resolve_window(seq, name, window=raw_window)
        if raw_start is not None or raw_end is not None:
            for label, value in (("start", raw_start), ("end", raw_end)):
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int)
                ):
                    raise LiveError(
                        400,
                        "invalid_range",
                        f"{label} must be an integer frame",
                    )
            return self._resolve_window(
                seq, name, start=raw_start, end=raw_end
            )
        if seq.duration_frames <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {name} has no timeline frames",
                details={"sequence": name},
            )
        spans, full = _operation_spans(seq, ops)
        if full or not spans:
            return FrameRange(start=0, end=seq.duration_frames)
        start = max(0, min(span.start for span in spans))
        end = min(seq.duration_frames, max(span.end for span in spans))
        if end <= start:
            raise LiveError(
                400,
                "invalid_range",
                "Candidate operations do not affect the sequence window",
            )
        return FrameRange(start=start, end=end)


    def _candidate_public(
        self, record: dict, *, current_revision: int, current_digest: str
    ) -> dict:
        public = _copy(record)
        stale = public.get("status") == "open" and (
            public.get("base_revision") != current_revision
            or public.get("base_digest") != current_digest
        )
        public["stale"] = bool(stale)
        if stale:
            public["stale_reason"] = (
                "project_changed"
                if public.get("base_revision") == current_revision
                else "revision_changed"
            )
        else:
            public["stale_reason"] = None
        public["current_revision"] = current_revision
        public["current_digest"] = current_digest
        cid = public["id"]
        public["media_urls"] = {
            "base": f"/api/desk/candidates/{cid}/media?side=base",
            "candidate": f"/api/desk/candidates/{cid}/media?side=candidate",
        }
        preview = public.get("preview")
        if isinstance(preview, dict):
            preview["stale"] = bool(stale)
            for side in ("base", "candidate"):
                meta = preview.get(side)
                if isinstance(meta, dict):
                    meta["media_url"] = (
                        f"/api/desk/candidates/{cid}/media?side={side}"
                    )
        return public


    def _publish_candidate(
        self,
        action: str,
        record: dict,
        *,
        current_revision: int,
        current_digest: str,
        include_candidate: bool = True,
        **fields,
    ) -> None:
        payload = {
            "action": action,
            "candidate_id": record["id"],
            "version": record["version"],
            "sequence": record["sequence"],
            **fields,
        }
        if include_candidate:
            payload["candidate"] = self._candidate_public(
                record,
                current_revision=current_revision,
                current_digest=current_digest,
            )
        self.hub.publish("candidate", revision=current_revision, **payload)


    def _render_candidate_side(
        self, record: dict, side: str, project, window: FrameRange
    ):
        candidate_id = record["id"]
        version = record["version"]

        def publish_progress(**fields):
            self.hub.publish(
                "candidate",
                revision=self.revision,
                action="progress",
                candidate_id=candidate_id,
                version=version,
                sequence=record["sequence"],
                side=side,
                **fields,
            )

        publish_progress(phase="start", rendered=0, total=window.length)
        directory = self._artifact_path(f"candidates/{candidate_id}")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{side}.mp4"
        temp = directory / f".{side}.{uuid4().hex}.tmp.mp4"
        stats = {"hits": 0, "misses": 0}

        def on_progress(payload):
            publish_progress(
                phase=str(payload.get("phase") or "progress"),
                rendered=payload.get("rendered"),
                total=payload.get("total", window.length),
            )

        try:
            rendered_plan = render_media(
                project,
                record["sequence"],
                temp,
                root=self.root,
                window=window,
                preview=True,
                stats=stats,
                overwrite=True,
                progress=on_progress,
            )
            os.replace(temp, target)
        except Exception as exc:
            try:
                temp.unlink()
            except OSError:
                pass
            return None, f"{type(exc).__name__}: {exc}"
        etag = _sha256_text(
            f"{candidate_id}:{version}:{side}:{window.start}:{window.end}"
        )[:32]
        meta = {
            "file": f"candidates/{candidate_id}/{side}.mp4",
            "bytes": target.stat().st_size,
            "etag": etag,
            "width": rendered_plan.width,
            "height": rendered_plan.height,
            "window": _json_range(window),
            "revision": project.revision,
            "digest": _digest_of_project(project),
            "version": version,
        }
        publish_progress(
            phase="complete", rendered=window.length, total=window.length
        )
        return meta, None


    def _render_candidate_previews(
        self, record: dict, base_project, candidate_project
    ) -> None:
        window = FrameRange(
            start=record["window"]["start"], end=record["window"]["end"]
        )
        preview = {
            "status": "pending",
            "base": None,
            "candidate": None,
            "error": None,
        }
        record["preview"] = preview
        errors = []
        for side, project in (
            ("base", base_project),
            ("candidate", candidate_project),
        ):
            meta, error = self._render_candidate_side(
                record, side, project, window
            )
            if meta is not None:
                preview[side] = meta
            if error:
                errors.append(f"{side}: {error}")
        if errors:
            preview["status"] = "error"
            preview["error"] = "; ".join(errors)
        else:
            preview["status"] = "ready"


    def create_candidate(self, body: dict) -> dict:
        body = _require_mapping(body, "request")
        _unknown_fields(
            body,
            {
                "title",
                "description",
                "operations",
                "expected_revision",
                "window",
                "start",
                "end",
                "sequence",
                "render",
            },
            "candidate",
        )
        render = body.get("render", True)
        if not isinstance(render, bool):
            raise LiveError(400, "invalid_request", "render must be a boolean")
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            expected = body.get("expected_revision")
            if expected is None:
                expected = revision
            else:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                            "reason": "expected_revision_mismatch",
                        },
                    )
            if len(self._candidates) >= MAX_CANDIDATES:
                raise LiveError(
                    409,
                    "limit_exceeded",
                    f"Candidate store is limited to {MAX_CANDIDATES} records",
                )
            if "operations" not in body:
                raise LiveError(
                    400, "invalid_operations", "operations is required"
                )
            ops, ops_json = self._parse_operations(body["operations"])
            name, seq = self._sequence_or_404(project, body.get("sequence"))
            try:
                projected = edit.apply(project, *ops, root=self.root)
            except ValueError as exc:
                raise LiveError(400, "invalid_operations", str(exc)) from exc
            changed = projected != project
            window = self._candidate_window(
                seq,
                name,
                ops,
                raw_window=body.get("window"),
                raw_start=body.get("start"),
                raw_end=body.get("end"),
            )
            kinds = [op.op for op in ops]
            title = self._candidate_title(
                body.get("title"), f"Edit ({', '.join(kinds)})"
            )
            description = self._candidate_description(
                body.get("description"), ""
            )
            candidate_id = f"cand-{uuid4().hex[:12]}"
            while candidate_id in self._candidates:
                candidate_id = f"cand-{uuid4().hex[:12]}"
            record = {
                "format": DESK_CANDIDATE_FORMAT,
                "id": candidate_id,
                "sequence": name,
                "title": title,
                "description": description,
                "version": 1,
                "base_revision": revision,
                "base_digest": digest,
                "expected_revision": expected,
                "operations": ops_json,
                "operation_kinds": kinds,
                "changed": changed,
                "window": _json_range(window),
                "status": "open",
                "accepted_revision": None,
                "accepted_digest": None,
                "resolution": None,
                "created_revision": revision,
                "preview": {
                    "status": "pending" if render else "not_rendered",
                    "base": None,
                    "candidate": None,
                    "error": None,
                },
            }
            self._candidates[candidate_id] = record
            self._save_candidates_file()
            self._publish_candidate(
                "created",
                record,
                current_revision=revision,
                current_digest=digest,
            )
            if render:
                self._render_candidate_previews(record, project, projected)
                self._save_candidates_file()
                self.refresh()
                current_revision = self.revision
                current_digest = self.digest
                action = (
                    "ready"
                    if record["preview"]["status"] == "ready"
                    else "preview_error"
                )
                self._publish_candidate(
                    action,
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                public = self._candidate_public(
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                return {
                    "ok": True,
                    "candidate": public,
                    "revision": current_revision,
                    "digest": current_digest,
                    "event_seq": self.hub.last_seq,
                }
            public = self._candidate_public(
                record,
                current_revision=self.revision,
                current_digest=self.digest,
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": self.revision,
                "digest": self.digest,
                "event_seq": self.hub.last_seq,
            }


    def _fine_tune_candidate(self, candidate_id: str, body: dict) -> dict:
        _unknown_fields(
            body,
            {
                "action",
                "operations",
                "window",
                "start",
                "end",
                "title",
                "description",
                "expected_revision",
                "rebase",
                "render",
                "client_id",
            },
            "candidate",
        )
        if not any(
            field in body
            for field in ("operations", "window", "start", "end", "title", "description")
        ):
            raise LiveError(
                400,
                "invalid_request",
                "fine_tune requires operations, window, title or description",
            )
        rebase = body.get("rebase", False)
        if not isinstance(rebase, bool):
            raise LiveError(400, "invalid_request", "rebase must be a boolean")
        render = body.get("render", True)
        if not isinstance(render, bool):
            raise LiveError(400, "invalid_request", "render must be a boolean")
        client_id = None
        if "client_id" in body:
            client_id = _parse_client_id(body["client_id"])
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            record = self._candidates.get(candidate_id)
            if record is None:
                raise LiveError(
                    404,
                    "candidate_not_found",
                    f"Unknown candidate: {candidate_id}",
                )
            if record.get("status") != "open":
                raise LiveError(
                    409,
                    "candidate_closed",
                    f"Candidate {candidate_id} is {record.get('status')}",
                    details={
                        "candidate_id": candidate_id,
                        "status": record.get("status"),
                        "accepted_revision": record.get("accepted_revision"),
                    },
                )
            expected = body.get("expected_revision")
            if expected is not None:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                            "candidate_id": candidate_id,
                        },
                    )
            stale = (
                record.get("base_revision") != revision
                or record.get("base_digest") != digest
            )
            if stale and not rebase:
                raise LiveError(
                    409,
                    "stale_preview",
                    f"Candidate {candidate_id} is stale; fine-tune with "
                    "rebase=true to preview against the current revision",
                    details={
                        "candidate_id": candidate_id,
                        "base_revision": record.get("base_revision"),
                        "current_revision": revision,
                        "base_digest": record.get("base_digest"),
                        "current_digest": digest,
                        "rebase_required": True,
                    },
                )
            ops_source = (
                body["operations"]
                if "operations" in body
                else record["operations"]
            )
            ops, ops_json = self._parse_operations(ops_source)
            name, seq = self._sequence_or_404(project, record["sequence"])
            try:
                projected = edit.apply(project, *ops, root=self.root)
            except ValueError as exc:
                if stale:
                    raise LiveError(
                        409,
                        "rebase_failed",
                        str(exc),
                        details={
                            "candidate_id": candidate_id,
                            "base_revision": record.get("base_revision"),
                            "current_revision": revision,
                        },
                    ) from exc
                raise LiveError(400, "invalid_operations", str(exc)) from exc
            changed = projected != project
            has_window_fields = any(
                field in body for field in ("window", "start", "end")
            )
            if has_window_fields:
                window = self._candidate_window(
                    seq,
                    name,
                    ops,
                    raw_window=body.get("window"),
                    raw_start=body.get("start"),
                    raw_end=body.get("end"),
                )
            elif "operations" in body:
                window = self._candidate_window(seq, name, ops)
            else:
                window = self._resolve_window(
                    seq,
                    name,
                    window={
                        "start": record["window"]["start"],
                        "end": record["window"]["end"],
                    },
                )
            title = record["title"]
            if "title" in body:
                title = self._candidate_title(body["title"], title)
            description = record["description"]
            if "description" in body:
                description = self._candidate_description(
                    body["description"], description
                )
            record.update(
                {
                    "version": int(record.get("version", 1)) + 1,
                    "base_revision": revision,
                    "base_digest": digest,
                    "expected_revision": revision,
                    "operations": ops_json,
                    "operation_kinds": [op.op for op in ops],
                    "changed": changed,
                    "window": _json_range(window),
                    "title": title,
                    "description": description,
                    "preview": {
                        "status": "pending" if render else "not_rendered",
                        "base": None,
                        "candidate": None,
                        "error": None,
                    },
                }
            )
            if client_id is not None:
                record["last_client_id"] = client_id
            self._save_candidates_file()
            self._publish_candidate(
                "updated",
                record,
                current_revision=revision,
                current_digest=digest,
            )
            if render:
                self._render_candidate_previews(record, project, projected)
                self._save_candidates_file()
                self.refresh()
                current_revision = self.revision
                current_digest = self.digest
                action = (
                    "ready"
                    if record["preview"]["status"] == "ready"
                    else "preview_error"
                )
                self._publish_candidate(
                    action,
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                public = self._candidate_public(
                    record,
                    current_revision=current_revision,
                    current_digest=current_digest,
                )
                return {
                    "ok": True,
                    "candidate": public,
                    "revision": current_revision,
                    "digest": current_digest,
                    "event_seq": self.hub.last_seq,
                }
            public = self._candidate_public(
                record,
                current_revision=self.revision,
                current_digest=self.digest,
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": self.revision,
                "digest": self.digest,
                "event_seq": self.hub.last_seq,
            }


    def _accept_candidate(self, candidate_id: str, body: dict) -> dict:
        _unknown_fields(
            body, {"action", "expected_revision", "client_id"}, "candidate"
        )
        if body.get("expected_revision") is None:
            raise LiveError(
                400,
                "invalid_request",
                "expected_revision is required to accept a candidate",
            )
        expected = body["expected_revision"]
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise LiveError(
                400, "invalid_request", "expected_revision must be an integer"
            )
        client_id = _parse_client_id(body.get("client_id"))
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            record = self._candidates.get(candidate_id)
            if record is None:
                raise LiveError(
                    404,
                    "candidate_not_found",
                    f"Unknown candidate: {candidate_id}",
                )
            if record.get("status") != "open":
                raise LiveError(
                    409,
                    "candidate_closed",
                    f"Candidate {candidate_id} is {record.get('status')}",
                    details={
                        "candidate_id": candidate_id,
                        "status": record.get("status"),
                        "accepted_revision": record.get("accepted_revision"),
                    },
                )
            if expected != revision:
                raise LiveError(
                    409,
                    "revision_conflict",
                    f"Expected revision {expected}, current revision is {revision}",
                    details={
                        "expected_revision": expected,
                        "current_revision": revision,
                        "candidate_id": candidate_id,
                        "base_revision": record.get("base_revision"),
                        "reason": "expected_revision_mismatch",
                    },
                )
            if (
                record.get("base_revision") != revision
                or record.get("base_digest") != digest
            ):
                raise LiveError(
                    409,
                    "stale_preview",
                    f"Candidate {candidate_id} was previewed against revision "
                    f"{record.get('base_revision')}; current revision is {revision}",
                    details={
                        "candidate_id": candidate_id,
                        "base_revision": record.get("base_revision"),
                        "current_revision": revision,
                        "base_digest": record.get("base_digest"),
                        "current_digest": digest,
                        "rebase_required": True,
                    },
                )
            try:
                ops = edit.Batch.validate_python(record["operations"])
            except ValueError as exc:
                raise LiveError(
                    409,
                    "operation_conflict",
                    f"Stored candidate operations no longer validate: {exc}",
                    details={"candidate_id": candidate_id},
                ) from exc
            try:
                committed = self.store.commit(*ops, expected=expected)
            except ConflictError as exc:
                raise LiveError(
                    409,
                    "revision_conflict",
                    str(exc),
                    details={
                        "expected_revision": expected,
                        "candidate_id": candidate_id,
                    },
                ) from exc
            except ValueError as exc:
                raise LiveError(
                    409,
                    "operation_conflict",
                    str(exc),
                    details={
                        "candidate_id": candidate_id,
                        "expected_revision": expected,
                    },
                ) from exc
            self.refresh()
            current_revision = self.revision
            current_digest = self.digest
            record["status"] = "accepted"
            record["accepted_revision"] = committed.revision
            record["accepted_digest"] = _digest_of_project(committed)
            record["resolution"] = {
                "action": "accept",
                "expected_revision": expected,
                "revision": committed.revision,
                "client_id": client_id,
                "changed": bool(record.get("changed")),
            }
            self._save_candidates_file()
            public = self._candidate_public(
                record,
                current_revision=current_revision,
                current_digest=current_digest,
            )
            self.hub.publish(
                "candidate",
                revision=current_revision,
                action="accepted",
                candidate_id=candidate_id,
                version=record["version"],
                sequence=record["sequence"],
                candidate=public,
                committed_revision=committed.revision,
                changed=bool(record.get("changed")),
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": committed.revision,
                "digest": current_digest,
                "changed": bool(record.get("changed")),
                "event_seq": self.hub.last_seq,
            }


    def _reject_candidate(self, candidate_id: str, body: dict) -> dict:
        _unknown_fields(
            body,
            {"action", "reason", "client_id", "expected_revision"},
            "candidate",
        )
        reason = body.get("reason")
        if reason is not None:
            if not isinstance(reason, str) or len(reason) > 500:
                raise LiveError(
                    400,
                    "invalid_request",
                    "reason must be a string of at most 500 characters",
                )
        client_id = _parse_client_id(body.get("client_id"))
        expected = body.get("expected_revision")
        if expected is not None and (
            isinstance(expected, bool) or not isinstance(expected, int)
        ):
            raise LiveError(
                400, "invalid_request", "expected_revision must be an integer"
            )
        with self._render_lock:
            self.refresh()
            _, revision, digest = self._snapshot()
            record = self._candidates.get(candidate_id)
            if record is None:
                raise LiveError(
                    404,
                    "candidate_not_found",
                    f"Unknown candidate: {candidate_id}",
                )
            if record.get("status") != "open":
                raise LiveError(
                    409,
                    "candidate_closed",
                    f"Candidate {candidate_id} is {record.get('status')}",
                    details={
                        "candidate_id": candidate_id,
                        "status": record.get("status"),
                        "accepted_revision": record.get("accepted_revision"),
                    },
                )
            record["status"] = "rejected"
            record["resolution"] = {
                "action": "reject",
                "reason": reason,
                "client_id": client_id,
                "expected_revision": expected,
                "revision": revision,
            }
            self._save_candidates_file()
            public = self._candidate_public(
                record,
                current_revision=revision,
                current_digest=digest,
            )
            self.hub.publish(
                "candidate",
                revision=revision,
                action="rejected",
                candidate_id=candidate_id,
                version=record["version"],
                sequence=record["sequence"],
                candidate=public,
            )
            return {
                "ok": True,
                "candidate": public,
                "revision": revision,
                "digest": digest,
                "event_seq": self.hub.last_seq,
            }


    def candidate_action(self, candidate_id: str, body: dict) -> dict:
        body = _require_mapping(body, "request")
        if not isinstance(candidate_id, str) or not IDENTIFIER.fullmatch(
            candidate_id
        ):
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        action = body.get("action")
        if not isinstance(action, str) or not action:
            raise LiveError(
                400, "invalid_request", "Candidate action is required"
            )
        if action == "accept":
            return self._accept_candidate(candidate_id, body)
        if action == "reject":
            return self._reject_candidate(candidate_id, body)
        if action in ("fine_tune", "fine-tune"):
            return self._fine_tune_candidate(candidate_id, body)
        raise LiveError(
            400,
            "invalid_request",
            "action must be accept, reject or fine_tune",
        )


    def candidate_media(self, candidate_id: str, side: str | None) -> dict:
        if side not in ("base", "candidate"):
            raise LiveError(
                400, "invalid_query", "side must be base or candidate"
            )
        if not isinstance(candidate_id, str) or not IDENTIFIER.fullmatch(
            candidate_id
        ):
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        record = self._candidates.get(candidate_id)
        if record is None:
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        preview = record.get("preview") or {}
        meta = preview.get(side)
        if not isinstance(meta, dict):
            raise LiveError(
                404,
                "preview_not_ready",
                f"Candidate {side} preview is not rendered",
                details={
                    "candidate_id": candidate_id,
                    "side": side,
                    "status": preview.get("status"),
                },
            )
        relative = meta.get("file")
        if not isinstance(relative, str):
            raise LiveError(
                404,
                "preview_not_ready",
                f"Candidate {side} preview is not rendered",
                details={"candidate_id": candidate_id, "side": side},
            )
        try:
            resolved = self._artifact_path(relative).resolve(strict=True)
        except (OSError, LiveError) as exc:
            raise LiveError(
                404,
                "preview_not_ready",
                f"Candidate {side} preview file is missing",
                details={"candidate_id": candidate_id, "side": side},
            ) from exc
        if not resolved.is_relative_to(self.session_dir.resolve()):
            raise LiveError(
                403, "path_escape", "Preview path escapes the session root"
            )
        return {
            "path": resolved,
            "bytes": resolved.stat().st_size,
            "etag": meta["etag"],
            "content_type": "video/mp4",
            "cache_key": f"{candidate_id}:{side}:v{record.get('version', 1)}",
            "sequence": record["sequence"],
            "window": _copy(meta["window"]),
            "revision": meta["revision"],
            "digest": meta["digest"],
            "width": meta.get("width"),
            "height": meta.get("height"),
            "candidate_id": candidate_id,
            "side": side,
            "version": record.get("version", 1),
        }


    def list_candidates(
        self, *, status: str | None = None, sequence: str | None = None
    ) -> dict:
        if status is not None and status not in (
            "open",
            "accepted",
            "rejected",
        ):
            raise LiveError(
                400, "invalid_query", "status must be open, accepted or rejected"
            )
        self.refresh()
        project, revision, digest = self._snapshot()
        name = None
        if sequence is not None:
            name, _ = self._sequence_or_404(project, sequence)
        selected = []
        for record in self._candidates.values():
            if status is not None and record.get("status") != status:
                continue
            if name is not None and record.get("sequence") != name:
                continue
            selected.append(
                self._candidate_public(
                    record,
                    current_revision=revision,
                    current_digest=digest,
                )
            )
        return {
            "format": DESK_CANDIDATES_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name or self.sequence,
            "count": len(selected),
            "candidates": selected,
            "event_seq": self.hub.last_seq,
        }


    def get_candidate(self, candidate_id: str) -> dict:
        if not isinstance(candidate_id, str) or not IDENTIFIER.fullmatch(
            candidate_id
        ):
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        self.refresh()
        _, revision, digest = self._snapshot()
        record = self._candidates.get(candidate_id)
        if record is None:
            raise LiveError(
                404, "candidate_not_found", f"Unknown candidate: {candidate_id}"
            )
        return {
            "ok": True,
            "candidate": self._candidate_public(
                record,
                current_revision=revision,
                current_digest=digest,
            ),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }

