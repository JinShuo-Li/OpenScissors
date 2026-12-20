"""Opt-in local live preview server for OpenScissors.

The server binds explicitly to a loopback address only, renders preview media
through the existing planner/renderer, serves project revision metadata,
range previews, frames, thumbnails and SSE events, and can optionally relay a
local collaboration broker. Ordinary project editing never requires it.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from uuid import uuid4

from PIL import Image

from .color_management import session_color_metadata
from .media import render as render_media
from .model import Project, Sequence
from .plan import plan
from .store import Store
from .timing import FrameRange
from .video import frames as video_frames

INDEX_FORMAT = "openscissors.live.index/1"
MANIFEST_FORMAT = "openscissors.live.manifest/1"
EVENT_FORMAT = "openscissors.live.event/1"
PROTOCOL = "openscissors.live/1"
MAX_BODY = 1_048_576
KEY_PATTERN = re.compile(r"^[0-9a-f]{24}$")
SESSION_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}


class LiveError(ValueError):
    """Protocol error with an HTTP status, stable code and details."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details or {}

    def payload(self) -> dict:
        error = {"code": self.code, "message": str(self)}
        if self.details:
            error["details"] = self.details
        return {"ok": False, "error": error}


def _copy(data):
    return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _project_digest(project: Project) -> str:
    return hashlib.sha256(project.model_dump_json().encode()).hexdigest()


def _resolve_under(root: Path, relative: str | Path) -> Path:
    root = root.resolve()
    candidate = Path(relative)
    if candidate.is_absolute():
        raise LiveError(400, "path_escape", "Absolute paths are not allowed")
    raw = str(candidate)
    if "\x00" in raw or "\\" in raw:
        raise LiveError(400, "path_escape", "Invalid path characters")
    if any(part in ("", "..") for part in candidate.parts):
        if raw not in (".", ""):
            raise LiveError(400, "path_escape", "Parent path traversal is not allowed")
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise LiveError(403, "path_escape", "Path escapes the project root")
    return resolved


def _json_range(window: FrameRange) -> dict:
    return {"start": window.start, "end": window.end, "length": window.length}


def _sequence_slug(name: str) -> str:
    return _sha256_text(name)[:12]


