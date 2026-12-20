"""Durable human/agent handoff records for DeskSession."""

from __future__ import annotations

from ..live import (
    LiveError,
    _copy,
)
from ._constants import (
    DESK_HANDOFF_FORMAT,
    DESK_HANDOFFS_FORMAT,
    DESK_PROTOCOL,
    HANDOFF_ID,
    MAX_HANDOFFS,
)
from ._persistence import _parse_client_id, _require_mapping, _unknown_fields, compact_reference


class _DeskHandoffsMixin:
    def _party_doc(self, value, label: str) -> dict:
        if isinstance(value, str):
            ident = value.strip()
            if not ident or len(ident) > 80:
                raise LiveError(
                    400,
                    "invalid_handoff",
                    f"{label} must be a non-empty party id of at most 80 characters",
                )
            role = "agent" if "agent" in ident.lower() else "human"
            return {"id": ident, "role": role, "name": ident}
        if not isinstance(value, dict):
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label} must be a party id or object",
            )
        unknown = sorted(set(value) - {"id", "role", "name"})
        if unknown:
            raise LiveError(
                400,
                "invalid_handoff",
                f"Unknown {label} field(s): " + ", ".join(unknown),
            )
        ident = value.get("id")
        if not isinstance(ident, str) or not ident.strip() or len(ident) > 80:
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label}.id must be a non-empty string of at most 80 characters",
            )
        ident = ident.strip()
        name = value.get("name", ident)
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label}.name must be a non-empty string of at most 120 characters",
            )
        role = value.get("role")
        if role is None:
            role = "agent" if "agent" in f"{ident} {name}".lower() else "human"
        if role not in ("human", "agent", "reviewer", "editor", "other"):
            raise LiveError(
                400,
                "invalid_handoff",
                f"{label}.role must be human, agent, reviewer, editor or other",
            )
        return {"id": ident, "role": role, "name": name.strip()}


    def create_handoff(self, body: dict) -> dict:
        body = _require_mapping(body, "request")
        _unknown_fields(
            body,
            {
                "from",
                "to",
                "note",
                "direction",
                "sequence",
                "frame",
                "playhead",
                "span",
                "annotations",
                "reply_to",
                "client_id",
            },
            "handoff",
        )
        if "from" not in body or "to" not in body:
            raise LiveError(
                400, "invalid_handoff", "Handoff requires from and to parties"
            )
        from_doc = self._party_doc(body["from"], "from")
        to_doc = self._party_doc(body["to"], "to")
        direction = body.get("direction")
        if direction is not None:
            if direction not in ("human_to_agent", "agent_to_human"):
                raise LiveError(
                    400,
                    "invalid_handoff",
                    "direction must be human_to_agent or agent_to_human",
                )
        elif from_doc["role"] == "agent" and to_doc["role"] == "human":
            direction = "agent_to_human"
        elif from_doc["role"] == "human" and to_doc["role"] == "agent":
            direction = "human_to_agent"
        elif to_doc["role"] == "agent":
            direction = "human_to_agent"
        elif from_doc["role"] == "agent":
            direction = "agent_to_human"
        else:
            raise LiveError(
                400,
                "invalid_handoff",
                "direction is required when neither party has a human or agent role",
            )
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > 4000:
            raise LiveError(
                400,
                "invalid_handoff",
                "note must be a string of at most 4000 characters",
            )
        if "client_id" in body:
            _parse_client_id(body["client_id"])
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, body.get("sequence"))
        duration = seq.duration_frames
        frame_raw = body.get("frame")
        playhead_raw = body.get("playhead")
        frame = None
        if frame_raw is not None:
            if isinstance(frame_raw, bool) or not isinstance(frame_raw, int):
                raise LiveError(
                    400, "invalid_frame", "frame must be an integer"
                )
            frame = frame_raw
        if playhead_raw is not None:
            if isinstance(playhead_raw, dict):
                unknown = sorted(set(playhead_raw) - {"frame"})
                if unknown:
                    raise LiveError(
                        400,
                        "invalid_handoff",
                        "Unknown playhead field(s): " + ", ".join(unknown),
                    )
                playhead_frame = playhead_raw.get("frame")
            elif isinstance(playhead_raw, int) and not isinstance(
                playhead_raw, bool
            ):
                playhead_frame = playhead_raw
            else:
                raise LiveError(
                    400,
                    "invalid_frame",
                    "playhead must be a frame integer or object with frame",
                )
            if isinstance(playhead_frame, bool) or not isinstance(
                playhead_frame, int
            ):
                raise LiveError(
                    400, "invalid_frame", "playhead.frame must be an integer"
                )
            if frame is not None and frame != playhead_frame:
                raise LiveError(
                    400,
                    "invalid_frame",
                    "frame and playhead.frame must agree",
                )
            frame = playhead_frame
        if frame is None:
            frame = 0
        if frame < 0 or (duration > 0 and frame >= duration):
            raise LiveError(
                400,
                "frame_out_of_range",
                f"Frame {frame} is outside sequence duration {duration}",
                details={"duration_frames": duration},
            )
        if duration == 0 and frame != 0:
            raise LiveError(
                400,
                "frame_out_of_range",
                "An empty sequence only accepts playhead frame 0",
            )
        playhead_doc = {
            "frame": frame,
            "timecode": seq.timecode(frame),
            "time_seconds": float(frame / seq.fps),
        }
        selection_doc = None
        if duration > 0:
            selection_doc = self.selection(frame=frame, sequence=name)
        span_doc = None
        if "span" in body and body["span"] is not None:
            raw_span = body["span"]
            if not isinstance(raw_span, dict):
                raise LiveError(
                    400,
                    "invalid_span",
                    "span must be an object with start and end",
                )
            unknown = sorted(set(raw_span) - {"start", "end"})
            if unknown:
                raise LiveError(
                    400,
                    "invalid_span",
                    "Unknown span field(s): " + ", ".join(unknown),
                )
            start = raw_span.get("start")
            end = raw_span.get("end")
            for label, value in (("start", start), ("end", end)):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise LiveError(
                        400,
                        "invalid_span",
                        f"span.{label} must be an integer frame",
                    )
            if start < 0 or end <= start or end > duration:
                raise LiveError(
                    400,
                    "invalid_span",
                    "span must satisfy 0 <= start < end <= sequence duration",
                )
            span_doc = {"start": start, "end": end, "length": end - start}
        with self._annotation_lock:
            annotations = self._read_annotations_file()
        annotation_map = {item["id"]: item for item in annotations}
        references = []
        if "annotations" in body:
            raw_ids = body["annotations"]
            if not isinstance(raw_ids, list):
                raise LiveError(
                    400,
                    "invalid_handoff",
                    "annotations must be an array of annotation ids",
                )
            seen = set()
            for value in raw_ids:
                if not isinstance(value, str) or not value:
                    raise LiveError(
                        400,
                        "invalid_handoff",
                        "annotation ids must be non-empty strings",
                    )
                if value in seen:
                    continue
                seen.add(value)
                item = annotation_map.get(value)
                if item is None:
                    raise LiveError(
                        400,
                        "unknown_annotation",
                        f"Unknown annotation: {value}",
                        details={"annotation_id": value},
                    )
                if not item.get("shared"):
                    raise LiveError(
                        400,
                        "annotation_not_shared",
                        f"Annotation {value} is local and has not been shared",
                        details={"annotation_id": value},
                    )
                references.append(compact_reference(item))
        else:
            references = [
                compact_reference(item)
                for item in annotations
                if item.get("shared") and item.get("sequence") == name
            ]
        open_candidates = []
        for candidate in self._candidates.values():
            if candidate.get("status") != "open":
                continue
            if candidate.get("sequence") != name:
                continue
            public = self._candidate_public(
                candidate,
                current_revision=revision,
                current_digest=digest,
            )
            open_candidates.append(
                {
                    "id": public["id"],
                    "title": public.get("title"),
                    "version": public.get("version"),
                    "base_revision": public.get("base_revision"),
                    "changed": public.get("changed"),
                    "operation_kinds": _copy(public.get("operation_kinds", [])),
                    "stale": public.get("stale", False),
                    "window": _copy(public.get("window")),
                    "media_urls": _copy(public.get("media_urls")),
                }
            )
        reply_to = body.get("reply_to")
        if reply_to is not None and not isinstance(reply_to, str):
            raise LiveError(
                400, "invalid_handoff", "reply_to must be a handoff id string"
            )
        with self._handoff_lock:
            records = self._read_handoffs_file()
            if reply_to is not None and not any(
                item.get("id") == reply_to for item in records
            ):
                raise LiveError(
                    400,
                    "unknown_handoff",
                    f"Unknown handoff: {reply_to}",
                )
            if len(records) >= MAX_HANDOFFS:
                raise LiveError(
                    409,
                    "limit_exceeded",
                    f"Handoff store is limited to {MAX_HANDOFFS} records",
                )
            used = []
            for item in records:
                match = HANDOFF_ID.fullmatch(str(item.get("id", "")))
                if match:
                    used.append(int(match.group(1)))
            handoff_id = f"handoff-{max(used, default=0) + 1}"
            record = {
                "format": DESK_HANDOFF_FORMAT,
                "id": handoff_id,
                "sequence": name,
                "direction": direction,
                "from": from_doc,
                "to": to_doc,
                "note": note,
                "reply_to": reply_to,
                "revision": revision,
                "digest": digest,
                "playhead": playhead_doc,
                "selection": selection_doc,
                "span": span_doc,
                "annotations": references,
                "candidates": open_candidates,
            }
            records.append(record)
            self._write_handoffs_file(records)
        self.hub.publish(
            "handoff",
            revision=revision,
            action="created",
            handoff_id=handoff_id,
            direction=direction,
            handoff=_copy(record),
        )
        return {
            "ok": True,
            "handoff": _copy(record),
            "count": len(records),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }


    def list_handoffs(
        self,
        *,
        sequence: str | None = None,
        limit: int | None = None,
        direction: str | None = None,
    ) -> dict:
        if direction is not None and direction not in (
            "human_to_agent",
            "agent_to_human",
        ):
            raise LiveError(
                400,
                "invalid_query",
                "direction must be human_to_agent or agent_to_human",
            )
        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 500
        ):
            raise LiveError(
                400,
                "invalid_query",
                "limit must be an integer between 1 and 500",
            )
        self.refresh()
        project, revision, digest = self._snapshot()
        name = None
        if sequence is not None:
            name, _ = self._sequence_or_404(project, sequence)
        with self._handoff_lock:
            records = self._read_handoffs_file()
        selected = [
            item
            for item in records
            if (name is None or item.get("sequence") == name)
            and (direction is None or item.get("direction") == direction)
        ]
        total = len(selected)
        if limit is not None:
            selected = selected[-limit:]
        copied = _copy(selected)
        return {
            "format": DESK_HANDOFFS_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name or self.sequence,
            "count": len(copied),
            "total": total,
            "handoffs": copied,
            "latest": _copy(copied[-1]) if copied else None,
            "event_seq": self.hub.last_seq,
        }


    def get_handoff(self, handoff_id: str) -> dict:
        if not isinstance(handoff_id, str) or not HANDOFF_ID.fullmatch(
            handoff_id
        ):
            raise LiveError(
                404, "handoff_not_found", f"Unknown handoff: {handoff_id}"
            )
        self.refresh()
        _, revision, digest = self._snapshot()
        with self._handoff_lock:
            records = self._read_handoffs_file()
        record = next(
            (item for item in records if item.get("id") == handoff_id), None
        )
        if record is None:
            raise LiveError(
                404, "handoff_not_found", f"Unknown handoff: {handoff_id}"
            )
        return {
            "ok": True,
            "handoff": _copy(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }

