"""Chunked and distributed rendering with a persisted JSON worker protocol.

The coordinator owns a small JSON job store. Workers register, claim one
frame-aligned chunk at a time under a lease, report progress, and complete or
fail the chunk. Expired leases are reclaimed deterministically. Local workers
render through the existing `media.render` pipeline into a content-addressed,
fingerprinted chunk cache and assembly re-encodes the lossless chunks into the
final H.264/AAC deliverable with a single FFmpeg concat/filter pass.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

from filelock import FileLock

from .model import Project, Sequence
from .timing import FrameRange

PROTOCOL_VERSION = "openscissors.worker-protocol/1"
JOB_FORMAT = "openscissors.render-job/1"
WORKER_FORMAT = "openscissors.worker/1"
ADAPTER_CONTRACT = "openscissors.worker-adapter/1"
RENDERER_FINGERPRINT = "openscissors-worker-renderer/1:ffv1-bgr0-pcmf32le"
COMPARE_FORMAT = "openscissors.render-compare/1"
DEFAULT_LEASE_SECONDS = 30.0
DEFAULT_MAX_ATTEMPTS = 3
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$")
_CHUNK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SENSITIVE_ENV = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "API_KEY",
    "APIKEY",
    "PRIVATE_KEY",
    "ACCESS_KEY",
    "AUTH",
    "SESSION",
    "COOKIE",
)
_SENSITIVE_METADATA = (
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "authorization",
    "auth",
    "private_key",
    "access_key",
    "session",
    "cookie",
)
_SAFE_ENV_KEYS = {
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
}


class WorkerError(ValueError):
    code = "worker_error"

    def __init__(self, message: str, *, code: str | None = None, details: dict | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        self.details = details or {}

    def as_dict(self) -> dict:
        payload = {"code": self.code, "message": str(self)}
        if self.details:
            payload["details"] = self.details
        return payload


def _safe_public_metadata(value: Any, *, path: str = "metadata") -> Any:
    """Remove secret-like keys recursively and reject non-finite JSON values."""
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            name = str(key)
            if any(fragment in name.lower() for fragment in _SENSITIVE_METADATA):
                continue
            result[name] = _safe_public_metadata(item, path=f"{path}.{name}")
        return result
    if isinstance(value, (list, tuple)):
        return [_safe_public_metadata(item, path=path) for item in value]
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise WorkerError("Non-finite value in worker metadata", code="invalid_request")
        return value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise WorkerError(
        f"Unsupported metadata value at {path}: {type(value).__name__}",
        code="invalid_request",
    )


def _jsonable(value: Any, label: str = "value") -> Any:
    safe = _safe_public_metadata(value, path=label)
    try:
        json.dumps(safe, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise WorkerError(f"{label} is not JSON serializable") from exc
    return safe


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    temp = tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(text)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    except BaseException:
        try:
            os.unlink(temp.name)
        except OSError:
            pass
        raise


def safe_relative_path(value: str | Path, *, label: str = "path") -> str:
    """Validate a relative POSIX path with no traversal, drive or empty pieces."""
    if not isinstance(value, (str, Path)):
        raise WorkerError(f"Invalid {label}", code="invalid_path")
    text = str(value)
    if not text:
        raise WorkerError(f"Empty {label}", code="invalid_path")
    if "\x00" in text or "\n" in text or "\r" in text:
        raise WorkerError(f"Control character in {label}", code="invalid_path")
    if "\\" in text:
        raise WorkerError(f"Backslashes are not allowed in {label}", code="invalid_path")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise WorkerError(f"Absolute {label} is not allowed", code="invalid_path")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise WorkerError(f"Unsafe {label}: {text}", code="invalid_path")
    return "/".join(parts)


def scoped_path(base: Path | str, relative: str | Path, *, label: str = "path", must_exist: bool = False) -> Path:
    """Resolve `relative` under `base`, refusing symlink and traversal escapes."""
    root = Path(base).resolve()
    rel = safe_relative_path(relative, label=label)
    candidate = (root / rel).resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise WorkerError(f"{label} escapes its root: {relative}", code="path_escape") from exc
    if must_exist and not candidate.exists():
        raise FileNotFoundError(f"Missing {label}: {candidate}")
    return candidate


def _validate_job_id(value: Any) -> str:
    if not isinstance(value, str) or not _JOB_ID_RE.fullmatch(value):
        raise WorkerError("Invalid job ID", code="invalid_job_id")
    return value


def _validate_worker_id(value: Any) -> str:
    if not isinstance(value, str) or not _WORKER_ID_RE.fullmatch(value):
        raise WorkerError("Invalid worker ID", code="invalid_worker_id")
    return value


def _validate_chunk_id(value: Any) -> str:
    if not isinstance(value, str) or not _CHUNK_ID_RE.fullmatch(value):
        raise WorkerError("Invalid chunk ID", code="invalid_chunk_id")
    return value


def _validate_lease(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkerError("Lease must be a positive number", code="invalid_request")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        raise WorkerError("Lease must be a positive finite number", code="invalid_request")
    return number


def sanitized_environment(
    source: Mapping[str, str] | None = None,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal environment without secret-looking variables.

    The result is suitable for launching worker or cloud helper processes. Only
    an allowlist of process/locale/locator variables is inherited; any key with
    a secret, token, password, credential, auth or session fragment is dropped
    even when passed explicitly in `extra`.
    """
    base = os.environ if source is None else source
    result: dict[str, str] = {}
    for key, value in base.items():
        name = str(key)
        upper = name.upper()
        if name in _SAFE_ENV_KEYS and not any(fragment in upper for fragment in _SENSITIVE_ENV):
            result[name] = str(value)
    if extra is not None:
        for key, value in extra.items():
            name = str(key)
            upper = name.upper()
            if any(fragment in upper for fragment in _SENSITIVE_ENV):
                continue
            result[name] = str(value)
    return dict(sorted(result.items()))


# ---------------------------------------------------------------------------
# Chunk planning


def _transition_regions(seq: Sequence) -> list[tuple[int, int]]:
    regions: list[tuple[int, int]] = []
    for track in seq.tracks:
        for clip in track.clips:
            if clip.transition is None:
                continue
            frames = clip.transition.frames
            left = frames // 2
            right = frames - left
            regions.append((clip.span.start - left, clip.span.start + right))
    for transition in seq.transitions:
        frames = transition.transition.frames
        left = frames // 2
        right = frames - left
        regions.append((transition.at - left, transition.at + right))
    return regions


def _safe_cut(target: int, lower: int, upper: int, regions: list[tuple[int, int]]) -> int:
    if lower > upper:
        return max(lower, min(target, upper))
    clamped = max(lower, min(target, upper))
    candidates = [clamped]
    # Prefer a nearby boundary outside the interior of any transition window.
    for frame in range(max(lower, clamped - 64), min(upper, clamped + 64) + 1):
        if frame == clamped:
            continue
        if all(not (start < frame < end) for start, end in regions):
            candidates.append(frame)
    safe = [
        frame
        for frame in candidates
        if all(not (start < frame < end) for start, end in regions)
    ]
    pool = safe or candidates
    return min(pool, key=lambda frame: (abs(frame - clamped), frame))