class EventHub:
    """Bounded in-memory SSE event hub with monotonic sequence numbers."""

    def __init__(self, session_id: str, limit: int = 256):
        self.session_id = session_id
        self._condition = threading.Condition(threading.RLock())
        self._events: deque[dict] = deque(maxlen=limit)
        self._seq = 0
        self._closed = False

    @property
    def last_seq(self) -> int:
        with self._condition:
            return self._seq

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def publish(self, kind: str, *, revision: int | None = None, **fields) -> dict | None:
        with self._condition:
            if self._closed:
                return None
            self._seq += 1
            event = {
                "format": EVENT_FORMAT,
                "seq": self._seq,
                "kind": kind,
                "session_id": self.session_id,
                "revision": revision,
                "data": _copy(fields),
            }
            self._events.append(event)
            self._condition.notify_all()
            return _copy(event)

    def history(
        self,
        after_seq: int = 0,
        kinds: set[str] | None = None,
    ) -> list[dict]:
        with self._condition:
            selected = [
                event for event in self._events if event["seq"] > after_seq
            ]
            if kinds is not None:
                selected = [
                    event for event in selected if event["kind"] in kinds
                ]
            return [_copy(event) for event in selected]

    def wait(
        self, after_seq: int, timeout: float = 0.25
    ) -> tuple[list[dict], bool]:
        with self._condition:
            pending = [
                event for event in self._events if event["seq"] > after_seq
            ]
            if pending or self._closed:
                return [_copy(event) for event in pending], self._closed
            self._condition.wait(timeout)
            pending = [
                event for event in self._events if event["seq"] > after_seq
            ]
            return [_copy(event) for event in pending], self._closed

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class LiveSession:
    """Pinned revision snapshots, caches and render orchestration for live use."""

    def __init__(
        self,
        store: Store,
        *,
        sequence: str = "main",
        session_id: str | None = None,
        root: Path | str | None = None,
        session_dir: Path | str | None = None,
        default_window: FrameRange | dict | None = None,
        collab_broker=None,
    ):
        self.store = store
        self.sequence = sequence
        self.root = Path(root or store.path.parent).resolve()
        if session_id is None:
            session_id = uuid4().hex
        if not isinstance(session_id, str) or not SESSION_PATTERN.fullmatch(
            session_id
        ):
            raise ValueError(
                "session_id must contain only letters, digits, underscores "
                "or hyphens"
            )
        self.session_id = session_id
        if session_dir is None:
            self.session_dir = self.root / ".osc" / "live" / session_id
        else:
            candidate = Path(session_dir)
            if not candidate.is_absolute():
                candidate = self.root / candidate
            self.session_dir = candidate.resolve()
        if not self.session_dir.is_relative_to(self.root):
            raise ValueError("session_dir must stay inside the project root")
        if self.session_dir == self.root:
            raise ValueError("session_dir must be a subdirectory of the project root")
        self.default_window = (
            None
            if default_window is None
            else (
                default_window
                if isinstance(default_window, FrameRange)
                else FrameRange.model_validate(default_window)
            )
        )
        self.collab_broker = collab_broker
        self.hub = EventHub(session_id)
        self._state_lock = threading.RLock()
        self._render_lock = threading.RLock()
        self._project = self.store.load()
        self._revision = self._project.revision
        self._digest = _project_digest(self._project)
        self._previews: dict[str, dict] = {}
        self._frames: dict[str, dict] = {}
        self._thumbnails: dict[str, dict] = {}
        self._stats = {
            "preview_cache": {"hits": 0, "misses": 0},
            "frame_cache": {"hits": 0, "misses": 0},
            "thumbnail_cache": {"hits": 0, "misses": 0},
            "renderer_cache": {"hits": 0, "misses": 0},
        }
        self._last_preview: dict | None = None
        self._watcher_error: str | None = None

    @property
    def revision(self) -> int:
        with self._state_lock:
            return self._revision

    @property
    def digest(self) -> str:
        with self._state_lock:
            return self._digest

    def _require_sequence(self, project: Project, name: str) -> Sequence:
        try:
            return project.sequence(name)
        except ValueError as exc:
            raise LiveError(
                404,
                "unknown_sequence",
                f"Unknown sequence: {name}",
                details={"sequence": name},
            ) from exc

    def _resolve_window(
        self,
        sequence: Sequence,
        sequence_name: str,
        start=None,
        end=None,
        window=None,
    ) -> FrameRange:
        if window is not None and (start is not None or end is not None):
            raise LiveError(
                400,
                "invalid_range",
                "Provide either window or start/end, not both",
            )
        if window is not None:
            try:
                parsed = FrameRange.model_validate(window)
            except ValueError as exc:
                raise LiveError(
                    400, "invalid_range", f"Invalid range: {exc}"
                ) from exc
            start, end = parsed.start, parsed.end
        elif (
            start is None
            and end is None
            and self.default_window is not None
            and sequence_name == self.sequence
        ):
            start, end = self.default_window.start, self.default_window.end
        duration = sequence.duration_frames
        if duration <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {sequence_name} has no timeline frames",
                details={"sequence": sequence_name},
            )
        if start is None:
            start = 0
        if end is None:
            end = duration
        for label, value in (("start", start), ("end", end)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise LiveError(
                    400,
                    "invalid_range",
                    f"{label} must be an integer frame",
                )
        if start < 0:
            raise LiveError(400, "invalid_range", "start must be non-negative")
        if end <= start:
            raise LiveError(400, "invalid_range", "end must be greater than start")
        if end > duration:
            raise LiveError(
                400,
                "invalid_range",
                f"end {end} exceeds sequence duration {duration}",
                details={"duration_frames": duration},
            )
        try:
            return FrameRange(start=start, end=end)
        except ValueError as exc:
            raise LiveError(400, "invalid_range", str(exc)) from exc

    def refresh(self) -> dict:
        with self._state_lock:
            project = self.store.load()
            digest = _project_digest(project)
            old_revision = self._revision
            old_digest = self._digest
            changed = project.revision != old_revision or digest != old_digest
            self._project = project
            self._revision = project.revision
            self._digest = digest
        info = {
            "revision": project.revision,
            "digest": digest,
            "previous_revision": old_revision,
            "previous_digest": old_digest,
            "changed": changed,
        }
        if changed:
            event = self.hub.publish(
                "revision",
                revision=project.revision,
                previous_revision=old_revision,
                digest=digest,
                previous_digest=old_digest,
                changed=True,
            )
            if event is not None:
                info["event_seq"] = event["seq"]
        return info

    def record_watcher_error(self, error: Exception):
        self._watcher_error = f"{type(error).__name__}: {error}"

    def _snapshot(self) -> tuple[Project, int, str]:
        with self._state_lock:
            return self._project, self._revision, self._digest

    def _stats_snapshot(self) -> dict:
        with self._state_lock:
            return _copy(self._stats)

    def _artifact_path(self, relative: str) -> Path:
        return _resolve_under(self.session_dir, relative)

    def _preview_key(
        self, digest: str, sequence_name: str, window: FrameRange
    ) -> str:
        raw = f"{digest}:{sequence_name}:{window.start}:{window.end}"
        return hashlib.sha256(raw.encode()).hexdigest()[:24]

    def _range_request(self, sequence_name: str, window: FrameRange) -> dict:
        return {
            "sequence": sequence_name,
            "start": window.start,
            "end": window.end,
        }

    def _render_url(self) -> str:
        return "/api/render"

    def _media_url(
        self,
        sequence_name: str,
        window: FrameRange,
        key: str,
    ) -> str:
        query = urlencode(
            {
                "sequence": sequence_name,
                "start": window.start,
                "end": window.end,
                "key": key,
            }
        )
        return f"/api/media?{query}"

    def _preview_public(self, meta: dict | None, key: str) -> dict:
        if meta is None:
            return {
                "ready": False,
                "cache_key": key,
                "reused": False,
                "renderer": None,
            }
        public = {
            field: _copy(meta[field])
            for field in (
                "key",
                "sequence",
                "window",
                "start",
                "end",
                "revision",
                "digest",
                "file",
                "bytes",
                "width",
                "height",
                "reused",
                "renderer",
                "force",
            )
            if field in meta
        }
        public["ready"] = True
        public["cache_key"] = meta["key"]
        public["media_url"] = meta.get(
            "media_url",
            self._media_url(
                meta["sequence"],
                FrameRange(start=meta["start"], end=meta["end"]),
                meta["key"],
            ),
        )
        public["render_url"] = self._render_url()
        return public

    def _collaboration_summary(self) -> dict:
        enabled = self.collab_broker is not None
        return {
            "enabled": enabled,
            "transport": "local-loopback-http" if enabled else None,
            "state_url": "/api/collab/state" if enabled else None,
            "submit_url": "/api/collab" if enabled else None,
            "events_url": "/api/collab/events" if enabled else None,
            "limits": [
                "single-host local session broker",
                "no authentication or TLS; loopback only",
                "not a distributed CRDT",
            ],
        }

    def index(self) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        with self._state_lock:
            stats = _copy(self._stats)
            defaults = (
                None
                if self.default_window is None
                else _json_range(self.default_window)
            )
        seq = self._require_sequence(project, self.sequence)
        tracks = []
        for track in seq.tracks:
            track_doc = track.model_dump(mode="json")
            clips = track_doc.pop("clips", [])
            track_doc["clip_count"] = len(clips)
            tracks.append(track_doc)
        return {
            "format": INDEX_FORMAT,
            "protocol": PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": self.sequence,
            "sequences": [item.id for item in project.sequences],
            "duration_frames": seq.duration_frames,
            "width": seq.width,
            "height": seq.height,
            "fps": float(seq.fps),
            "loopback_only": True,
            "opt_in_server": True,
            "editing_required": False,
            "mcp_listener_added": False,
            "default_window": defaults,
            "capabilities": {
                "preview": True,
                "range_preview": True,
                "frames": True,
                "thumbnails": True,
                "sse": True,
                "hot_reload": True,
                "frame_stepping": True,
                "loop_playback": True,
                "cache_reuse": True,
                "collaboration": self.collab_broker is not None,
                "editing_independent": True,
            },
            "endpoints": {
                "index": "/api/index",
                "manifest": "/api/manifest",
                "render": "/api/render",
                "media": "/api/media",
                "frame": "/api/frame/{frame}",
                "thumbnail": "/api/thumbnail/{frame}",
                "events": "/api/events",
                "collaboration_state": "/api/collab/state"
                if self.collab_broker is not None
                else None,
                "collaboration_submit": "/api/collab"
                if self.collab_broker is not None
                else None,
                "collaboration_events": "/api/collab/events"
                if self.collab_broker is not None
                else None,
            },
            "state": {
                "revision": revision,
                "digest": digest,
                "sequence": self.sequence,
                "duration_frames": seq.duration_frames,
                "width": seq.width,
                "height": seq.height,
                "fps": float(seq.fps),
                "markers": [m.model_dump(mode="json") for m in seq.markers],
                "protected": [p.model_dump(mode="json") for p in seq.protected],
                "tracks": tracks,
                "project": project.model_dump(mode="json"),
            },
            "cache": {"stats": stats},
            "collaboration": self._collaboration_summary(),
            "security": {
                "host": "loopback-only",
                "path_scoping": "project-root",
                "external_assets": False,
            },
        }

    def _clock_info(self, sequence: Sequence, window: FrameRange) -> dict:
        return {
            "fps": float(sequence.fps),
            "frame_rate": str(sequence.fps),
            "sample_rate": sequence.sample_rate,
            "duration_frames": sequence.duration_frames,
            "frame_duration_seconds": float(1 / sequence.fps),
            "start_seconds": float(window.start / sequence.fps),
            "end_seconds": float(window.end / sequence.fps),
            "start_timecode": sequence.timecode(window.start),
            "end_timecode": sequence.timecode(window.end - 1),
            "sample_at_start": sequence.sample_at(window.start),
            "sample_at_end": sequence.sample_at(window.end),
        }

    def manifest(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
    ) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        sequence_name = sequence or self.sequence
        seq = self._require_sequence(project, sequence_name)
        range_obj = self._resolve_window(
            seq, sequence_name, start=start, end=end, window=window
        )
        preview_plan = plan(seq, range_obj)
        key = self._preview_key(digest, sequence_name, range_obj)
        with self._state_lock:
            meta = self._previews.get(key)
            if meta is not None and not Path(meta["path"]).is_file():
                meta = None
            preview = self._preview_public(meta, key)
            stats = _copy(self._stats)
            last_event_seq = self.hub.last_seq
        full_range = FrameRange(start=0, end=seq.duration_frames)
        request = self._range_request(sequence_name, range_obj)
        preview["render_request"] = request
        preview["render_url"] = self._render_url()
        preview["frames_url_template"] = (
            f"/api/frame/{{frame}}?sequence={quote(sequence_name)}"
        )
        preview["thumbnail_url_template"] = (
            f"/api/thumbnail/{{frame}}?sequence={quote(sequence_name)}&w={{width}}"
        )
        preview["media_url"] = self._media_url(sequence_name, range_obj, key)
        preview["url"] = preview["media_url"]
        encoded_seq = quote(sequence_name)
        manifest_query = urlencode(
            {"sequence": sequence_name, "start": range_obj.start, "end": range_obj.end}
        )
        try:
            color_metadata = session_color_metadata(
                project, self.root, sequence=sequence_name
            )
        except Exception as exc:  # pragma: no cover - defensive diagnostics path
            color_metadata = {
                "available": False,
                "automatic_transform": False,
                "error": str(exc),
            }
        tracks = []
        for track in seq.tracks:
            doc = track.model_dump(mode="json")
            doc.pop("_internal", None)
            tracks.append(doc)
        return {
            "format": MANIFEST_FORMAT,
            "protocol": PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": sequence_name,
            "sequences": [item.id for item in project.sequences],
            "window": _json_range(range_obj),
            "plan": preview_plan.model_dump(mode="json"),
            "clock": self._clock_info(seq, range_obj),
            "playback": {
                "mode": "full" if range_obj == full_range else "range",
                "loop": True,
                "step": 1,
                "slider": True,
                "start_frame": range_obj.start,
                "end_frame": range_obj.end,
                "frame_count": range_obj.length,
                "frame_duration_seconds": float(1 / seq.fps),
                "fps": float(seq.fps),
                "manifest_url": f"/api/manifest?{manifest_query}",
                "frame_url_template": (
                    f"/api/frame/{{frame}}?sequence={encoded_seq}"
                ),
                "thumbnail_url_template": (
                    f"/api/thumbnail/{{frame}}?sequence={encoded_seq}&w={{width}}"
                ),
                "events_url": "/api/events",
                "controls": {
                    "step_forward": 1,
                    "step_back": 1,
                    "loop": True,
                    "scrub": True,
                },
            },
            "preview": preview,
            "tracks": tracks,
            "markers": [m.model_dump(mode="json") for m in seq.markers],
            "protected": [p.model_dump(mode="json") for p in seq.protected],
            "cache": {
                "stats": stats,
                "preview": {
                    "key": key,
                    "ready": preview["ready"],
                    "reused": preview["reused"],
                    "renderer": preview.get("renderer"),
                },
                "frames": stats["frame_cache"],
                "thumbnails": stats["thumbnail_cache"],
                "renderer": stats["renderer_cache"],
            },
            "managed_color": color_metadata,
            "collaboration": self._collaboration_summary(),
            "event_seq": last_event_seq,
            "loopback_only": True,
        }

    def render_preview(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        force: bool = False,
    ) -> dict:
        if not isinstance(force, bool):
            raise LiveError(400, "invalid_request", "force must be a boolean")
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            sequence_name = sequence or self.sequence
            seq = self._require_sequence(project, sequence_name)
            range_obj = self._resolve_window(
                seq, sequence_name, start=start, end=end, window=window
            )
            key = self._preview_key(digest, sequence_name, range_obj)
            with self._state_lock:
                existing = self._previews.get(key)
                if existing is not None and not Path(existing["path"]).is_file():
                    existing = None
                if existing is not None and not force:
                    self._stats["preview_cache"]["hits"] += 1
                    existing["reused"] = True
                    existing["force"] = False
                    meta = _copy(existing)
                    meta["path"] = existing["path"]
                    self._last_preview = {
                        "key": key,
                        "revision": revision,
                        "reused": True,
                    }
                else:
                    meta = None
            if meta is not None:
                self.hub.publish(
                    "render",
                    revision=revision,
                    sequence=sequence_name,
                    window=_json_range(range_obj),
                    cache_key=key,
                    digest=digest,
                    reused=True,
                    force=False,
                    media_url=meta.get("media_url"),
                    renderer=meta.get("renderer"),
                )
                public = self._preview_public(meta, key)
                public["render_request"] = self._range_request(
                    sequence_name, range_obj
                )
                return public
            with self._state_lock:
                self._stats["preview_cache"]["misses"] += 1
            previews_dir = self._artifact_path("previews")
            previews_dir.mkdir(parents=True, exist_ok=True)
            target = self._artifact_path("previews") / f"{key}.mp4"
            temp = target.with_name(f".{key}.{uuid4().hex}.tmp.mp4")
            render_stats = {"hits": 0, "misses": 0}
            total = range_obj.length
            self.hub.publish(
                "progress",
                revision=revision,
                sequence=sequence_name,
                window=_json_range(range_obj),
                cache_key=key,
                digest=digest,
                phase="start",
                rendered=0,
                total=total,
            )

            def on_progress(payload):
                self.hub.publish(
                    "progress",
                    revision=revision,
                    sequence=sequence_name,
                    window=_json_range(range_obj),
                    cache_key=key,
                    digest=digest,
                    phase=payload.get("phase"),
                    rendered=payload.get("rendered"),
                    total=payload.get("total", total),
                )

            try:
                rendered_plan = render_media(
                    project,
                    sequence_name,
                    temp,
                    root=self.root,
                    window=range_obj,
                    preview=True,
                    stats=render_stats,
                    overwrite=True,
                    progress=on_progress,
                )
                os.replace(temp, target)
            except Exception:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
            renderer_stats = {
                "hits": int(render_stats.get("hits", 0)),
                "misses": int(render_stats.get("misses", 0)),
            }
            media_url = self._media_url(sequence_name, range_obj, key)
            meta = {
                "key": key,
                "sequence": sequence_name,
                "window": _json_range(range_obj),
                "start": range_obj.start,
                "end": range_obj.end,
                "revision": revision,
                "digest": digest,
                "path": str(target),
                "file": f"previews/{target.name}",
                "bytes": target.stat().st_size,
                "width": rendered_plan.width,
                "height": rendered_plan.height,
                "reused": False,
                "force": force,
                "renderer": renderer_stats,
                "media_url": media_url,
            }
            with self._state_lock:
                self._previews[key] = meta
                self._stats["renderer_cache"]["hits"] += renderer_stats["hits"]
                self._stats["renderer_cache"]["misses"] += renderer_stats["misses"]
                self._last_preview = {
                    "key": key,
                    "revision": revision,
                    "reused": False,
                }
                meta_copy = _copy({k: v for k, v in meta.items() if k != "path"})
            self.hub.publish(
                "progress",
                revision=revision,
                sequence=sequence_name,
                window=_json_range(range_obj),
                cache_key=key,
                digest=digest,
                phase="complete",
                rendered=total,
                total=total,
            )
            self.hub.publish(
                "render",
                revision=revision,
                sequence=sequence_name,
                window=_json_range(range_obj),
                cache_key=key,
                digest=digest,
                reused=False,
                force=force,
                media_url=media_url,
                bytes=meta_copy["bytes"],
                width=meta_copy["width"],
                height=meta_copy["height"],
                renderer=renderer_stats,
            )
            public = self._preview_public(meta, key)
            public["render_request"] = self._range_request(sequence_name, range_obj)
            return public

    def media_lookup(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        key: str | None = None,
    ) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        sequence_name = sequence or self.sequence
        seq = self._require_sequence(project, sequence_name)
        if key is not None:
            if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
                raise LiveError(400, "invalid_cache_key", "Invalid preview cache key")
            with self._state_lock:
                meta = self._previews.get(key)
            if meta is None or not Path(meta["path"]).is_file():
                raise LiveError(
                    404,
                    "preview_not_found",
                    "Preview artifact is not cached for that key",
                    details={"cache_key": key},
                )
            if sequence is not None and sequence != meta["sequence"]:
                raise LiveError(
                    400,
                    "invalid_request",
                    "Preview key belongs to another sequence",
                )
            return self._media_info(meta)
        range_obj = self._resolve_window(
            seq, sequence_name, start=start, end=end, window=window
        )
        current_key = self._preview_key(digest, sequence_name, range_obj)
        with self._state_lock:
            meta = self._previews.get(current_key)
            stale = any(
                item["sequence"] == sequence_name
                and item["start"] == range_obj.start
                and item["end"] == range_obj.end
                and item["digest"] != digest
                for item in self._previews.values()
            )
        if meta is None or not Path(meta["path"]).is_file():
            request = self._range_request(sequence_name, range_obj)
            raise LiveError(
                404,
                "render_required",
                "No preview is cached for the current revision and range",
                details={
                    "revision": revision,
                    "digest": digest,
                    "sequence": sequence_name,
                    "window": _json_range(range_obj),
                    "cache_key": current_key,
                    "stale": stale,
                    "render_url": self._render_url(),
                    "render_request": request,
                },
            )
        return self._media_info(meta)

    def _media_info(self, meta: dict) -> dict:
        path = Path(meta["path"])
        # Defense in depth: never serve a path outside the session directory.
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise LiveError(
                404, "preview_not_found", "Preview artifact is missing"
            ) from exc
        if not resolved.is_relative_to(self.session_dir.resolve()):
            raise LiveError(403, "path_escape", "Preview path escapes session root")
        size = resolved.stat().st_size
        return {
            "path": resolved,
            "bytes": size,
            "etag": meta["key"],
            "content_type": "video/mp4",
            "cache_key": meta["key"],
            "sequence": meta["sequence"],
            "window": _copy(meta["window"]),
            "revision": meta["revision"],
            "digest": meta["digest"],
            "width": meta.get("width"),
            "height": meta.get("height"),
            "reused": meta.get("reused", False),
            "renderer": _copy(meta.get("renderer")),
        }

    def frame_artifact(self, frame: int, *, sequence: str | None = None) -> dict:
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            sequence_name = sequence or self.sequence
            seq = self._require_sequence(project, sequence_name)
            if isinstance(frame, bool) or not isinstance(frame, int):
                raise LiveError(400, "invalid_frame", "frame must be an integer")
            if frame < 0 or frame >= seq.duration_frames:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {frame} is outside sequence duration {seq.duration_frames}",
                    details={"duration_frames": seq.duration_frames},
                )
            key = _sha256_text(f"{digest}:{sequence_name}:{frame}")[:24]
            slug = _sequence_slug(sequence_name)
            with self._state_lock:
                existing = self._frames.get(key)
                if existing is not None and not Path(existing["path"]).is_file():
                    existing = None
                if existing is not None:
                    self._stats["frame_cache"]["hits"] += 1
                    meta = _copy(existing)
                    meta["path"] = existing["path"]
                    meta["reused"] = True
                else:
                    meta = None
            if meta is None:
                payload, renderer_stats = self._render_frame_payload(
                    project, seq, sequence_name, frame, revision, digest
                )
                frames_dir = self._artifact_path("frames")
                frames_dir.mkdir(parents=True, exist_ok=True)
                target = frames_dir / f"{digest[:16]}_{slug}_{frame}.png"
                temp = target.with_name(
                    f".{target.name}.{uuid4().hex}.tmp.png"
                )
                try:
                    target_payload = payload
                    temp.write_bytes(target_payload)
                    os.replace(temp, target)
                except Exception:
                    try:
                        temp.unlink()
                    except OSError:
                        pass
                    raise
                etag = hashlib.sha256(payload).hexdigest()
                meta = {
                    "key": key,
                    "sequence": sequence_name,
                    "frame": frame,
                    "revision": revision,
                    "digest": digest,
                    "path": str(target),
                    "file": f"frames/{target.name}",
                    "bytes": len(payload),
                    "width": seq.width,
                    "height": seq.height,
                    "reused": False,
                    "renderer": renderer_stats,
                    "etag": etag,
                }
                with self._state_lock:
                    self._frames[key] = meta
                    self._stats["frame_cache"]["misses"] += 1
                    self._stats["renderer_cache"]["hits"] += renderer_stats["hits"]
                    self._stats["renderer_cache"]["misses"] += renderer_stats[
                        "misses"
                    ]
            data = Path(meta["path"]).read_bytes()
            etag = meta.get("etag") or hashlib.sha256(data).hexdigest()
            self.hub.publish(
                "frame",
                revision=meta["revision"],
                sequence=sequence_name,
                frame=frame,
                cache_key=key,
                digest=meta["digest"],
                reused=meta["reused"],
                etag=etag,
            )
            return {
                "data": data,
                "path": meta["path"],
                "content_type": "image/png",
                "etag": etag,
                "cache_key": key,
                "frame": frame,
                "sequence": sequence_name,
                "width": meta["width"],
                "height": meta["height"],
                "revision": meta["revision"],
                "digest": meta["digest"],
                "reused": meta["reused"],
                "renderer": _copy(meta.get("renderer")),
            }

    def _render_frame_payload(
        self,
        project: Project,
        seq: Sequence,
        sequence_name: str,
        frame: int,
        revision: int,
        digest: str,
    ):
        stats = {"hits": 0, "misses": 0}
        window = FrameRange(start=frame, end=frame + 1)
        iterator = video_frames(
            project, seq, window, self.root, preview=True, stats=stats
        )
        try:
            raw = next(iterator)
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
        expected = seq.width * seq.height * 3
        if len(raw) != expected:
            raise LiveError(
                500,
                "frame_size_mismatch",
                f"Renderer returned {len(raw)} bytes, expected {expected}",
            )
        image = Image.frombytes("RGB", (seq.width, seq.height), raw)
        target = io.BytesIO()
        image.save(target, format="PNG")
        renderer_stats = {
            "hits": int(stats.get("hits", 0)),
            "misses": int(stats.get("misses", 0)),
        }
        return target.getvalue(), renderer_stats

    def frame_png(self, frame: int, *, sequence: str | None = None) -> bytes:
        return self.frame_artifact(frame, sequence=sequence)["data"]

    def thumbnail_artifact(
        self,
        frame: int,
        *,
        sequence: str | None = None,
        width: int = 320,
    ) -> dict:
        if isinstance(width, bool) or not isinstance(width, int):
            raise LiveError(400, "invalid_width", "width must be an integer")
        if width < 1 or width > 4096:
            raise LiveError(
                400,
                "invalid_width",
                "width must be between 1 and 4096 pixels",
            )
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            sequence_name = sequence or self.sequence
            seq = self._require_sequence(project, sequence_name)
            if isinstance(frame, bool) or not isinstance(frame, int):
                raise LiveError(400, "invalid_frame", "frame must be an integer")
            if frame < 0 or frame >= seq.duration_frames:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {frame} is outside sequence duration {seq.duration_frames}",
                    details={"duration_frames": seq.duration_frames},
                )
            key = _sha256_text(
                f"{digest}:{sequence_name}:{frame}:{width}"
            )[:24]
            slug = _sequence_slug(sequence_name)
            with self._state_lock:
                existing = self._thumbnails.get(key)
                if existing is not None and not Path(existing["path"]).is_file():
                    existing = None
                if existing is not None:
                    self._stats["thumbnail_cache"]["hits"] += 1
                    meta = _copy(existing)
                    meta["path"] = existing["path"]
                    meta["reused"] = True
                else:
                    meta = None
            if meta is None:
                base = self.frame_artifact(frame, sequence=sequence_name)
                with Image.open(io.BytesIO(base["data"])) as image:
                    src_width, src_height = image.size
                    new_height = max(1, round(src_height * width / src_width))
                    resized = image.resize(
                        (width, new_height), Image.Resampling.LANCZOS
                    )
                    buffer = io.BytesIO()
                    resized.save(buffer, format="PNG")
                    payload = buffer.getvalue()
                thumbs_dir = self._artifact_path("thumbnails")
                thumbs_dir.mkdir(parents=True, exist_ok=True)
                target = thumbs_dir / (
                    f"{digest[:16]}_{slug}_{frame}_{width}.png"
                )
                temp = target.with_name(
                    f".{target.name}.{uuid4().hex}.tmp.png"
                )
                try:
                    temp.write_bytes(payload)
                    os.replace(temp, target)
                except Exception:
                    try:
                        temp.unlink()
                    except OSError:
                        pass
                    raise
                etag = hashlib.sha256(payload).hexdigest()
                meta = {
                    "key": key,
                    "sequence": sequence_name,
                    "frame": frame,
                    "width": width,
                    "height": new_height,
                    "source_width": src_width,
                    "source_height": src_height,
                    "revision": revision,
                    "digest": digest,
                    "path": str(target),
                    "file": f"thumbnails/{target.name}",
                    "bytes": len(payload),
                    "reused": False,
                    "etag": etag,
                }
                with self._state_lock:
                    self._thumbnails[key] = meta
                    self._stats["thumbnail_cache"]["misses"] += 1
            data = Path(meta["path"]).read_bytes()
            etag = meta.get("etag") or hashlib.sha256(data).hexdigest()
            self.hub.publish(
                "thumbnail",
                revision=meta["revision"],
                sequence=sequence_name,
                frame=frame,
                width=width,
                cache_key=key,
                digest=meta["digest"],
                reused=meta["reused"],
                etag=etag,
            )
            return {
                "data": data,
                "path": meta["path"],
                "content_type": "image/png",
                "etag": etag,
                "cache_key": key,
                "frame": frame,
                "sequence": sequence_name,
                "width": meta["width"],
                "height": meta["height"],
                "source_width": meta.get("source_width"),
                "source_height": meta.get("source_height"),
                "revision": meta["revision"],
                "digest": meta["digest"],
                "reused": meta["reused"],
            }

    def thumbnail_png(
        self,
        frame: int,
        *,
        sequence: str | None = None,
        width: int = 320,
    ) -> bytes:
        return self.thumbnail_artifact(
            frame, sequence=sequence, width=width
        )["data"]

    def close(self):
        self.hub.close()


