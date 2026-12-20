"""Core LiveSession managing revision state, windowing, and SSE refresh."""

import hashlib
import threading
from pathlib import Path
from uuid import uuid4

from ..model import Project, Sequence
from ..store import Store
from ..timing import FrameRange
from ._protocol import (
    INDEX_FORMAT,
    PROTOCOL,
    SESSION_PATTERN,
    EventHub,
    LiveError,
    _copy,
    _json_range,
    _project_digest,
    _resolve_under,
)
from ._session_media import _LiveMediaMixin


class LiveSession(_LiveMediaMixin):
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


    def close(self):
        self.hub.close()