def split_chunks(
    sequence: Sequence,
    *,
    chunks: int | None = None,
    chunk_frames: int | None = None,
    window: FrameRange | None = None,
    avoid_transitions: bool = True,
) -> list[FrameRange]:
    """Partition a sequence into positive frame-aligned half-open windows.

    Windows are absolute timeline frames suitable for `media.render(window=...)`.
    When `avoid_transitions` is set, interior split points are moved outside
    clip-transition and group-transition windows when a nearby boundary exists.
    """
    if chunks is not None and chunk_frames is not None:
        raise ValueError("Specify either chunks or chunk_frames, not both")
    if window is not None:
        limit = FrameRange.model_validate(window)
        if limit.end > sequence.duration_frames:
            raise ValueError("Chunk window exceeds sequence duration")
    else:
        if sequence.duration_frames <= 0:
            raise ValueError("Cannot split an empty sequence into render chunks")
        limit = FrameRange(start=0, end=sequence.duration_frames)
    total = limit.length
    if chunks is None:
        if chunk_frames is None:
            chunks = 1
        else:
            if isinstance(chunk_frames, bool) or not isinstance(chunk_frames, int) or chunk_frames <= 0:
                raise ValueError("chunk_frames must be a positive integer")
            chunks = (total + chunk_frames - 1) // chunk_frames
    if isinstance(chunks, bool) or not isinstance(chunks, int) or chunks <= 0:
        raise ValueError("chunks must be a positive integer")
    if chunks > total:
        raise ValueError("Cannot create more chunks than timeline frames")
    if chunks == 1:
        return [limit]
    if chunk_frames is not None:
        targets = [limit.start + index * chunk_frames for index in range(1, chunks)]
    else:
        targets = [limit.start + (index * total) // chunks for index in range(1, chunks)]
    regions = _transition_regions(sequence) if avoid_transitions else []
    boundaries: list[int] = []
    previous = limit.start
    for index, target in enumerate(targets):
        remaining = len(targets) - index - 1
        lower = previous + 1
        upper = limit.end - 1 - remaining
        if lower > upper:
            raise ValueError("Chunk boundaries cannot be made strictly increasing")
        if regions:
            boundary = _safe_cut(target, lower, upper, regions)
        else:
            boundary = max(lower, min(target, upper))
        boundaries.append(boundary)
        previous = boundary
    spans = []
    start = limit.start
    for boundary in [*boundaries, limit.end]:
        spans.append(FrameRange(start=start, end=boundary))
        start = boundary
    return spans


def project_fingerprint(project: Project) -> str:
    payload = project.model_dump(mode="json")
    return _sha256_text(_canonical_json(payload))


def chunk_cache_key(
    project: Project,
    sequence: str,
    span: FrameRange,
    *,
    renderer: str = RENDERER_FINGERPRINT,
) -> str:
    payload = {
        "renderer": renderer,
        "project": project_fingerprint(project),
        "sequence": sequence,
        "window": [span.start, span.end],
    }
    return _sha256_text(_canonical_json(payload))


def plan_chunks(
    project: Project,
    sequence: str = "main",
    *,
    chunks: int | None = None,
    chunk_frames: int | None = None,
    window: FrameRange | None = None,
    avoid_transitions: bool = True,
) -> list[dict]:
    seq = project.sequence(sequence)
    spans = split_chunks(
        seq,
        chunks=chunks,
        chunk_frames=chunk_frames,
        window=window,
        avoid_transitions=avoid_transitions,
    )
    fingerprint = project_fingerprint(project)
    return [
        {
            "id": f"c{index:04d}",
            "index": index,
            "span": span.model_dump(mode="json"),
            "frames": span.length,
            "cache_key": chunk_cache_key(project, sequence, span),
            "project_fingerprint": fingerprint,
        }
        for index, span in enumerate(spans)
    ]


# ---------------------------------------------------------------------------
# Coordinator and JSON protocol


def _parse_window(window: Any) -> dict | None:
    if window is None:
        return None
    if isinstance(window, FrameRange):
        return window.model_dump(mode="json")
    try:
        return FrameRange.model_validate(window).model_dump(mode="json")
    except Exception as exc:
        raise WorkerError("Invalid render window", code="invalid_window") from exc


def _chunk_needs_retry(chunk: dict, job: dict) -> bool:
    attempts = int(chunk.get("attempts", 0))
    limit = int(chunk.get("max_attempts", job.get("max_attempts", DEFAULT_MAX_ATTEMPTS)))
    return attempts < limit


def _reconcile_job(job: dict, now: float) -> bool:
    changed = False
    max_attempts = int(job.get("max_attempts", DEFAULT_MAX_ATTEMPTS))
    for chunk in job.get("chunks", []):
        if chunk.get("status") != "claimed":
            continue
        expires = chunk.get("lease_expires")
        if expires is None or now <= expires:
            continue
        chunk.setdefault("history", []).append(
            {
                "event": "lease_expired",
                "worker": chunk.get("claimed_by"),
                "at": now,
                "attempt": chunk.get("attempts", 0),
            }
        )
        chunk["claimed_by"] = None
        chunk["lease_expires"] = None
        chunk["progress"] = None
        if int(chunk.get("attempts", 0)) >= int(chunk.get("max_attempts", max_attempts)):
            chunk["status"] = "failed"
            chunk["last_error"] = {
                "code": "lease_expired",
                "message": "Worker lease expired after the maximum number of attempts",
            }
        else:
            chunk["status"] = "pending"
            chunk["last_error"] = {
                "code": "lease_expired",
                "message": "Worker lease expired; chunk returned to the queue",
            }
        changed = True
    if job.get("status") != "cancelled":
        chunks = job.get("chunks", [])
        statuses = [chunk.get("status") for chunk in chunks]
        if statuses and all(status == "completed" for status in statuses):
            new_status = "completed"
        elif any(status == "failed" for status in statuses) and not any(
            status in ("pending", "claimed") for status in statuses
        ):
            new_status = "failed"
        elif any(status == "claimed" for status in statuses):
            new_status = "running"
        elif any(status == "completed" for status in statuses) or any(
            int(chunk.get("attempts", 0)) > 0 for chunk in chunks
        ):
            new_status = "running"
        elif statuses:
            new_status = "queued"
        else:
            new_status = "completed"
        if job.get("status") != new_status:
            job["status"] = new_status
            changed = True
    if changed:
        job["updated_at"] = now
    return changed


def _summary(job: dict) -> dict:
    chunks = []
    counts: dict[str, int] = {}
    for chunk in job.get("chunks", []):
        status = chunk.get("status", "pending")
        counts[status] = counts.get(status, 0) + 1
        chunks.append(
            {
                key: chunk.get(key)
                for key in (
                    "id",
                    "index",
                    "span",
                    "frames",
                    "cache_key",
                    "status",
                    "attempts",
                    "max_attempts",
                    "claimed_by",
                    "completed_by",
                    "lease_expires",
                    "progress",
                    "result",
                    "last_error",
                )
            }
        )
    return {
        "format": JOB_FORMAT,
        "id": job.get("id"),
        "sequence": job.get("sequence"),
        "status": job.get("status"),
        "project_fingerprint": job.get("project_fingerprint"),
        "root": job.get("root"),
        "chunks": chunks,
        "counts": dict(sorted(counts.items())),
        "retries": job.get("retries", 0),
        "cancelled_reason": job.get("cancelled_reason"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "assembly": job.get("assembly"),
    }


class RenderCoordinator:
    """Persisted, lease-based render job coordinator and JSON protocol server."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        clock: Callable[[], float] | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ):
        self.state_dir = Path(state_dir).resolve()
        self.jobs_dir = self.state_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.workers_path = self.state_dir / "workers.json"
        self.lock = FileLock(str(self.state_dir / "coordinator.lock"), timeout=30)
        self._clock = clock or time.time
        self.lease_seconds = _validate_lease(lease_seconds)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts <= 0:
            raise ValueError("max_attempts must be a positive integer")
        self.max_attempts = max_attempts

    def now(self) -> float:
        value = float(self._clock())
        if value != value or value in (float("inf"), float("-inf")):
            raise WorkerError("Coordinator clock returned a non-finite value")
        return value

    def _job_path(self, job_id: str) -> Path:
        job_id = _validate_job_id(job_id)
        return scoped_path(self.jobs_dir, f"{job_id}.json", label="job path")

    def _workers(self) -> dict:
        if not self.workers_path.exists():
            return {"format": "openscissors.worker-registry/1", "workers": {}}
        try:
            data = json.loads(self.workers_path.read_text(encoding="utf8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkerError("Worker registry is unreadable", code="state_corrupt") from exc
        if not isinstance(data, dict) or not isinstance(data.get("workers"), dict):
            raise WorkerError("Worker registry is malformed", code="state_corrupt")
        return data

    def _save_workers(self, data: dict) -> None:
        _atomic_write_json(self.workers_path, data)

    def _read_job(self, job_id: str) -> dict:
        path = self._job_path(job_id)
        if not path.exists():
            raise WorkerError(f"Unknown job: {job_id}", code="job_not_found")
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkerError(f"Job state is unreadable: {job_id}", code="state_corrupt") from exc
        if not isinstance(data, dict) or data.get("format") != JOB_FORMAT:
            raise WorkerError(f"Job state is malformed: {job_id}", code="state_corrupt")
        if data.get("id") != job_id:
            raise WorkerError("Job ID does not match state file", code="state_corrupt")
        return data

    def _save_job(self, job: dict) -> None:
        _atomic_write_json(self._job_path(job["id"]), job)

    def register_worker(
        self,
        worker_id: str | None = None,
        *,
        name: str = "worker",
        capabilities: Any = None,
        metadata: Any = None,
    ) -> dict:
        if worker_id is None:
            worker_id = uuid.uuid4().hex
        worker_id = _validate_worker_id(worker_id)
        with self.lock:
            now = self.now()
            registry = self._workers()
            existing = registry["workers"].get(worker_id)
            record = {
                "format": WORKER_FORMAT,
                "id": worker_id,
                "name": str(name)[:200],
                "capabilities": _jsonable(
                    capabilities if capabilities is not None else {}, "capabilities"
                ),
                "metadata": _jsonable(metadata if metadata is not None else {}, "metadata"),
                "registered_at": existing.get("registered_at", now) if existing else now,
                "last_seen": now,
                "status": existing.get("status", "idle") if existing else "idle",
            }
            registry["workers"][worker_id] = record
            self._save_workers(registry)
        return {
            "ok": True,
            "protocol": PROTOCOL_VERSION,
            "worker": record,
            "lease_seconds": self.lease_seconds,
            "heartbeat_interval": max(0.1, self.lease_seconds / 3),
        }

    def get_worker(self, worker_id: str) -> dict | None:
        worker_id = _validate_worker_id(worker_id)
        with self.lock:
            return self._workers()["workers"].get(worker_id)

    def _require_worker(self, registry: dict, worker_id: str, now: float) -> dict:
        worker = registry["workers"].get(worker_id)
        if worker is None:
            raise WorkerError(f"Worker is not registered: {worker_id}", code="worker_not_registered")
        worker["last_seen"] = now
        return worker

    def create_job(
        self,
        project: Project,
        sequence: str = "main",
        *,
        root: Path | str = ".",
        window: FrameRange | dict | None = None,
        chunks: int | None = None,
        chunk_frames: int | None = None,
        avoid_transitions: bool = True,
        job_id: str | None = None,
        metadata: Any = None,
        lease_seconds: float | None = None,
        max_attempts: int | None = None,
    ) -> dict:
        if not isinstance(project, Project):
            raise WorkerError("create_job requires a Project", code="invalid_request")
        if job_id is not None:
            job_id = _validate_job_id(job_id)
        else:
            job_id = uuid.uuid4().hex
        window_dict = _parse_window(window)
        window_obj = FrameRange.model_validate(window_dict) if window_dict is not None else None
        lease_value = self.lease_seconds if lease_seconds is None else _validate_lease(lease_seconds)
        attempt_limit = self.max_attempts if max_attempts is None else max_attempts
        if isinstance(attempt_limit, bool) or not isinstance(attempt_limit, int) or attempt_limit <= 0:
            raise WorkerError("max_attempts must be a positive integer", code="invalid_request")
        planned = plan_chunks(
            project,
            sequence,
            chunks=chunks,
            chunk_frames=chunk_frames,
            window=window_obj,
            avoid_transitions=avoid_transitions,
        )
        if not planned:
            raise WorkerError("Cannot create a render job without chunks", code="empty_timeline")
        now = self.now()
        fingerprint = project_fingerprint(project)
        job_chunks = []
        for item in planned:
            job_chunks.append(
                {
                    "id": item["id"],
                    "index": item["index"],
                    "span": item["span"],
                    "frames": item["frames"],
                    "cache_key": item["cache_key"],
                    "project_fingerprint": fingerprint,
                    "status": "pending",
                    "attempts": 0,
                    "max_attempts": attempt_limit,
                    "claimed_by": None,
                    "completed_by": None,
                    "lease_seconds": lease_value,
                    "lease_expires": None,
                    "progress": None,
                    "result": None,
                    "last_error": None,
                    "history": [],
                }
            )
        job = {
            "format": JOB_FORMAT,
            "protocol": PROTOCOL_VERSION,
            "id": job_id,
            "sequence": sequence,
            "root": str(Path(root).resolve()),
            "window": window_dict,
            "project_fingerprint": fingerprint,
            "project": project.model_dump(mode="json"),
            "chunks": job_chunks,
            "status": "queued",
            "lease_seconds": lease_value,
            "max_attempts": attempt_limit,
            "retries": 0,
            "cancelled_reason": None,
            "cancelled_at": None,
            "assembly": None,
            "metadata": _jsonable(metadata if metadata is not None else {}, "metadata"),
            "created_at": now,
            "updated_at": now,
        }
        path = self._job_path(job_id)
        with self.lock:
            if path.exists():
                raise WorkerError(f"Job already exists: {job_id}", code="job_exists")
            self._save_job(job)
        return {"ok": True, "protocol": PROTOCOL_VERSION, "job": job, "summary": _summary(job)}

    def get_job(self, job_id: str) -> dict:
        job_id = _validate_job_id(job_id)
        with self.lock:
            job = self._read_job(job_id)
            now = self.now()
            if _reconcile_job(job, now):
                self._save_job(job)
            return job

    def job_summary(self, job_id: str) -> dict:
        return _summary(self.get_job(job_id))

    def list_jobs(self) -> list[dict]:
        with self.lock:
            jobs = []
            for path in sorted(self.jobs_dir.glob("*.json")):
                try:
                    job = self._read_job(path.stem)
                except WorkerError:
                    continue
                _reconcile_job(job, self.now())
                jobs.append(_summary(job))
            return jobs

    def claim(
        self,
        job_id: str,
        worker_id: str,
        *,
        chunk_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> dict:
        job_id = _validate_job_id(job_id)
        worker_id = _validate_worker_id(worker_id)
        if chunk_id is not None:
            chunk_id = _validate_chunk_id(chunk_id)
        lease = self.lease_seconds if lease_seconds is None else _validate_lease(lease_seconds)
        with self.lock:
            now = self.now()
            registry = self._workers()
            worker = self._require_worker(registry, worker_id, now)
            job = self._read_job(job_id)
            _reconcile_job(job, now)
            if job["status"] == "cancelled":
                worker["status"] = "idle"
                self._save_workers(registry)
                self._save_job(job)
                return {
                    "ok": True,
                    "protocol": PROTOCOL_VERSION,
                    "chunk": None,
                    "reason": "cancelled",
                    "job": _summary(job),
                }
            target = None
            if chunk_id is not None:
                chunk = None
                for candidate in job["chunks"]:
                    if candidate["id"] == chunk_id:
                        chunk = candidate
                        break
                if chunk is None:
                    raise WorkerError(f"Unknown chunk: {chunk_id}", code="chunk_not_found")
                if chunk["status"] == "claimed":
                    raise WorkerError(
                        f"Chunk {chunk_id} is already claimed",
                        code="chunk_already_claimed",
                        details={"claimed_by": chunk.get("claimed_by")},
                    )
                if chunk["status"] == "completed":
                    raise WorkerError(
                        f"Chunk {chunk_id} is already completed", code="chunk_completed"
                    )
                if chunk["status"] == "failed":
                    raise WorkerError(
                        f"Chunk {chunk_id} has failed permanently", code="chunk_failed"
                    )
                if chunk["status"] != "pending":
                    raise WorkerError(
                        f"Chunk {chunk_id} cannot be claimed from state {chunk['status']}",
                        code="chunk_not_claimable",
                    )
                target = chunk
            else:
                for candidate in sorted(job["chunks"], key=lambda item: item["index"]):
                    if candidate["status"] == "pending":
                        target = candidate
                        break
            if target is None:
                reason = (
                    "completed"
                    if job["status"] == "completed"
                    else "failed"
                    if job["status"] == "failed"
                    else "no_pending"
                )
                worker["status"] = "idle"
                self._save_workers(registry)
                if _reconcile_job(job, now):
                    self._save_job(job)
                return {
                    "ok": True,
                    "protocol": PROTOCOL_VERSION,
                    "chunk": None,
                    "reason": reason,
                    "job": _summary(job),
                }
            target["attempts"] = int(target.get("attempts", 0)) + 1
            target["status"] = "claimed"
            target["claimed_by"] = worker_id
            target["completed_by"] = None
            target["lease_expires"] = now + lease
            target["progress"] = {
                "phase": "claimed",
                "rendered": 0,
                "total": target["frames"],
                "reported_at": now,
            }
            target.setdefault("history", []).append(
                {
                    "event": "claimed",
                    "worker": worker_id,
                    "at": now,
                    "attempt": target["attempts"],
                    "lease_expires": target["lease_expires"],
                }
            )
            worker["status"] = "working"
            worker["current_job"] = job_id
            worker["current_chunk"] = target["id"]
            job["status"] = "running"
            job["updated_at"] = now
            self._save_workers(registry)
            self._save_job(job)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "chunk": {
                    key: target.get(key)
                    for key in (
                        "id",
                        "index",
                        "span",
                        "frames",
                        "cache_key",
                        "project_fingerprint",
                        "attempts",
                        "max_attempts",
                        "claimed_by",
                        "lease_expires",
                    )
                }
                | {
                    "sequence": job["sequence"],
                    "job_id": job["id"],
                    "root": job["root"],
                    "project": job["project"],
                },
                "job": _summary(job),
                "lease_seconds": lease,
                "now": now,
            }

    def _assert_claim(self, job: dict, chunk: dict, worker_id: str, now: float) -> None:
        if job.get("status") == "cancelled":
            raise WorkerError("Job is cancelled", code="job_cancelled")
        if chunk["status"] == "claimed" and chunk.get("claimed_by") == worker_id:
            if chunk.get("lease_expires") is None or now <= float(chunk["lease_expires"]):
                return
        if chunk["status"] != "claimed":
            last = (chunk.get("history") or [{}])[-1]
            if isinstance(last, dict) and last.get("event") == "lease_expired":
                raise WorkerError(
                    "Chunk lease expired and was returned to the queue",
                    code="lease_expired",
                    details={"worker": worker_id, "status": chunk["status"]},
                )
            raise WorkerError(
                f"Chunk is not claimed by {worker_id}",
                code="chunk_not_claimed",
                details={"status": chunk["status"], "claimed_by": chunk.get("claimed_by")},
            )
        raise WorkerError(
            "Chunk claim was lost to another worker",
            code="lease_lost",
            details={"claimed_by": chunk.get("claimed_by")},
        )

    def progress(
        self,
        job_id: str,
        worker_id: str,
        chunk_id: str,
        *,
        rendered: int,
        total: int | None = None,
        phase: str | None = None,
    ) -> dict:
        job_id = _validate_job_id(job_id)
        worker_id = _validate_worker_id(worker_id)
        chunk_id = _validate_chunk_id(chunk_id)
        if isinstance(rendered, bool) or not isinstance(rendered, int) or rendered < 0:
            raise WorkerError("Progress rendered must be a non-negative integer", code="invalid_request")
        if total is not None:
            if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
                raise WorkerError("Progress total must be a positive integer", code="invalid_request")
        with self.lock:
            now = self.now()
            registry = self._workers()
            worker = self._require_worker(registry, worker_id, now)
            job = self._read_job(job_id)
            _reconcile_job(job, now)
            chunk = next((item for item in job["chunks"] if item["id"] == chunk_id), None)
            if chunk is None:
                raise WorkerError(f"Unknown chunk: {chunk_id}", code="chunk_not_found")
            self._assert_claim(job, chunk, worker_id, now)
            expected = int(chunk["frames"])
            resolved_total = expected if total is None else total
            if resolved_total != expected:
                raise WorkerError(
                    "Progress total does not match the claimed chunk",
                    code="invalid_progress",
                    details={"expected": expected, "total": resolved_total},
                )
            clamped = min(rendered, resolved_total)
            chunk["progress"] = {
                "phase": str(phase or "rendering")[:64],
                "rendered": clamped,
                "total": resolved_total,
                "reported_at": now,
            }
            chunk["lease_expires"] = now + float(job.get("lease_seconds", self.lease_seconds))
            worker["last_seen"] = now
            job["updated_at"] = now
            self._save_workers(registry)
            self._save_job(job)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "chunk": {
                    "id": chunk["id"],
                    "status": chunk["status"],
                    "progress": chunk["progress"],
                    "lease_expires": chunk["lease_expires"],
                },
                "job": _summary(job),
            }

    def heartbeat(self, worker_id: str, *, job_id: str | None = None) -> dict:
        worker_id = _validate_worker_id(worker_id)
        if job_id is not None:
            job_id = _validate_job_id(job_id)
        with self.lock:
            now = self.now()
            registry = self._workers()
            worker = self._require_worker(registry, worker_id, now)
            renewed = []
            job_summary = None
            if job_id is not None:
                job = self._read_job(job_id)
                _reconcile_job(job, now)
                if job["status"] != "cancelled":
                    for chunk in job["chunks"]:
                        if (
                            chunk["status"] == "claimed"
                            and chunk.get("claimed_by") == worker_id
                        ):
                            chunk["lease_expires"] = now + float(
                                job.get("lease_seconds", self.lease_seconds)
                            )
                            renewed.append(chunk["id"])
                    job["updated_at"] = now
                    self._save_job(job)
                job_summary = _summary(job)
            self._save_workers(registry)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "worker": worker,
                "renewed": renewed,
                "job": job_summary,
            }

    def complete(
        self,
        job_id: str,
        worker_id: str,
        chunk_id: str,
        result: Any,
    ) -> dict:
        job_id = _validate_job_id(job_id)
        worker_id = _validate_worker_id(worker_id)
        chunk_id = _validate_chunk_id(chunk_id)
        result = _jsonable(result, "result")
        if not isinstance(result, dict):
            raise WorkerError("Completion result must be an object", code="invalid_request")
        with self.lock:
            now = self.now()
            registry = self._workers()
            worker = self._require_worker(registry, worker_id, now)
            job = self._read_job(job_id)
            _reconcile_job(job, now)
            if job.get("status") == "cancelled":
                raise WorkerError("Job is cancelled", code="job_cancelled")
            chunk = next((item for item in job["chunks"] if item["id"] == chunk_id), None)
            if chunk is None:
                raise WorkerError(f"Unknown chunk: {chunk_id}", code="chunk_not_found")
            if chunk["status"] == "completed":
                if chunk.get("completed_by") == worker_id:
                    return {
                        "ok": True,
                        "protocol": PROTOCOL_VERSION,
                        "duplicate": True,
                        "chunk": chunk,
                        "job": _summary(job),
                    }
                raise WorkerError(
                    "Chunk was completed by another worker", code="already_completed"
                )
            self._assert_claim(job, chunk, worker_id, now)
            if "cache_key" in result and result["cache_key"] != chunk["cache_key"]:
                raise WorkerError(
                    "Completion cache key does not match the claimed chunk",
                    code="cache_key_mismatch",
                )
            if "frames" in result and result["frames"] != chunk["frames"]:
                raise WorkerError(
                    "Completion frame count does not match the claimed chunk",
                    code="frame_count_mismatch",
                )
            chunk["status"] = "completed"
            chunk["completed_by"] = worker_id
            chunk["claimed_by"] = worker_id
            chunk["lease_expires"] = None
            chunk["result"] = result
            chunk["progress"] = {
                "phase": "completed",
                "rendered": chunk["frames"],
                "total": chunk["frames"],
                "reported_at": now,
            }
            chunk.setdefault("history", []).append(
                {"event": "completed", "worker": worker_id, "at": now, "attempt": chunk["attempts"]}
            )
            worker["status"] = "idle"
            worker.pop("current_job", None)
            worker.pop("current_chunk", None)
            _reconcile_job(job, now)
            job["updated_at"] = now
            self._save_workers(registry)
            self._save_job(job)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "duplicate": False,
                "chunk": chunk,
                "job": _summary(job),
            }

    def failure(
        self,
        job_id: str,
        worker_id: str,
        chunk_id: str,
        error: Any,
    ) -> dict:
        job_id = _validate_job_id(job_id)
        worker_id = _validate_worker_id(worker_id)
        chunk_id = _validate_chunk_id(chunk_id)
        if isinstance(error, BaseException):
            payload = {
                "code": getattr(error, "code", type(error).__name__),
                "message": str(error),
            }
        elif isinstance(error, str):
            payload = {"code": "worker_failure", "message": error[:2000]}
        else:
            payload = _jsonable(error, "error")
            if not isinstance(payload, dict):
                payload = {"code": "worker_failure", "message": str(payload)[:2000]}
        payload.setdefault("code", "worker_failure")
        payload.setdefault("message", "Worker reported a failure")
        with self.lock:
            now = self.now()
            registry = self._workers()
            worker = self._require_worker(registry, worker_id, now)
            job = self._read_job(job_id)
            _reconcile_job(job, now)
            if job.get("status") == "cancelled":
                raise WorkerError("Job is cancelled", code="job_cancelled")
            chunk = next((item for item in job["chunks"] if item["id"] == chunk_id), None)
            if chunk is None:
                raise WorkerError(f"Unknown chunk: {chunk_id}", code="chunk_not_found")
            if chunk["status"] == "completed":
                raise WorkerError("Chunk is already completed", code="chunk_completed")
            self._assert_claim(job, chunk, worker_id, now)
            chunk["last_error"] = {
                "code": str(payload.get("code", "worker_failure")),
                "message": str(payload.get("message", "Worker reported a failure")),
                "worker": worker_id,
                "at": now,
                "attempt": chunk["attempts"],
            }
            retry = _chunk_needs_retry(chunk, job)
            chunk["claimed_by"] = None
            chunk["lease_expires"] = None
            chunk["progress"] = None
            chunk["status"] = "pending" if retry else "failed"
            chunk.setdefault("history", []).append(
                {
                    "event": "failure",
                    "worker": worker_id,
                    "at": now,
                    "attempt": chunk["attempts"],
                    "retry": retry,
                    "error": payload,
                }
            )
            worker["status"] = "idle"
            worker.pop("current_job", None)
            worker.pop("current_chunk", None)
            _reconcile_job(job, now)
            job["updated_at"] = now
            self._save_workers(registry)
            self._save_job(job)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "retry": retry,
                "chunk": chunk,
                "job": _summary(job),
            }

    def retry(self, job_id: str, *, chunk_id: str | None = None) -> dict:
        job_id = _validate_job_id(job_id)
        if chunk_id is not None:
            chunk_id = _validate_chunk_id(chunk_id)
        with self.lock:
            now = self.now()
            job = self._read_job(job_id)
            _reconcile_job(job, now)
            if job["status"] == "cancelled":
                raise WorkerError("Cancelled jobs cannot be retried", code="job_cancelled")
            if job["status"] == "completed":
                raise WorkerError("Completed jobs cannot be retried", code="job_completed")
            if chunk_id is not None:
                targets = [chunk for chunk in job["chunks"] if chunk["id"] == chunk_id]
                if not targets:
                    raise WorkerError(f"Unknown chunk: {chunk_id}", code="chunk_not_found")
                if targets[0]["status"] != "failed":
                    raise WorkerError(
                        "Only failed chunks can be retried",
                        code="chunk_not_failed",
                        details={"status": targets[0]["status"]},
                    )
            else:
                targets = [chunk for chunk in job["chunks"] if chunk["status"] == "failed"]
                if not targets:
                    raise WorkerError("No failed chunks to retry", code="nothing_to_retry")
            retried = []
            for chunk in targets:
                chunk["status"] = "pending"
                chunk["attempts"] = 0
                chunk["claimed_by"] = None
                chunk["completed_by"] = None
                chunk["lease_expires"] = None
                chunk["progress"] = None
                chunk["result"] = None
                chunk["last_error"] = None
                chunk["history"].append({"event": "retry", "at": now, "attempt": 0})
                retried.append(chunk["id"])
            job["retries"] = int(job.get("retries", 0)) + 1
            _reconcile_job(job, now)
            job["updated_at"] = now
            self._save_job(job)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "retried": retried,
                "job": _summary(job),
            }

    def cancel(self, job_id: str, *, reason: str | None = None) -> dict:
        job_id = _validate_job_id(job_id)
        with self.lock:
            now = self.now()
            job = self._read_job(job_id)
            _reconcile_job(job, now)
            if job["status"] == "completed":
                raise WorkerError("Completed jobs cannot be cancelled", code="job_completed")
            if job["status"] == "cancelled":
                return {
                    "ok": True,
                    "protocol": PROTOCOL_VERSION,
                    "duplicate": True,
                    "chunks_cancelled": 0,
                    "job": _summary(job),
                }
            cancelled = 0
            for chunk in job["chunks"]:
                if chunk["status"] in ("pending", "claimed"):
                    chunk["status"] = "cancelled"
                    chunk.setdefault("history", []).append(
                        {"event": "cancelled", "at": now, "worker": chunk.get("claimed_by")}
                    )
                    chunk["claimed_by"] = None
                    chunk["lease_expires"] = None
                    chunk["progress"] = None
                    cancelled += 1
            job["status"] = "cancelled"
            job["cancelled_reason"] = str(reason)[:500] if reason is not None else None
            job["cancelled_at"] = now
            job["updated_at"] = now
            self._save_job(job)
            registry = self._workers()
            for worker in registry["workers"].values():
                if worker.get("current_job") == job_id:
                    worker["status"] = "idle"
                    worker.pop("current_job", None)
                    worker.pop("current_chunk", None)
            self._save_workers(registry)
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "duplicate": False,
                "chunks_cancelled": cancelled,
                "job": _summary(job),
            }

    def record_assembly(self, job_id: str, result: dict) -> dict:
        job_id = _validate_job_id(job_id)
        payload = _jsonable(result, "assembly")
        with self.lock:
            now = self.now()
            job = self._read_job(job_id)
            if job["status"] != "completed":
                raise WorkerError("Only completed jobs can be assembled", code="job_not_completed")
            job["assembly"] = payload
            job["updated_at"] = now
            self._save_job(job)
            return {"ok": True, "job": _summary(job)}

    def handle(self, message: dict) -> dict:
        """Process one JSON worker protocol message and return a JSON response."""
        try:
            if not isinstance(message, dict):
                raise WorkerError("Protocol message must be a JSON object", code="invalid_request")
            action = message.get("action") or message.get("type")
            if not isinstance(action, str):
                raise WorkerError("Protocol message is missing action", code="invalid_request")
            if action == "register":
                return self.register_worker(
                    message.get("worker_id"),
                    name=str(message.get("name", "worker")),
                    capabilities=message.get("capabilities"),
                    metadata=message.get("metadata"),
                )
            if action == "claim":
                return self.claim(
                    message["job_id"],
                    message["worker_id"],
                    chunk_id=message.get("chunk_id"),
                    lease_seconds=message.get("lease_seconds"),
                )
            if action == "progress":
                payload = message.get("progress")
                if not isinstance(payload, dict):
                    payload = message
                return self.progress(
                    message["job_id"],
                    message["worker_id"],
                    message["chunk_id"],
                    rendered=payload["rendered"],
                    total=payload.get("total"),
                    phase=payload.get("phase"),
                )
            if action == "heartbeat":
                return self.heartbeat(message["worker_id"], job_id=message.get("job_id"))
            if action == "complete":
                return self.complete(
                    message["job_id"],
                    message["worker_id"],
                    message["chunk_id"],
                    message.get("result", {}),
                )
            if action in ("failure", "fail"):
                return self.failure(
                    message["job_id"],
                    message["worker_id"],
                    message["chunk_id"],
                    message.get("error", message.get("message", "Worker failed")),
                )
            if action == "retry":
                return self.retry(message["job_id"], chunk_id=message.get("chunk_id"))
            if action == "cancel":
                return self.cancel(message["job_id"], reason=message.get("reason"))
            if action in ("status", "get_job"):
                job = self.get_job(message["job_id"])
                return {"ok": True, "protocol": PROTOCOL_VERSION, "job": _summary(job)}
            raise WorkerError(f"Unknown worker action: {action}", code="unknown_action")
        except WorkerError as exc:
            return {"ok": False, "protocol": PROTOCOL_VERSION, "error": exc.as_dict()}
        except KeyError as exc:
            return {
                "ok": False,
                "protocol": PROTOCOL_VERSION,
                "error": {
                    "code": "invalid_request",
                    "message": f"Missing protocol field: {exc.args[0]}",
                },
            }
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "protocol": PROTOCOL_VERSION,
                "error": {"code": "invalid_request", "message": str(exc)},
            }

    def assemble(
        self,
        job_id: str,
        output: Path | str,
        *,
        cache_dir: Path | str | None = None,
        overwrite: bool = False,
        verify: bool = True,
        fps: Fraction | str | int | None = None,
        preset: str = "medium",
        audio_bitrate: str = "192k",
        ffmpeg: str = "ffmpeg",
    ) -> dict:
        job = self.get_job(job_id)
        if cache_dir is None:
            cache_dir = Path(job.get("root", ".")) / ".osc" / "worker-cache"
        result = assemble_job(
            job,
            cache_dir,
            output,
            overwrite=overwrite,
            verify=verify,
            fps=fps,
            preset=preset,
            audio_bitrate=audio_bitrate,
            ffmpeg=ffmpeg,
        )
        self.record_assembly(job_id, result)
        return result


# ---------------------------------------------------------------------------
# Local worker and content-addressed cache


class _CancelFlag:
    def __init__(self, external: Any = None):
        self.external = external
        self.internal = threading.Event()

    def is_set(self) -> bool:
        if self.internal.is_set():
            return True
        external = self.external
        if external is None:
            return False
        if hasattr(external, "is_set"):
            return bool(external.is_set())
        if callable(external):
            return bool(external())
        return bool(external)

    def set(self) -> None:
        self.internal.set()


def _count_video_frames(path: Path) -> int | None:
    try:
        import av
    except ImportError:
        return None
    count = 0
    try:
        with av.open(str(path)) as container:
            stream = next(
                (item for item in container.streams if item.type == "video"), None
            )
            if stream is None:
                raise WorkerError("Rendered chunk has no video stream", code="invalid_render")
            for _frame in container.decode(stream):
                count += 1
    except WorkerError:
        raise
    except Exception as exc:
        raise WorkerError(f"Could not verify rendered chunk: {exc}", code="render_failed") from exc
    return count


class LocalWorker:
    """Executes coordinator chunks through the existing media renderer."""

    def __init__(
        self,
        coordinator: RenderCoordinator,
        *,
        worker_id: str | None = None,
        name: str = "local",
        root: Path | str | None = None,
        cache_dir: Path | str | None = None,
        renderer: Callable | None = None,
        verify_frames: bool = True,
        environment: Mapping[str, str] | None = None,
    ):
        self.coordinator = coordinator
        self.worker_id = _validate_worker_id(worker_id or f"local-{uuid.uuid4().hex[:12]}")
        self.name = name
        self.root = Path(root).resolve() if root is not None else None
        self.cache_dir = Path(cache_dir).resolve() if cache_dir is not None else None
        self._renderer = renderer
        self.verify_frames = bool(verify_frames)
        self.environment = sanitized_environment(extra=environment)
        self._registered = False

    def register(self, *, capabilities: Any = None, metadata: Any = None) -> dict:
        response = self.coordinator.register_worker(
            self.worker_id,
            name=self.name,
            capabilities=capabilities
            if capabilities is not None
            else {"backend": "local", "lossless": True, "renderer": RENDERER_FINGERPRINT},
            metadata=metadata,
        )
        self._registered = True
        return response

    def _ensure_registered(self) -> None:
        if not self._registered:
            self.register()

    def _resolve_root(self, job: dict) -> Path:
        if self.root is not None:
            return self.root
        return Path(job.get("root", ".")).resolve()

    def _resolve_cache_dir(self, job: dict) -> Path:
        if self.cache_dir is not None:
            return self.cache_dir
        return (self._resolve_root(job) / ".osc" / "worker-cache").resolve()

    def _chunk_paths(self, cache_dir: Path, key: str) -> tuple[Path, Path, str]:
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise WorkerError("Chunk cache key is not a SHA-256 digest", code="invalid_cache_key")
        relative = f"chunks/{key[:2]}/{key}.mkv"
        output = scoped_path(cache_dir, relative, label="chunk cache path")
        metadata = scoped_path(cache_dir, f"chunks/{key[:2]}/{key}.json", label="chunk metadata path")
        return output, metadata, relative

    def _cache_hit(
        self,
        key: str,
        output: Path,
        metadata: Path,
        expected_frames: int,
        *,
        verify_frames: bool,
    ) -> dict | None:
        if not output.is_file() or not metadata.is_file():
            return None
        try:
            data = json.loads(metadata.read_text(encoding="utf8"))
        except (OSError, json.JSONDecodeError):
            return None
        if (
            not isinstance(data, dict)
            or data.get("cache_key") != key
            or data.get("renderer") != RENDERER_FINGERPRINT
            or data.get("frames") != expected_frames
            or not isinstance(data.get("digest"), str)
        ):
            return None
        try:
            digest = _sha256_file(output)
            size = output.stat().st_size
        except OSError:
            return None
        if digest != data["digest"] or size != data.get("bytes"):
            return None
        if verify_frames:
            actual = _count_video_frames(output)
            if actual is not None and actual != expected_frames:
                return None
        return {
            "cache_key": key,
            "digest": digest,
            "bytes": size,
            "frames": expected_frames,
            "path": f"chunks/{key[:2]}/{key}.mkv",
            "cache_hit": True,
            "renderer": RENDERER_FINGERPRINT,
        }

    def render_chunk(
        self,
        job: dict,
        chunk: dict,
        *,
        progress: Callable[[dict], Any] | None = None,
        cancelled: Any = None,
    ) -> dict:
        project = Project.model_validate(job["project"])
        sequence = job["sequence"]
        expected_key = chunk_cache_key(
            project,
            sequence,
            FrameRange.model_validate(chunk["span"]),
        )
        if chunk.get("cache_key") and chunk["cache_key"] != expected_key:
            raise WorkerError(
                "Job chunk cache key does not match its project fingerprint",
                code="cache_key_mismatch",
            )
        root = self._resolve_root(job)
        cache_dir = self._resolve_cache_dir(job)
        cache_dir.mkdir(parents=True, exist_ok=True)
        output, metadata, relative = self._chunk_paths(cache_dir, expected_key)
        span = FrameRange.model_validate(chunk["span"])
        cached = self._cache_hit(
            expected_key,
            output,
            metadata,
            span.length,
            verify_frames=self.verify_frames,
        )
        if cached is not None:
            return cached
        output.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = cache_dir / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp_work = Path(
            tempfile.mkdtemp(prefix=f"{expected_key[:12]}-", dir=temp_dir)
        )
        temp_output = temp_work / "chunk.mkv"
        flag = _CancelFlag(cancelled)

        def relay(info: dict) -> None:
            if flag.is_set():
                raise InterruptedError("Worker chunk rendering cancelled")
            if progress is not None:
                progress(info)

        renderer = self._renderer
        if renderer is None:
            from .media import render as renderer
        try:
            if flag.is_set():
                raise InterruptedError("Worker chunk rendering cancelled")
            renderer(
                project,
                sequence,
                temp_output,
                root=root,
                window=span,
                preview=False,
                cancelled=flag,
                overwrite=True,
                progress=relay,
                _intermediate=True,
            )
            if not temp_output.is_file():
                raise WorkerError(
                    "Renderer did not create the chunk output", code="render_failed"
                )
            size = temp_output.stat().st_size
            if size <= 0:
                raise WorkerError("Renderer produced an empty chunk", code="render_failed")
            digest = _sha256_file(temp_output)
            if self.verify_frames:
                actual = _count_video_frames(temp_output)
                if actual is not None and actual != span.length:
                    raise WorkerError(
                        f"Chunk rendered {actual} frames, expected {span.length}",
                        code="frame_count_mismatch",
                    )
            os.replace(temp_output, output)
            shutil.rmtree(temp_work, ignore_errors=True)
        except InterruptedError:
            shutil.rmtree(temp_work, ignore_errors=True)
            raise
        except WorkerError:
            shutil.rmtree(temp_work, ignore_errors=True)
            raise
        except BaseException as exc:
            shutil.rmtree(temp_work, ignore_errors=True)
            raise WorkerError(f"Chunk render failed: {exc}", code="render_failed") from exc
        metadata_payload = {
            "format": "openscissors.chunk-cache/1",
            "cache_key": expected_key,
            "project_fingerprint": job.get("project_fingerprint"),
            "renderer": RENDERER_FINGERPRINT,
            "span": span.model_dump(mode="json"),
            "frames": span.length,
            "digest": digest,
            "bytes": size,
            "path": relative,
        }
        _atomic_write_json(metadata, metadata_payload)
        return {
            "cache_key": expected_key,
            "digest": digest,
            "bytes": size,
            "frames": span.length,
            "path": relative,
            "cache_hit": False,
            "renderer": RENDERER_FINGERPRINT,
        }

    def work_job(
        self,
        job_id: str,
        *,
        max_chunks: int | None = None,
        cancellation: Any = None,
        heartbeat: bool = True,
    ) -> dict:
        self._ensure_registered()
        job_id = _validate_job_id(job_id)
        if max_chunks is not None and (
            isinstance(max_chunks, bool) or not isinstance(max_chunks, int) or max_chunks < 0
        ):
            raise ValueError("max_chunks must be a non-negative integer")
        flag = _CancelFlag(cancellation)
        processed = 0
        cache_hits = 0
        results: list[dict] = []
        reason = None
        error = None
        while max_chunks is None or processed < max_chunks:
            if flag.is_set():
                reason = "local_cancel"
                break
            try:
                claimed = self.coordinator.claim(job_id, self.worker_id)
            except WorkerError as exc:
                error = exc.as_dict()
                reason = "error"
                break
            chunk = claimed.get("chunk")
            if chunk is None:
                reason = claimed.get("reason", "done")
                break
            chunk_id = chunk["id"]
            inner_cancel = _CancelFlag(cancellation)
            progress_error: list[WorkerError] = []

            def on_progress(
                info: dict,
                chunk_id: str = chunk_id,
                progress_error: list[WorkerError] = progress_error,
                inner_cancel: _CancelFlag = inner_cancel,
            ) -> None:
                if inner_cancel.is_set():
                    raise InterruptedError("Worker cancelled")
                try:
                    response = self.coordinator.progress(
                        job_id,
                        self.worker_id,
                        chunk_id,
                        rendered=int(info.get("rendered", 0)),
                        total=info.get("total"),
                        phase=info.get("phase"),
                    )
                    if not response.get("ok"):
                        progress_error.append(
                            WorkerError("Progress rejected", details=response.get("error"))
                        )
                except WorkerError as exc:
                    if exc.code in ("job_cancelled", "lease_expired", "lease_lost", "chunk_not_claimed"):
                        inner_cancel.set()
                        progress_error.append(exc)
                    else:
                        progress_error.append(exc)

            try:
                result = self.render_chunk(
                    self.coordinator.get_job(job_id),
                    chunk,
                    progress=on_progress,
                    cancelled=inner_cancel,
                )
            except InterruptedError:
                if progress_error:
                    code = progress_error[0].code
                    if code == "job_cancelled":
                        reason = "cancelled"
                        break
                    try:
                        self.coordinator.failure(
                            job_id,
                            self.worker_id,
                            chunk_id,
                            {"code": code, "message": str(progress_error[0])},
                        )
                    except WorkerError:
                        pass
                elif flag.is_set():
                    reason = "local_cancel"
                    try:
                        self.coordinator.failure(
                            job_id,
                            self.worker_id,
                            chunk_id,
                            {"code": "cancelled", "message": "Local worker cancelled"},
                        )
                    except WorkerError:
                        pass
                else:
                    reason = "cancelled"
                break
            except WorkerError as exc:
                if exc.code == "frame_count_mismatch":
                    try:
                        failure = self.coordinator.failure(
                            job_id, self.worker_id, chunk_id, exc
                        )
                    except WorkerError as inner:
                        error = inner.as_dict()
                        reason = "error"
                        break
                    results.append(
                        {
                            "chunk_id": chunk_id,
                            "status": "failed",
                            "retry": bool(failure.get("retry")),
                            "error": exc.as_dict(),
                        }
                    )
                    processed += 1
                    if not failure.get("retry"):
                        continue
                    continue
                try:
                    failure = self.coordinator.failure(
                        job_id, self.worker_id, chunk_id, exc
                    )
                except WorkerError as inner:
                    if inner.code == "job_cancelled":
                        reason = "cancelled"
                        break
                    error = inner.as_dict()
                    reason = "error"
                    break
                results.append(
                    {
                        "chunk_id": chunk_id,
                        "status": "failed",
                        "retry": bool(failure.get("retry")),
                        "error": exc.as_dict(),
                    }
                )
                processed += 1
                continue
            if progress_error and progress_error[0].code in (
                "job_cancelled",
                "lease_expired",
                "lease_lost",
            ):
                reason = "cancelled" if progress_error[0].code == "job_cancelled" else "lease_lost"
                break
            try:
                completed = self.coordinator.complete(
                    job_id, self.worker_id, chunk_id, result
                )
            except WorkerError as exc:
                if exc.code == "job_cancelled":
                    reason = "cancelled"
                elif exc.code in ("lease_expired", "lease_lost", "chunk_not_claimed"):
                    reason = "lease_lost"
                else:
                    error = exc.as_dict()
                    reason = "error"
                break
            if result.get("cache_hit"):
                cache_hits += 1
            processed += 1
            results.append(
                {
                    "chunk_id": chunk_id,
                    "status": "completed",
                    "cache_hit": bool(result.get("cache_hit")),
                    "result": result,
                    "duplicate": bool(completed.get("duplicate")),
                }
            )
        summary = None
        try:
            summary = self.coordinator.job_summary(job_id)
        except WorkerError:
            pass
        return {
            "ok": error is None,
            "protocol": PROTOCOL_VERSION,
            "worker": self.worker_id,
            "job_id": job_id,
            "processed": processed,
            "cache_hits": cache_hits,
            "results": results,
            "reason": reason,
            "error": error,
            "job": summary,
        }


# ---------------------------------------------------------------------------
# Assembly and comparison


def _ffprobe_or_av_audio_rate(path: Path) -> tuple[int, int] | None:
    try:
        import av
    except ImportError:
        return None
    try:
        with av.open(str(path)) as container:
            stream = next(
                (item for item in container.streams if item.type == "audio"), None
            )
            if stream is None:
                return None
            rate = int(stream.rate or 0)
            channels = int(stream.channels or 0)
            return rate, channels
    except Exception:
        return None


def assemble_job(
    job: dict,
    cache_dir: Path | str,
    output: Path | str,
    *,
    overwrite: bool = False,
    verify: bool = True,
    fps: Fraction | str | int | None = None,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    ffmpeg: str = "ffmpeg",
) -> dict:
    """Concatenate completed chunks and re-encode to a single H.264/AAC MP4."""
    if not isinstance(job, dict) or job.get("format") != JOB_FORMAT:
        raise WorkerError("assemble_job requires a render job record", code="invalid_request")
    job_id = _validate_job_id(job.get("id"))
    if job.get("status") != "completed":
        raise WorkerError(
            f"Job {job_id} is not complete (status={job.get('status')})",
            code="job_not_completed",
        )
    project = Project.model_validate(job["project"])
    seq = project.sequence(job["sequence"])
    resolved_fps = seq.fps if fps is None else Fraction(fps)
    if resolved_fps <= 0:
        raise WorkerError("Assembly fps must be positive", code="invalid_request")
    cache = Path(cache_dir).resolve()
    chunks = sorted(job.get("chunks", []), key=lambda item: item["index"])
    if not chunks:
        raise WorkerError("Job has no chunks to assemble", code="invalid_request")
    paths = []
    expected_frames = 0
    for chunk in chunks:
        if chunk.get("status") != "completed":
            raise WorkerError(
                f"Chunk {chunk.get('id')} is not completed", code="chunk_not_completed"
            )
        result = chunk.get("result") or {}
        relative = result.get("path")
        if not isinstance(relative, str):
            raise WorkerError(
                f"Chunk {chunk['id']} result lacks an output path",
                code="invalid_chunk_result",
            )
        path = scoped_path(cache, relative, label="chunk output", must_exist=True)
        expected_key = chunk_cache_key(
            project, job["sequence"], FrameRange.model_validate(chunk["span"])
        )
        if chunk.get("cache_key") != expected_key:
            raise WorkerError(
                f"Chunk {chunk['id']} cache key mismatch", code="cache_key_mismatch"
            )
        if verify:
            digest = result.get("digest")
            if not isinstance(digest, str) or _sha256_file(path) != digest:
                raise WorkerError(
                    f"Chunk {chunk['id']} failed checksum verification",
                    code="chunk_digest_mismatch",
                )
            if result.get("frames") not in (None, chunk["frames"]):
                raise WorkerError(
                    f"Chunk {chunk['id']} frame count mismatch",
                    code="frame_count_mismatch",
                )
        paths.append(path)
        expected_frames += int(chunk["frames"])
    output = Path(output).resolve()
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    total = len(paths)
    fps_text = (
        f"{resolved_fps.numerator}/{resolved_fps.denominator}"
        if resolved_fps.denominator != 1
        else str(resolved_fps.numerator)
    )
    sample_rate = seq.sample_rate
    filters = []
    joins = []
    for index, _path in enumerate(paths):
        filters.append(
            f"[{index}:v]setpts=PTS-STARTPTS,fps={fps_text},"
            f"format=bgr0[v{index}]"
        )
        filters.append(
            f"[{index}:a]asetpts=PTS-STARTPTS,aresample={sample_rate},"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{index}]"
        )
        joins.append(f"[v{index}][a{index}]")
    filters.append(
        f"{''.join(joins)}concat=n={total}:v=1:a=1[vout][aout]"
    )
    graph = ";\n".join(filters)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".osc-assemble-") as temp_dir:
        script = Path(temp_dir) / "concat.filter"
        script.write_text(graph, encoding="utf8")
        temp_output = Path(temp_dir) / "assembled.mp4"
        command = [
            ffmpeg,
            "-nostdin",
            "-n",
            "-v",
            "error",
            "-filter_complex_threads",
            "1",
        ]
        for path in paths:
            command.extend(["-i", str(path)])
        command.extend(
            [
                "-filter_complex_script",
                str(script),
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-pix_fmt",
                "yuv420p",
                "-r",
                fps_text,
                "-c:a",
                "aac",
                "-b:a",
                audio_bitrate,
                "-ar",
                str(sample_rate),
                "-movflags",
                "+faststart",
                str(temp_output),
            ]
        )
        env = sanitized_environment()
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
        except FileNotFoundError as exc:
            raise WorkerError(
                f"FFmpeg executable not found for chunk assembly: {ffmpeg}",
                code="ffmpeg_missing",
            ) from exc
        except OSError as exc:
            raise WorkerError(
                f"Could not launch FFmpeg for chunk assembly: {exc}",
                code="assembly_failed",
            ) from exc
        if completed.returncode != 0:
            message = (completed.stderr or completed.stdout or "").strip()
            raise WorkerError(
                f"FFmpeg chunk assembly failed: {message[-2000:]}",
                code="assembly_failed",
            )
        if not temp_output.is_file() or temp_output.stat().st_size <= 0:
            raise WorkerError("FFmpeg produced no assembled output", code="assembly_failed")
        os.replace(temp_output, output)
    digest = _sha256_file(output)
    frames = _count_video_frames(output)
    return {
        "format": "openscissors.assembly/1",
        "job_id": job_id,
        "output": str(output),
        "chunks": total,
        "frames": expected_frames,
        "probed_frames": frames,
        "fps": str(resolved_fps),
        "duration": float(Fraction(expected_frames, 1) / resolved_fps),
        "bytes": output.stat().st_size,
        "sha256": digest,
        "verified_chunks": bool(verify),
        "expected_differences": [
            "Joined output is a second lossy H.264/AAC encode after lossless FFV1/PCM intermediates.",
            "Encoder keyframes occur at chunk boundaries and rate control may differ from a continuous render.",
        ],
    }


def _video_probe(path: Path) -> dict:
    import av

    frames = []
    times = []
    with av.open(str(path)) as container:
        stream = next(
            (item for item in container.streams if item.type == "video"), None
        )
        if stream is None:
            raise WorkerError(f"No video stream in {path}", code="invalid_media")
        width = int(stream.width or 0)
        height = int(stream.height or 0)
        time_base = stream.time_base
        for frame in container.decode(stream):
            if frame.pts is not None and time_base is not None:
                times.append(float(frame.pts * time_base))
            else:
                times.append(float(frame.time or 0.0))
            frames.append(frame.to_ndarray(format="rgb24"))
    return {
        "frames": frames,
        "times": times,
        "width": width,
        "height": height,
    }


def _decode_audio(path: Path, sample_rate: int) -> Any:
    import numpy as np

    with tempfile.TemporaryDirectory(prefix=".osc-audio-") as directory:
        raw = Path(directory) / "audio.f32"
        command = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "f32le",
            str(raw),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env=sanitized_environment(),
                check=False,
            )
        except FileNotFoundError as exc:
            raise WorkerError(
                "FFmpeg executable not found for audio comparison",
                code="ffmpeg_missing",
            ) from exc
        except OSError as exc:
            raise WorkerError(
                f"Could not launch FFmpeg for audio comparison: {exc}",
                code="invalid_media",
            ) from exc
        if completed.returncode != 0:
            raise WorkerError(
                f"Could not decode audio from {path}: {(completed.stderr or '').strip()[-1000:]}",
                code="invalid_media",
            )
        data = raw.read_bytes()
    return np.frombuffer(data, dtype="<f4").astype("float64", copy=False)


def _audio_lag(left: Any, right: Any, max_lag: int) -> int:
    import numpy as np

    count = min(len(left), len(right))
    if count == 0 or max_lag <= 0:
        return 0
    left = left[:count]
    right = right[:count]
    size = 1 << (2 * count - 1).bit_length()
    correlation = np.fft.irfft(
        np.fft.rfft(left, size) * np.conj(np.fft.rfft(right, size)), size
    )
    scores = np.concatenate([correlation[size - max_lag :], correlation[: max_lag + 1]])
    base = float(np.dot(left, right))
    top_value = float(scores.max())
    tolerance = 1e-9 * max(1.0, abs(top_value), abs(base))
    if abs(base - top_value) <= tolerance or base > top_value:
        return 0
    candidates = scores >= top_value - tolerance
    negative = np.flatnonzero(candidates[:max_lag])
    if negative.size:
        return int(negative[0]) - max_lag
    positive = np.flatnonzero(candidates[max_lag + 1 :])
    return int(positive[0]) + 1 if positive.size else 0


def compare_renders(
    joined: Path | str,
    continuous: Path | str,
    *,
    sample_frames: int = 8,
    sample_rate: int | None = None,
    pixel_mae_tolerance: float = 12.0,
    audio_rms_tolerance: float = 0.03,
) -> dict:
    """Measure frame count, PTS, sampled pixels and audio alignment of two renders."""
    import numpy as np

    joined_path = Path(joined).resolve()
    continuous_path = Path(continuous).resolve()
    if not joined_path.is_file():
        raise FileNotFoundError(f"Missing render: {joined_path}")
    if not continuous_path.is_file():
        raise FileNotFoundError(f"Missing render: {continuous_path}")
    first_video = _video_probe(joined_path)
    second_video = _video_probe(continuous_path)
    n1 = len(first_video["frames"])
    n2 = len(second_video["frames"])
    count_match = n1 == n2

    def _pts_stats(video: dict) -> dict:
        times = video["times"]
        if not times:
            return {"first": None, "last": None, "duration": 0.0, "max_step_error": 0.0}
        steps = [b - a for a, b in zip(times, times[1:], strict=False)]
        mean_step = (sum(steps) / len(steps)) if steps else 0.0
        max_step_error = max((abs(step - mean_step) for step in steps), default=0.0)
        return {
            "first": times[0],
            "last": times[-1],
            "duration": times[-1] - times[0],
            "max_step_error": max_step_error,
            "mean_step": mean_step,
        }

    first_pts = _pts_stats(first_video)
    second_pts = _pts_stats(second_video)
    video_duration = {
        "joined": first_pts["duration"],
        "continuous": second_pts["duration"],
        "delta": first_pts["duration"] - second_pts["duration"],
        "match": abs(first_pts["duration"] - second_pts["duration"])
        <= max(1e-4, (first_pts.get("mean_step") or 0.0) * 0.5),
    }
    # Always use joined PTS step for duration comparison if available.
    if first_pts.get("mean_step"):
        video_duration["match"] = abs(
            first_pts["duration"] - second_pts["duration"]
        ) <= max(1e-4, abs(first_pts["mean_step"]) * 0.5)
    if n1 and n2:
        count = min(sample_frames if sample_frames > 0 else 1, n1)
        if count == 1:
            indices = [0]
        else:
            indices = sorted(
                {round(index * (n1 - 1) / (count - 1)) for index in range(count)}
            )
        per_frame = []
        total_mae = 0.0
        max_diff = 160.0
        for index in indices:
            left = first_video["frames"][index]
            right = second_video["frames"][index]
            if left.shape != right.shape:
                per_frame.append(
                    {
                        "index": index,
                        "shape_match": False,
                        "left_shape": list(left.shape),
                        "right_shape": list(right.shape),
                    }
                )
                total_mae = float("inf")
                continue
            diff = np.abs(left.astype(np.int16) - right.astype(np.int16))
            mae = float(diff.mean()) if diff.size else 0.0
            peak = int(diff.max()) if diff.size else 0
            total_mae += mae
            max_diff = max(max_diff, float(peak))
            per_frame.append(
                {
                    "index": index,
                    "shape_match": True,
                    "mean_abs_difference": mae,
                    "max_abs_difference": peak,
                }
            )
        pixel_mae = total_mae / len(per_frame) if per_frame else 0.0
        pixels = {
            "sampled_frames": indices,
            "shape_match": all(item.get("shape_match", False) for item in per_frame),
            "width": first_video["width"],
            "height": first_video["height"],
            "mean_abs_difference": pixel_mae,
            "max_abs_difference": max_diff if max_diff != 160.0 else 0.0,
            "per_frame": per_frame,
            "tolerance": pixel_mae_tolerance,
        }
    else:
        pixels = {
            "sampled_frames": [],
            "shape_match": False,
            "width": first_video["width"],
            "height": first_video["height"],
            "mean_abs_difference": None,
            "max_abs_difference": None,
            "per_frame": [],
            "tolerance": pixel_mae_tolerance,
        }
    rate = sample_rate or 48000
    audio_joined = _decode_audio(joined_path, rate)
    audio_continuous = _decode_audio(continuous_path, rate)
    count_min = min(len(audio_joined), len(audio_continuous))
    if count_min:
        left = audio_joined[:count_min]
        right = audio_continuous[:count_min]
        delta = left - right
        rms_difference = float(np.sqrt(np.mean(delta * delta)))
        peak_difference = float(np.max(np.abs(delta)))
        energy_left = float(np.sqrt(np.mean(left * left)))
        energy_right = float(np.sqrt(np.mean(right * right)))
        if energy_left > 1e-12 and energy_right > 1e-12:
            correlation = float(
                np.sum(left * right)
                / (np.sqrt(np.sum(left * left)) * np.sqrt(np.sum(right * right)))
            )
        else:
            correlation = 1.0 if energy_left <= 1e-12 and energy_right <= 1e-12 else 0.0
        max_lag = min(2048, max(1, count_min // 4))
        lag_samples = _audio_lag(left, right, max_lag)
        segments = []
        for index in range(4):
            a = (count_min * index) // 4
            b = (count_min * (index + 1)) // 4
            if b > a:
                seg = left[a:b] - right[a:b]
                segments.append(float(np.sqrt(np.mean(seg * seg))))
        audio = {
            "sample_rate": rate,
            "joined_samples": len(audio_joined),
            "continuous_samples": len(audio_continuous),
            "sample_count_delta": len(audio_joined) - len(audio_continuous),
            "sample_count_match": len(audio_joined) == len(audio_continuous),
            "rms_difference": rms_difference,
            "max_abs_difference": peak_difference,
            "correlation": correlation,
            "lag_samples": lag_samples,
            "segment_rms_difference": segments,
            "tolerance": audio_rms_tolerance,
        }
    else:
        audio = {
            "sample_rate": rate,
            "joined_samples": len(audio_joined),
            "continuous_samples": len(audio_continuous),
            "sample_count_delta": len(audio_joined) - len(audio_continuous),
            "sample_count_match": len(audio_joined) == len(audio_continuous),
            "rms_difference": 0.0 if len(audio_joined) == len(audio_continuous) else None,
            "max_abs_difference": 0.0 if len(audio_joined) == len(audio_continuous) else None,
            "correlation": None,
            "lag_samples": 0,
            "segment_rms_difference": [],
            "tolerance": audio_rms_tolerance,
        }
    audio_ok = (
        audio["sample_count_match"]
        and audio["lag_samples"] == 0
        and audio["rms_difference"] is not None
        and audio["rms_difference"] <= audio_rms_tolerance
    )
    pixels_ok = (
        pixels["shape_match"]
        and pixels["mean_abs_difference"] is not None
        and pixels["mean_abs_difference"] <= pixel_mae_tolerance
    )
    pts_match = (
        first_pts["first"] is not None
        and second_pts["first"] is not None
        and abs((first_pts["first"] or 0.0) - (second_pts["first"] or 0.0)) <= 1e-3
        and abs((first_pts["last"] or 0.0) - (second_pts["last"] or 0.0)) <= 0.05
    )
    return {
        "format": COMPARE_FORMAT,
        "joined": str(joined_path),
        "continuous": str(continuous_path),
        "frame_count": {
            "joined": n1,
            "continuous": n2,
            "delta": n1 - n2,
            "match": count_match,
        },
        "video_duration": video_duration,
        "pts": {
            "joined": first_pts,
            "continuous": second_pts,
            "match": pts_match,
        },
        "pixels": pixels,
        "audio": audio,
        "checks": {
            "frame_count": count_match,
            "duration": bool(video_duration["match"]),
            "pts": pts_match,
            "pixels": bool(pixels_ok),
            "audio": bool(audio_ok),
        },
        "ok": bool(count_match and video_duration["match"] and pts_match and pixels_ok and audio_ok),
        "expected_differences": [
            "Joined and continuous outputs are separate lossy H.264/AAC encodes; sample values differ slightly.",
            "Intermediates are lossless FFV1 bgr0/PCM f32le, so only final encode and colour conversion introduce differences.",
            "Chunk boundaries add encoder keyframes and can change rate-control decisions without changing frame/audio alignment.",
        ],
    }


def local_render(
    project: Project,
    sequence: str,
    output: Path | str,
    *,
    root: Path | str = ".",
    state_dir: Path | str | None = None,
    cache_dir: Path | str | None = None,
    chunks: int | None = None,
    chunk_frames: int | None = None,
    window: FrameRange | dict | None = None,
    avoid_transitions: bool = True,
    overwrite: bool = False,
    keep_state: bool = False,
    verify_assembly: bool = True,
    worker_id: str | None = None,
    job_id: str | None = None,
    renderer: Callable | None = None,
) -> dict:
    """Run a complete local distributed render in an isolated state/cache tree."""
    root_path = Path(root).resolve()
    owned_temp = state_dir is None
    if state_dir is None:
        state_dir = Path(tempfile.mkdtemp(prefix=".osc-worker-state-", dir=root_path))
    state_path = Path(state_dir).resolve()
    coordinator = RenderCoordinator(state_path)
    job = coordinator.create_job(
        project,
        sequence,
        root=root_path,
        window=window,
        chunks=chunks,
        chunk_frames=chunk_frames,
        avoid_transitions=avoid_transitions,
        job_id=job_id,
    )["job"]
    worker = LocalWorker(
        coordinator,
        worker_id=worker_id or "local-renderer",
        root=root_path,
        cache_dir=cache_dir,
        renderer=renderer,
    )
    worker.register()
    work = worker.work_job(job["id"])
    if work.get("job", {}).get("status") != "completed":
        raise WorkerError(
            "Local render did not complete",
            code="render_failed",
            details={"work": work},
        )
    try:
        assembled = coordinator.assemble(
            job["id"],
            output,
            cache_dir=cache_dir,
            overwrite=overwrite,
            verify=verify_assembly,
            fps=project.sequence(sequence).fps,
        )
        return {
            "job_id": job["id"],
            "state_dir": str(state_path) if keep_state or not owned_temp else None,
            "work": work,
            "assembly": assembled,
        }
    finally:
        if owned_temp and not keep_state:
            shutil.rmtree(state_path, ignore_errors=True)


# ---------------------------------------------------------------------------
# Cloud adapter contract and deterministic in-memory implementation


class CloudWorkerAdapter(ABC):
    """Contract for dispatching render jobs to external/cloud worker fleets.

    Contract:
    - `submit_job(job)` accepts a serialized `openscissors.render-job/1` object.
      The adapter must not mutate chunk IDs, spans, frame counts or cache keys,
      must treat the job as immutable, and must not receive process secrets.
    - `job_status(job_id)` returns a JSON object with at least
      `job_id`, `status` and `chunks` where every chunk id/state is preserved.
    - `cancel_job(job_id, reason=None)` is idempotent and cancels all chunks
      that have not completed.
    - `collect_results(job_id)` returns a JSON object mapping each completed
      chunk id to its result and reporting incomplete/failed chunk ids.
    - Adapters that launch processes must build environments with
      `sanitized_environment`; paths supplied to remote workers must be
      relative to the job's root or cache root and validated with
      `scoped_path`/`safe_relative_path`.
    """

    name = "abstract"

    @abstractmethod
    def capabilities(self) -> dict:
        raise NotImplementedError

    @abstractmethod
    def submit_job(self, job: dict, *, environment: Mapping[str, str] | None = None) -> dict:
        raise NotImplementedError

    @abstractmethod
    def job_status(self, job_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def cancel_job(self, job_id: str, *, reason: str | None = None) -> dict:
        raise NotImplementedError

    @abstractmethod
    def collect_results(self, job_id: str) -> dict:
        raise NotImplementedError


class InMemoryWorkerAdapter(CloudWorkerAdapter):
    """Deterministic in-memory adapter for tests and local orchestration.

    An optional `executor(job, environment)` callable receives a deep-copied job
    and the sanitized environment. Without an executor jobs remain queued and
    can be completed through `record_result`/`cancel_job`.
    """

    name = "memory"

    def __init__(
        self,
        *,
        executor: Callable[[dict, dict[str, str]], Any] | None = None,
        environment: Mapping[str, str] | None = None,
    ):
        self.executor = executor
        self.environment = sanitized_environment(extra=environment)
        self._jobs: dict[str, dict] = {}
        self._results: dict[str, dict] = {}
        self._cancelled: set[str] = set()
        self._failed: dict[str, dict] = {}
        self._order: list[str] = []

    def capabilities(self) -> dict:
        return {
            "contract": ADAPTER_CONTRACT,
            "name": self.name,
            "deterministic": True,
            "environment_keys": sorted(self.environment),
            "supports_cancel": True,
            "supports_results": True,
        }

    def submit_job(self, job: dict, *, environment: Mapping[str, str] | None = None) -> dict:
        if not isinstance(job, dict) or job.get("format") != JOB_FORMAT:
            raise WorkerError("Adapter requires a render job record", code="invalid_request")
        job_id = _validate_job_id(job.get("id"))
        if job_id in self._jobs:
            raise WorkerError(f"Job already submitted: {job_id}", code="job_exists")
        snapshot = json.loads(json.dumps(job, allow_nan=False))
        self._jobs[job_id] = snapshot
        self._order.append(job_id)
        env = dict(self.environment)
        if environment is not None:
            env = sanitized_environment(source={}, extra={**env, **dict(environment)})
        self._results[job_id] = {}
        status = "queued"
        result = None
        if self.executor is not None:
            try:
                result = self.executor(snapshot, env)
            except Exception as exc:
                status = "failed"
                error = {
                    "code": "adapter_executor_failed",
                    "message": str(exc)[:2000],
                }
                self._failed[job_id] = error
                result = {"ok": False, "error": error}
            else:
                status = "completed"
                self._results[job_id] = {"executor_result": result}
        return {
            "ok": status != "failed",
            "adapter": self.name,
            "contract": ADAPTER_CONTRACT,
            "accepted": True,
            "job_id": job_id,
            "status": status,
            "job_digest": _sha256_text(_canonical_json(snapshot)),
            "chunks": len(snapshot.get("chunks", [])),
            "environment_keys": sorted(env),
            "result": result,
        }

    def record_result(self, job_id: str, chunk_id: str, result: dict) -> dict:
        job_id = _validate_job_id(job_id)
        chunk_id = _validate_chunk_id(chunk_id)
        if job_id not in self._jobs:
            raise WorkerError("Unknown adapter job", code="job_not_found")
        if job_id in self._cancelled:
            raise WorkerError("Adapter job is cancelled", code="job_cancelled")
        known = {chunk["id"] for chunk in self._jobs[job_id].get("chunks", [])}
        if chunk_id not in known:
            raise WorkerError("Unknown chunk", code="chunk_not_found")
        self._results[job_id][chunk_id] = _jsonable(result, "result")
        return self.job_status(job_id)

    def job_status(self, job_id: str) -> dict:
        job_id = _validate_job_id(job_id)
        if job_id not in self._jobs:
            raise WorkerError("Unknown adapter job", code="job_not_found")
        job = self._jobs[job_id]
        results = self._results.get(job_id, {})
        chunk_ids = [chunk["id"] for chunk in job.get("chunks", [])]
        executor_done = "executor_result" in results
        completed = {chunk_id for chunk_id in chunk_ids if chunk_id in results}
        if job_id in self._cancelled:
            status = "cancelled"
        elif job_id in self._failed:
            status = "failed"
        elif executor_done or (chunk_ids and len(completed) == len(chunk_ids)):
            status = "completed"
        elif completed:
            status = "running"
        else:
            status = "queued"
        chunks = [
            {
                "id": chunk["id"],
                "index": chunk["index"],
                "span": chunk["span"],
                "frames": chunk["frames"],
                "cache_key": chunk["cache_key"],
                "status": (
                    "completed"
                    if executor_done or chunk["id"] in completed
                    else status
                    if status in ("cancelled", "failed")
                    else "pending"
                ),
            }
            for chunk in job.get("chunks", [])
        ]
        payload = {
            "ok": True,
            "adapter": self.name,
            "contract": ADAPTER_CONTRACT,
            "job_id": job_id,
            "status": status,
            "chunks": chunks,
        }
        if job_id in self._failed:
            payload["error"] = dict(self._failed[job_id])
        return payload

    def cancel_job(self, job_id: str, *, reason: str | None = None) -> dict:
        job_id = _validate_job_id(job_id)
        if job_id not in self._jobs:
            raise WorkerError("Unknown adapter job", code="job_not_found")
        already = job_id in self._cancelled
        self._cancelled.add(job_id)
        return {
            "ok": True,
            "adapter": self.name,
            "job_id": job_id,
            "status": "cancelled",
            "duplicate": already,
            "reason": reason,
        }

    def collect_results(self, job_id: str) -> dict:
        job_id = _validate_job_id(job_id)
        if job_id not in self._jobs:
            raise WorkerError("Unknown adapter job", code="job_not_found")
        job = self._jobs[job_id]
        provided = self._results.get(job_id, {})
        if "executor_result" in provided:
            # Executor returns a whole-job result rather than per-chunk outputs.
            missing: list[str] = []
        else:
            missing = [
                chunk["id"]
                for chunk in job.get("chunks", [])
                if chunk["id"] not in provided
            ]
        payload = {
            "ok": (
                not missing
                and job_id not in self._cancelled
                and job_id not in self._failed
            ),
            "adapter": self.name,
            "job_id": job_id,
            "status": self.job_status(job_id)["status"],
            "results": provided,
            "missing_chunks": missing,
            "cancelled": job_id in self._cancelled,
        }
        if job_id in self._failed:
            payload["error"] = dict(self._failed[job_id])
        return payload


# ---------------------------------------------------------------------------
# Optional CLI registration helpers


def add_commands(commands) -> None:
    parser = commands.add_parser("worker", help="Chunked/distributed render workers")
    sub = parser.add_subparsers(dest="worker_action", required=True)
    render = sub.add_parser("render", help="Run a complete local chunked render")
    render.add_argument("output", type=Path)
    render.add_argument("--sequence", default="main")
    render.add_argument("--chunks", type=int)
    render.add_argument("--chunk-frames", type=int)
    render.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    render.add_argument("--no-avoid-transitions", action="store_true")
    render.add_argument("--cache-dir", type=Path)
    render.add_argument("--state-dir", type=Path)
    render.add_argument("--overwrite", action="store_true")
    render.add_argument("--keep-state", action="store_true")
    render.add_argument("--no-verify", action="store_true")
    status = sub.add_parser("status", help="Show a persisted worker job")
    status.add_argument("--state-dir", type=Path, required=True)
    status.add_argument("job_id")
    jobs = sub.add_parser("jobs", help="List persisted worker jobs")
    jobs.add_argument("--state-dir", type=Path, required=True)
    cancel = sub.add_parser("cancel", help="Cancel a persisted worker job")
    cancel.add_argument("--state-dir", type=Path, required=True)
    cancel.add_argument("job_id")
    cancel.add_argument("--reason")
    assemble = sub.add_parser("assemble", help="Assemble a completed job's chunks")
    assemble.add_argument("--state-dir", type=Path, required=True)
    assemble.add_argument("job_id")
    assemble.add_argument("output", type=Path)
    assemble.add_argument("--cache-dir", type=Path)
    assemble.add_argument("--overwrite", action="store_true")
    compare = sub.add_parser("compare", help="Compare joined and continuous renders")
    compare.add_argument("joined", type=Path)
    compare.add_argument("continuous", type=Path)
    compare.add_argument("--sample-frames", type=int, default=8)
    env = sub.add_parser("env", help="Show the sanitized environment for a worker")
    env.add_argument("--set", dest="extra", action="append", default=[], metavar="KEY=VALUE")


def execute(store, args) -> dict:
    action = getattr(args, "worker_action", None) or getattr(args, "action", None)
    if action == "render":
        project = store.load()
        window = None
        if getattr(args, "window", None):
            seq = project.sequence(args.sequence)
            window = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        return local_render(
            project,
            args.sequence,
            args.output,
            root=store.path.parent,
            state_dir=args.state_dir,
            cache_dir=args.cache_dir,
            chunks=args.chunks,
            chunk_frames=args.chunk_frames,
            window=window,
            avoid_transitions=not args.no_avoid_transitions,
            overwrite=args.overwrite,
            keep_state=args.keep_state,
            verify_assembly=not args.no_verify,
        )
    if action == "status":
        coordinator = RenderCoordinator(args.state_dir)
        return {"ok": True, "job": coordinator.job_summary(args.job_id)}
    if action == "jobs":
        coordinator = RenderCoordinator(args.state_dir)
        return {"ok": True, "jobs": coordinator.list_jobs()}
    if action == "cancel":
        coordinator = RenderCoordinator(args.state_dir)
        return coordinator.cancel(args.job_id, reason=args.reason)
    if action == "assemble":
        coordinator = RenderCoordinator(args.state_dir)
        return coordinator.assemble(
            args.job_id,
            args.output,
            cache_dir=args.cache_dir,
            overwrite=args.overwrite,
        )
    if action == "compare":
        return compare_renders(
            args.joined, args.continuous, sample_frames=args.sample_frames
        )
    if action == "env":
        extra = {}
        for item in getattr(args, "extra", []) or []:
            if "=" not in item:
                raise ValueError("--set expects KEY=VALUE")
            key, value = item.split("=", 1)
            extra[key] = value
        return {"ok": True, "environment": sanitized_environment(extra=extra)}
    raise ValueError(f"Unknown worker action: {action}")