def _collab_http_status(result: dict) -> int:
    if result.get("ok"):
        return 200
    code = (result.get("error") or {}).get("code")
    if code == "invalid_request":
        return 400
    if code in {
        "revision_conflict",
        "lock_conflict",
        "ownership_conflict",
        "session_closed",
    }:
        return 409
    return 400


def _collab_handle_broker(broker, request: dict) -> dict:
    try:
        result = broker.handle(request)
    except ValueError as exc:
        return {
            "ok": False,
            "error": {"code": "invalid_request", "message": str(exc)},
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": {"code": "io_error", "message": str(exc)},
        }
    if not isinstance(result, dict):
        return {
            "ok": False,
            "error": {
                "code": "invalid_response",
                "message": "Collaboration broker returned a non-object response",
            },
        }
    return result


class _LiveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

    def __init__(self, address, handler, live):
        self.live = live
        super().__init__(address, handler)


class _LiveHTTPServerV6(_LiveHTTPServer):
    address_family = socket.AF_INET6


def _loopback_host(host: str) -> str:
    if not isinstance(host, str) or not host:
        raise ValueError("Live preview host must be an explicit loopback address")
    if host == "localhost":
        return "127.0.0.1"
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "Live preview host must be 127.0.0.1, ::1 or localhost"
        ) from exc
    if not parsed.is_loopback:
        raise ValueError("Live preview server binds to loopback addresses only")
    return str(parsed)


def _host_header_is_loopback(host: str | None) -> bool:
    if not host or any(
        character in host for character in "@/\\?# \t\r\n"
    ):
        return False
    try:
        parsed = urlsplit("//" + host)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    if not hostname:
        return False
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _parse_query(raw: str) -> dict[str, str]:
    try:
        parsed = parse_qs(raw, keep_blank_values=True, strict_parsing=False)
    except ValueError as exc:
        raise LiveError(400, "invalid_query", str(exc)) from exc
    result = {}
    for key, values in parsed.items():
        if len(values) != 1:
            raise LiveError(
                400, "invalid_query", f"Duplicate query parameter: {key}"
            )
        result[key] = values[0]
    return result


def _require_query(query: dict[str, str], allowed: set[str]):
    unknown = set(query) - allowed
    if unknown:
        raise LiveError(
            400,
            "invalid_query",
            "Unknown query parameter(s): " + ", ".join(sorted(unknown)),
        )


def _query_int(query: dict[str, str], name: str) -> int | None:
    if name not in query:
        return None
    value = query[name]
    if not re.fullmatch(r"-?\d+", value):
        raise LiveError(
            400, "invalid_query", f"Query parameter {name} must be an integer"
        )
    return int(value)


def _body_int(data: dict, name: str) -> int | None:
    if name not in data or data[name] is None:
        return None
    value = data[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise LiveError(
            400, "invalid_request", f"{name} must be an integer frame"
        )
    return value


def _reject_json_constant(value: str):
    raise ValueError(f"Non-finite JSON value is not allowed: {value}")


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for part in header.split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.startswith('"') and token.endswith('"') and len(token) >= 2:
            token = token[1:-1]
        if token == etag:
            return True
    return False


_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenScissors Live Preview</title>
<style>
body { font-family: system-ui, sans-serif; margin: 1.5rem; background: #111; color: #eee; }
main { max-width: 980px; margin: auto; }
.row { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; margin: .5rem 0; }
input, button { padding: .35rem .5rem; background: #222; color: #eee; border: 1px solid #555; }
button { cursor: pointer; }
video, img { max-width: 100%; background: #000; border: 1px solid #333; }
#status { white-space: pre-wrap; font-family: monospace; color: #9cf; }
#log { white-space: pre-wrap; font-family: monospace; font-size: .8rem; max-height: 12rem; overflow: auto; background: #181818; padding: .5rem; }
</style>
</head>
<body>
<main>
<h1>OpenScissors Live Preview</h1>
<div id="status">loading...</div>
<div class="row">
  <label>Start <input id="start" type="number" min="0" value="0"></label>
  <label>End <input id="end" type="number" min="1"></label>
  <button id="manifest">Load range</button>
  <button id="render">Render range</button>
</div>
<div class="row">
  <button id="prev">Step -1</button>
  <button id="next">Step +1</button>
  <label>Frame <input id="frame" type="number" min="0" value="0"></label>
  <button id="show-frame">Show frame</button>
  <button id="show-thumb">Show thumbnail</button>
  <label><input id="loop" type="checkbox" checked> Loop</label>
</div>
<video id="media" controls preload="metadata"></video>
<div><img id="thumb" alt="frame preview" hidden></div>
<h3>Events</h3>
<div id="log"></div>
</main>
<script>
const $ = id => document.getElementById(id);
let manifest = null;
function status(text) { $('status').textContent = text; }
async function json(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error((data.error && data.error.message) || response.statusText);
  return data;
}
async function loadManifest() {
  const p = new URLSearchParams();
  if ($('start').value !== '') p.set('start', $('start').value);
  if ($('end').value !== '') p.set('end', $('end').value);
  manifest = await json('/api/manifest?' + p.toString());
  status(JSON.stringify({revision: manifest.revision, window: manifest.window,
    preview: manifest.preview.ready, cache: manifest.cache.stats}, null, 2));
  $('end').value = manifest.window.end;
  $('frame').max = manifest.window.end - 1;
  if (manifest.preview.ready) $('media').src = manifest.preview.media_url + '&t=' + Date.now();
  return manifest;
}
$('manifest').onclick = () => loadManifest().catch(error => status(String(error)));
$('render').onclick = async () => {
  try {
    const body = {start: Number($('start').value), end: Number($('end').value)};
    const preview = await json('/api/render', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    status(JSON.stringify(preview, null, 2));
    await loadManifest();
  } catch (error) { status(String(error)); }
};
$('show-frame').onclick = () => {
  const frame = Number($('frame').value);
  $('thumb').hidden = false;
  $('thumb').src = '/api/frame/' + frame + '?t=' + Date.now();
};
$('show-thumb').onclick = () => {
  const frame = Number($('frame').value);
  $('thumb').hidden = false;
  $('thumb').src = '/api/thumbnail/' + frame + '?w=480&t=' + Date.now();
};
$('prev').onclick = () => { $('frame').value = Math.max(0, Number($('frame').value) - 1); $('show-frame').click(); };
$('next').onclick = () => { $('frame').value = Number($('frame').value) + 1; $('show-frame').click(); };
const events = new EventSource('/api/events?since=0');
for (const kind of ['hello', 'revision', 'render', 'progress']) {
  events.addEventListener(kind, event => {
    $('log').textContent = kind + ' ' + event.data + '\\n' + $('log').textContent.slice(0, 4000);
    if (kind === 'revision') loadManifest().catch(error => status(String(error)));
  });
}
loadManifest().catch(error => status(String(error)));
</script>
</body>
</html>
"""


class _LiveHandler(BaseHTTPRequestHandler):
    server_version = "OpenScissorsLive/1"
    sys_version = ""

    def log_message(self, format, *args):
        return

    @property
    def live(self):
        return self.server.live

    @property
    def session(self) -> LiveSession:
        return self.server.live.session

    def _security_headers(self, *, no_store: bool = True):
        for key, value in NO_STORE_HEADERS.items():
            if key == "Cache-Control" and not no_store:
                continue
            self.send_header(key, value)

    def _send_json(self, status: int, payload: dict, *, head: bool = False, headers=None):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self._security_headers()
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        *,
        head: bool = False,
        etag: str | None = None,
        headers=None,
    ):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if etag:
            self.send_header("ETag", f'"{etag}"')
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self._security_headers()
        self.end_headers()
        if not head:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_error(self, error: LiveError, *, head: bool = False, extra_headers=None):
        payload = error.payload()
        if extra_headers is None:
            self._send_json(error.status, payload, head=head)
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf8")
            self.send_response(error.status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in extra_headers.items():
                self.send_header(key, value)
            self._security_headers()
            self.end_headers()
            if not head:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

    def _send_media(self, info: dict, *, head: bool = False):
        path: Path = info["path"]
        total = int(info["bytes"])
        etag = str(info["etag"])
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Accept-Ranges", "bytes")
            self._security_headers()
            self.end_headers()
            return
        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        use_range = range_header is not None and (
            if_range is None or _etag_matches(if_range, etag)
        )
        status = 200
        start = 0
        end = total - 1
        if use_range:
            spec = range_header.strip()
            valid = spec.startswith("bytes=") and "," not in spec
            payload = spec[6:].strip() if valid else ""
            if valid and payload.startswith("-"):
                suffix_text = payload[1:]
                if suffix_text.isdigit():
                    suffix = int(suffix_text)
                    if suffix <= 0 or total == 0:
                        valid = False
                    else:
                        start = max(0, total - suffix)
                        end = total - 1
                else:
                    valid = False
            elif valid and "-" in payload:
                left, right = payload.split("-", 1)
                if left.isdigit() and (right == "" or right.isdigit()):
                    start = int(left)
                    end = total - 1 if right == "" else int(right)
                    if total == 0 or start >= total or end < start:
                        valid = False
                    else:
                        end = min(end, total - 1)
                else:
                    valid = False
            else:
                valid = False
            if not valid:
                self._send_error(
                    LiveError(
                        416,
                        "invalid_range",
                        "Requested byte range is not satisfiable",
                    ),
                    head=head,
                    extra_headers={"Content-Range": f"bytes */{total}"},
                )
                return
            status = 206
        length = max(0, end - start + 1) if total else 0
        self.send_response(status)
        self.send_header("Content-Type", info["content_type"])
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", f'"{etag}"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self._security_headers()
        self.end_headers()
        if head or length == 0:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _parse_path_and_query(self):
        parsed = urlsplit(self.path)
        try:
            decoded = unquote(parsed.path, errors="strict")
        except UnicodeDecodeError as exc:
            raise LiveError(400, "invalid_path", "Path is not valid UTF-8") from exc
        if "\x00" in decoded or "\\" in decoded:
            raise LiveError(400, "invalid_path", "Invalid path characters")
        if any(segment == ".." for segment in decoded.split("/")):
            raise LiveError(400, "path_escape", "Parent path traversal is not allowed")
        return decoded, _parse_query(parsed.query)

    def _read_json_body(self) -> dict:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise LiveError(
                400, "content_length_required", "Content-Length header is required"
            )
        try:
            length = int(length_header)
        except ValueError as exc:
            raise LiveError(
                400, "invalid_content_length", "Invalid Content-Length"
            ) from exc
        if length < 0:
            raise LiveError(400, "invalid_content_length", "Invalid Content-Length")
        if length > MAX_BODY:
            raise LiveError(
                413,
                "payload_too_large",
                f"Request body exceeds {MAX_BODY} bytes",
            )
        content_type = self.headers.get("Content-Type", "")
        if content_type and "json" not in content_type.lower():
            raise LiveError(
                415, "unsupported_media_type", "Content-Type must be application/json"
            )
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise LiveError(400, "incomplete_body", "Request body is incomplete")
        try:
            text = raw.decode("utf8")
            data = json.loads(text, parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise LiveError(
                400, "invalid_json", f"Invalid JSON body: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise LiveError(
                400, "invalid_json", "JSON request body must be an object"
            )
        return data

    def _serve_sse(self, query: dict[str, str], *, collab: bool = False):
        since_header = self.headers.get("Last-Event-ID")
        query_since = None
        if "since" in query:
            raw = query["since"]
            if not re.fullmatch(r"\d+", raw):
                raise LiveError(
                    400, "invalid_query", "since must be a non-negative integer"
                )
            query_since = int(raw)
        header_since = None
        if since_header is not None:
            stripped = since_header.strip()
            if not re.fullmatch(r"\d+", stripped):
                raise LiveError(
                    400,
                    "invalid_query",
                    "Last-Event-ID must be a non-negative integer",
                )
            header_since = int(stripped)
        if collab:
            kinds = {"collab"}
            _require_query(query, {"since"})
        else:
            _require_query(query, {"since", "kinds"})
            kinds = None
            if "kinds" in query:
                parsed_kinds = {
                    item.strip() for item in query["kinds"].split(",") if item.strip()
                }
                if not parsed_kinds:
                    raise LiveError(
                        400, "invalid_query", "kinds must name at least one event kind"
                    )
                kinds = parsed_kinds
        self.session.refresh()
        hub = self.session.hub
        explicit_since = (
            header_since if header_since is not None else query_since
        )
        since = hub.last_seq if explicit_since is None else explicit_since
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._security_headers(no_store=False)
        self.end_headers()
        hello = {
            "session_id": self.session.session_id,
            "revision": self.session.revision,
            "digest": self.session.digest,
            "event_seq": hub.last_seq,
            "since": since,
            "collab": collab,
        }
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.write(
                (
                    "event: hello\n"
                    f"data: {json.dumps(hello, ensure_ascii=False)}\n\n"
                ).encode()
            )
            self.wfile.flush()
            last_seq = since
            heartbeat = max(0.1, float(self.live.sse_heartbeat))
            next_heartbeat = time.monotonic() + heartbeat
            while True:
                pending, closed = hub.wait(last_seq, timeout=0.25)
                if pending:
                    largest = max(event["seq"] for event in pending)
                    for event in pending:
                        if kinds is not None and event["kind"] not in kinds:
                            continue
                        data = json.dumps(
                            event, ensure_ascii=False, allow_nan=False
                        )
                        self.wfile.write(
                            (
                                f"id: {event['seq']}\n"
                                f"event: {event['kind']}\n"
                                f"data: {data}\n\n"
                            ).encode()
                        )
                    self.wfile.flush()
                    last_seq = max(last_seq, largest)
                if closed and not pending:
                    break
                if closed:
                    continue
                if not pending:
                    now = time.monotonic()
                    if now >= next_heartbeat:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        next_heartbeat = now + heartbeat
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _handle_get(self, path: str, query: dict[str, str], *, head: bool = False):
        if path == "/":
            _require_query(query, set())
            data = _INDEX_HTML.encode("utf8")
            self._send_bytes(
                200,
                data,
                "text/html; charset=utf-8",
                head=head,
                headers={
                    "Content-Security-Policy": (
                        "default-src 'self'; script-src 'unsafe-inline'; "
                        "style-src 'unsafe-inline'; img-src 'self' data:; "
                        "media-src 'self'; connect-src 'self'"
                    )
                },
            )
            return
        if path == "/api/index":
            _require_query(query, set())
            self._send_json(200, self.session.index(), head=head)
            return
        if path == "/api/manifest":
            _require_query(query, {"sequence", "start", "end"})
            data = self.session.manifest(
                start=_query_int(query, "start"),
                end=_query_int(query, "end"),
                sequence=query.get("sequence"),
            )
            self._send_json(200, data, head=head)
            return
        if path == "/api/media":
            _require_query(query, {"sequence", "start", "end", "key"})
            info = self.session.media_lookup(
                start=_query_int(query, "start"),
                end=_query_int(query, "end"),
                sequence=query.get("sequence"),
                key=query.get("key"),
            )
            self._send_media(info, head=head)
            return
        frame_match = re.fullmatch(r"/api/frame/(\d+)", path)
        if frame_match:
            _require_query(query, {"sequence"})
            frame = int(frame_match.group(1))
            artifact = self.session.frame_artifact(
                frame, sequence=query.get("sequence")
            )
            if _etag_matches(self.headers.get("If-None-Match"), artifact["etag"]):
                self.send_response(304)
                self.send_header("ETag", f'"{artifact["etag"]}"')
                self._security_headers()
                self.end_headers()
                return
            self._send_bytes(
                200,
                artifact["data"],
                artifact["content_type"],
                head=head,
                etag=artifact["etag"],
            )
            return
        thumb_match = re.fullmatch(r"/api/thumbnail/(\d+)", path)
        if thumb_match:
            _require_query(query, {"sequence", "w"})
            frame = int(thumb_match.group(1))
            width_text = query.get("w", "320")
            if not re.fullmatch(r"\d+", width_text):
                raise LiveError(
                    400, "invalid_query", "Thumbnail width w must be an integer"
                )
            artifact = self.session.thumbnail_artifact(
                frame, sequence=query.get("sequence"), width=int(width_text)
            )
            if _etag_matches(self.headers.get("If-None-Match"), artifact["etag"]):
                self.send_response(304)
                self.send_header("ETag", f'"{artifact["etag"]}"')
                self._security_headers()
                self.end_headers()
                return
            self._send_bytes(
                200,
                artifact["data"],
                artifact["content_type"],
                head=head,
                etag=artifact["etag"],
            )
            return
        if path == "/api/events":
            if head:
                raise LiveError(405, "method_not_allowed", "Use GET for SSE")
            self._serve_sse(query)
            return
        if path == "/api/collab/state":
            _require_query(query, set())
            if self.session.collab_broker is None:
                raise LiveError(
                    404,
                    "collaboration_disabled",
                    "No collaboration broker is attached to this live server",
                )
            result = self.live.handle_collab({"action": "snapshot"})
            status = _collab_http_status(result)
            self._send_json(status, result, head=head)
            return
        if path == "/api/collab/events":
            if head:
                raise LiveError(405, "method_not_allowed", "Use GET for SSE")
            if self.session.collab_broker is None:
                raise LiveError(
                    404,
                    "collaboration_disabled",
                    "No collaboration broker is attached to this live server",
                )
            self._serve_sse(query, collab=True)
            return
        if path in ("/api/render", "/api/collab"):
            raise LiveError(
                405,
                "method_not_allowed",
                "Use POST for this endpoint",
            )
        raise LiveError(404, "not_found", f"Unknown endpoint: {path}")

    def _handle_post(self, path: str, query: dict[str, str]):
        if path == "/api/render":
            _require_query(query, set())
            data = self._read_json_body()
            allowed = {"sequence", "start", "end", "force"}
            unknown = set(data) - allowed
            if unknown:
                raise LiveError(
                    400,
                    "invalid_request",
                    "Unknown request field(s): " + ", ".join(sorted(unknown)),
                )
            force = data.get("force", False)
            if not isinstance(force, bool):
                raise LiveError(400, "invalid_request", "force must be a boolean")
            result = self.session.render_preview(
                start=_body_int(data, "start"),
                end=_body_int(data, "end"),
                sequence=data.get("sequence"),
                force=force,
            )
            self._send_json(200, result)
            return
        if path == "/api/collab":
            _require_query(query, set())
            if self.session.collab_broker is None:
                raise LiveError(
                    404,
                    "collaboration_disabled",
                    "No collaboration broker is attached to this live server",
                )
            request = self._read_json_body()
            result = self.live.handle_collab(request)
            self._send_json(_collab_http_status(result), result)
            return
        known_get = {
            "/",
            "/api/index",
            "/api/manifest",
            "/api/media",
            "/api/events",
            "/api/collab/state",
            "/api/collab/events",
        }
        if (
            path in known_get
            or re.fullmatch(r"/api/frame/\d+", path)
            or re.fullmatch(r"/api/thumbnail/\d+", path)
        ):
            raise LiveError(405, "method_not_allowed", "Use GET for this endpoint")
        raise LiveError(404, "not_found", f"Unknown endpoint: {path}")

    def _dispatch(self, method: str):
        head = method == "HEAD"
        if not _host_header_is_loopback(self.headers.get("Host")):
            self._send_error(
                LiveError(
                    403,
                    "invalid_host",
                    "Requests must use a loopback Host header",
                )
            )
            return
        try:
            path, query = self._parse_path_and_query()
            if method in ("GET", "HEAD"):
                self._handle_get(path, query, head=head)
            elif method == "POST":
                self._handle_post(path, query)
            else:
                raise LiveError(
                    405,
                    "method_not_allowed",
                    "Unsupported HTTP method",
                )
        except LiveError as exc:
            self._send_error(exc, head=head)
        except (ValueError, TypeError) as exc:
            self._send_error(
                LiveError(400, "invalid_request", str(exc)), head=head
            )
        except Exception:
            self._send_error(
                LiveError(500, "internal_error", "Internal preview server error"),
                head=head,
            )

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")


class LiveServer:
    """Loopback-only preview server with a background revision watcher."""

    session_class = LiveSession
    handler_class = _LiveHandler

    def __init__(
        self,
        store: Store,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        sequence: str = "main",
        root: Path | str | None = None,
        session_dir: Path | str | None = None,
        default_window: FrameRange | dict | None = None,
        poll_interval: float = 0.1,
        collab_broker=None,
        session_id: str | None = None,
        sse_heartbeat: float = 15.0,
    ):
        self.store = store
        self.host = _loopback_host(host)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer between 0 and 65535")
        self.bind_port = port
        self.port: int | None = None
        if not isinstance(poll_interval, (int, float)) or poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self.poll_interval = float(poll_interval)
        if not isinstance(sse_heartbeat, (int, float)) or sse_heartbeat <= 0:
            raise ValueError("sse_heartbeat must be positive")
        self.sse_heartbeat = float(sse_heartbeat)
        self.session = self.session_class(
            store,
            sequence=sequence,
            session_id=session_id,
            root=root,
            session_dir=session_dir,
            default_window=default_window,
            collab_broker=collab_broker,
        )
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._httpd = None
        self._thread: threading.Thread | None = None
        self._watcher: threading.Thread | None = None
        self._started = False
        self._stopped = False
        self._collab_subscribed = False
        self._collab_unsubscribe = None
        self.watcher_error: str | None = None

    @property
    def url(self) -> str:
        if self.port is None:
            raise RuntimeError("Server has not been started")
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def stopped(self) -> bool:
        return self._stopped

    def _attach_collab(self):
        broker = self.session.collab_broker
        subscribe = getattr(broker, "subscribe", None)
        if not callable(subscribe):
            return

        def listener(event):
            try:
                self.session.hub.publish(
                    "collab",
                    revision=self.session.revision,
                    action=event.get("kind"),
                    event=_copy(event),
                    ok=True,
                )
                if event.get("kind") in {
                    "operation_applied",
                    "undo_applied",
                    "redo_applied",
                    "external_change",
                }:
                    self.session.refresh()
            except Exception:
                pass

        unsubscribe = subscribe(listener)
        if callable(unsubscribe):
            self._collab_unsubscribe = unsubscribe
            self._collab_subscribed = True
        elif subscribe is not None and not hasattr(broker, "session"):
            self._collab_subscribed = True

    def handle_collab(self, request: dict) -> dict:
        broker = self.session.collab_broker
        if broker is None:
            raise LiveError(
                404,
                "collaboration_disabled",
                "No collaboration broker is attached to this live server",
            )
        result = _collab_handle_broker(broker, request)
        try:
            self.session.refresh()
        except Exception:
            pass
        if not self._collab_subscribed:
            action = request.get("action") if isinstance(request, dict) else None
            self.session.hub.publish(
                "collab",
                revision=self.session.revision,
                action=action,
                ok=bool(result.get("ok")),
                summary=True,
                response_revision=result.get("revision"),
                error=(result.get("error") or {}).get("code")
                if isinstance(result, dict)
                else None,
            )
        return result

    def start(self) -> LiveServer:
        if self._stopped:
            raise RuntimeError("LiveServer cannot be restarted after stop")
        if self._started:
            return self
        try:
            self.session.refresh()
        except OSError:
            pass
        server_cls = _LiveHTTPServerV6 if ":" in self.host else _LiveHTTPServer
        try:
            httpd = server_cls(
                (self.host, self.bind_port), self.handler_class, self
            )
        except OSError:
            self.session.close()
            self._stopped = True
            self._done_event.set()
            raise
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._started = True
        self._attach_collab()
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"openscissors-live-http-{self.port}",
            daemon=True,
        )
        self._watcher = threading.Thread(
            target=self._watch,
            name=f"openscissors-live-watch-{self.port}",
            daemon=True,
        )
        self._thread.start()
        self._watcher.start()
        return self

    def _watch(self):
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.session.refresh()
                self.watcher_error = None
            except Exception as exc:
                self.watcher_error = f"{type(exc).__name__}: {exc}"
                self.session.record_watcher_error(exc)

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()
        try:
            self.session.hub.publish(
                "shutdown",
                revision=self.session.revision,
                reason="server_stopped",
            )
        except Exception:
            pass
        self.session.close()
        httpd = self._httpd
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if self._watcher is not None:
            self._watcher.join(timeout=2.0)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        unsub = self._collab_unsubscribe
        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass
            self._collab_unsubscribe = None
        self._done_event.set()

    close = stop

    def wait(self):
        self._done_event.wait()

    def __enter__(self) -> LiveServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False


def add_commands(commands):
    """Register the optional `live` CLI command on an argparse subparsers object."""
    cli = commands.add_parser(
        "live",
        help="Serve an opt-in loopback-only live preview over HTTP/SSE",
    )
    cli.add_argument("--sequence", default="main")
    cli.add_argument("--host", default="127.0.0.1", help="Loopback host (127.0.0.1 or ::1)")
    cli.add_argument("--port", type=int, default=0)
    cli.add_argument("--range", dest="window", nargs=2, type=int, metavar=("START", "END"))
    cli.add_argument("--session-dir", type=Path)
    cli.add_argument("--session-id")
    cli.add_argument("--poll-interval", type=float, default=0.1)
    cli.add_argument("--collab-log", type=Path)
    cli.add_argument("--collab-session-id")
    return cli


def execute(store: Store, args) -> dict:
    """Run the live server until interrupted; intended for CLI wiring."""
    collab_broker = None
    collab_log = getattr(args, "collab_log", None)
    if collab_log is not None:
        from .collab import FileCollabBroker

        collab_broker = FileCollabBroker(
            store.path,
            collab_log,
            session_id=getattr(args, "collab_session_id", None),
            root=store.path.parent,
        )
    window = None
    raw_window = getattr(args, "window", None)
    if raw_window is not None:
        window = FrameRange(start=raw_window[0], end=raw_window[1])
    server = LiveServer(
        store,
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 0),
        sequence=getattr(args, "sequence", "main"),
        session_dir=getattr(args, "session_dir", None),
        session_id=getattr(args, "session_id", None),
        default_window=window,
        poll_interval=getattr(args, "poll_interval", 0.1),
        collab_broker=collab_broker,
    )
    server.start()
    try:
        while not server.stopped and server._thread is not None:
            server._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return {
        "url": server.url,
        "stopped": True,
        "session_id": server.session.session_id,
    }
