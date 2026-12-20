"""Bundling, chunked local rendering and cloud-worker adapters for scenes."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import numpy as np
from filelock import FileLock

from ..timing import Record
from .evaluate import SceneEvaluator, _is_cancelled
from .render import _check_output, _install, _progress, _wait_process, render_audio
from .schema import (
    CaptionsLayer,
    CardLayer,
    Layer,
    Scene,
    TextLayer,
    _walk_layers,
    canonical_scene_json,
    resolve_props,
)

CHUNK_CODEC = "ffv1"
CHUNK_PIXEL_FORMAT = "rgba"


class ChunkJob(Record):
    """Machine-readable work envelope for one frame-range chunk."""

    index: int
    output_name: str
    scene: dict[str, Any]
    scene_digest: str
    props: dict[str, Any] = {}
    root: str
    width: int | None = None
    height: int | None = None
    transparent: bool = False
    start_frame: int
    end_frame: int
    codec: str = CHUNK_CODEC
    pixel_format: str = CHUNK_PIXEL_FORMAT
    idempotency_key: str = ""


class ChunkResult(Record):
    """Result metadata returned by a chunk worker."""

    index: int
    output_name: str
    frames: int
    bytes: int
    sha256: str
    attempts: int = 1
    error: str | None = None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _render_chunk_files(
    evaluator: SceneEvaluator,
    start: int,
    end: int,
    output: Path,
    *,
    cancelled: Any = None,
) -> int:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.parent / f".tmp-{uuid.uuid4().hex}.mkv"
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-s",
        f"{evaluator.width}x{evaluator.height}",
        "-r",
        str(evaluator.fps),
        "-i",
        "-",
        "-an",
        "-c:v",
        CHUNK_CODEC,
        "-pix_fmt",
        CHUNK_PIXEL_FORMAT,
        str(temporary),
    ]
    count = 0
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log
        )
        assert proc.stdin is not None
        try:
            for frame in range(start, end):
                if _is_cancelled(cancelled):
                    raise InterruptedError("Scene render cancelled")
                array = evaluator.frame(frame)
                proc.stdin.write(np.ascontiguousarray(array).tobytes())
                count += 1
            proc.stdin.close()
            _wait_process(proc, cancelled, log)
            os.replace(temporary, output)
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if temporary.exists():
                temporary.unlink()
            raise
    return count


def execute_chunk_job(
    job_data: dict[str, Any],
    work_dir: Path | str,
    cancelled: Any = None,
) -> dict[str, Any]:
    """Worker entry point: validate an envelope and render one lossless chunk."""
    job = ChunkJob.model_validate(job_data)
    if Path(job.output_name).name != job.output_name or not job.output_name:
        raise ValueError("Chunk output_name must be a plain filename")
    if job.codec != CHUNK_CODEC or job.pixel_format != CHUNK_PIXEL_FORMAT:
        raise ValueError("Chunk jobs require lossless FFV1 RGBA encoding")
    scene = Scene.model_validate(job.scene)
    canonical = canonical_scene_json(scene)
    if hashlib.sha256(canonical.encode()).hexdigest() != job.scene_digest:
        raise ValueError("Chunk job scene digest does not match its payload")
    resolved_props = resolve_props(scene, job.props)
    directory = Path(work_dir)
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / job.output_name
    with SceneEvaluator(
        scene,
        props=resolved_props,
        root=job.root,
        width=job.width,
        height=job.height,
        transparent=job.transparent,
        cancelled=cancelled,
    ) as evaluator:
        evaluator.validate_assets()
        if job.start_frame < 0 or job.end_frame <= job.start_frame:
            raise ValueError("Chunk frame range must be nonempty and non-negative")
        if job.end_frame > evaluator.duration:
            raise ValueError(
                f"Chunk range [{job.start_frame}, {job.end_frame}) exceeds scene duration {evaluator.duration}"
            )
        count = _render_chunk_files(
            evaluator, job.start_frame, job.end_frame, output, cancelled=cancelled
        )
    size = output.stat().st_size
    result = ChunkResult(
        index=job.index,
        output_name=job.output_name,
        frames=count,
        bytes=size,
        sha256=_sha256_file(output),
    )
    return result.model_dump(mode="json")


@runtime_checkable
class ChunkAdapter(Protocol):
    """Minimal durable queue contract for remote/cloud chunk workers."""

    def submit(self, job: dict[str, Any]) -> str: ...

    def poll(self, job_id: str) -> str: ...

    def result(self, job_id: str) -> dict[str, Any] | None: ...

    def fetch(self, job_id: str, destination: Path) -> Path: ...

    def cancel(self, job_id: str) -> None: ...


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Publish a file through a same-directory temporary and atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
    if os.name == "posix":
        try:
            directory = os.open(path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory)
        except OSError:
            pass
        finally:
            os.close(directory)


def _atomic_write_json(path: Path, payload: Any) -> None:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf8")
    _atomic_write_bytes(path, data)


class DirectoryQueueAdapter:
    """Durable filesystem envelope queue with an optional inline worker runner.

    Envelopes are plain JSON records that a remote worker fleet can pick up.
    All publication uses fsynced temporary files and atomic renames, so readers
    never observe partial JSON or an output artifact without its metadata.
    Exclusive claims use per-job file locks; abandoned claims are recovered
    once their lease expires or their owner process is gone. Resubmitting a job
    with the same idempotency key reuses an in-flight or completed job, while a
    failed or cancelled key starts a fresh attempt and a conflicting payload is
    rejected.
    """

    TERMINAL_DIRS = ("done", "failed", "cancelled")

    def __init__(
        self,
        directory: Path | str,
        *,
        auto_run: bool = True,
        runner=None,
        claim_lease_seconds: float = 300.0,
    ):
        self.root = Path(directory).resolve()
        self.auto_run = auto_run
        self.runner = runner or execute_chunk_job
        if not isinstance(claim_lease_seconds, (int, float)) or not (
            claim_lease_seconds > 0
        ):
            raise ValueError("claim_lease_seconds must be positive")
        self.claim_lease_seconds = float(claim_lease_seconds)
        for name in (
            "queue",
            "work",
            "done",
            "failed",
            "cancelled",
            "claims",
            "locks",
            "index",
        ):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self._results: dict[str, dict[str, Any]] = {}
        self._cleanup_orphans()

    def _envelope_path(self, job_id: str) -> Path:
        return self.root / "queue" / f"{job_id}.json"

    def _claim_path(self, job_id: str) -> Path:
        return self.root / "claims" / f"{job_id}.json"

    def _job_lock(self, job_id: str) -> FileLock:
        return FileLock(self.root / "locks" / f"job-{job_id}.lock", timeout=30.0)

    def _terminal_state(self, job_id: str) -> str | None:
        for name in self.TERMINAL_DIRS:
            if (self.root / name / f"{job_id}.json").is_file():
                return name
        return None

    def _state(self, job_id: str) -> str:
        terminal = self._terminal_state(job_id)
        if terminal is not None:
            return terminal
        if self._claim_path(job_id).is_file():
            return "running"
        if self._envelope_path(job_id).is_file():
            return "queued"
        if (self.root / "work" / job_id).exists():
            return "running"
        return "unknown"

    def submit(self, job: dict[str, Any]) -> str:
        if not isinstance(job, dict):
            raise ValueError("Queue jobs must be JSON objects")
        materialized = dict(job)
        existing_key = materialized.get("idempotency_key")
        if not isinstance(existing_key, str) or not existing_key:
            materialized["idempotency_key"] = hashlib.sha256(
                json.dumps(job, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
        key = materialized["idempotency_key"]
        key_digest = hashlib.sha256(key.encode("utf8")).hexdigest()
        payload_digest = hashlib.sha256(
            json.dumps(
                {
                    name: value
                    for name, value in materialized.items()
                    if name != "idempotency_key"
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        index_path = self.root / "index" / f"{key_digest}.json"
        with FileLock(self.root / "locks" / f"idem-{key_digest}.lock", timeout=30.0):
            existing = None
            if index_path.is_file():
                try:
                    existing = json.loads(index_path.read_text(encoding="utf8"))
                except (OSError, json.JSONDecodeError):
                    existing = None
            if isinstance(existing, dict) and isinstance(existing.get("job_id"), str):
                if existing.get("payload_sha256") != payload_digest:
                    raise ValueError(
                        "Idempotency key was reused with a different job payload"
                    )
                job_id = existing["job_id"]
                if self._state(job_id) in ("queued", "running", "done"):
                    if self.auto_run and self._state(job_id) == "queued":
                        self._claim_and_run(job_id)
                    return job_id
            job_id = f"job-{uuid.uuid4().hex[:16]}"
            _atomic_write_json(
                index_path,
                {
                    "schema_version": 1,
                    "idempotency_key": key,
                    "payload_sha256": payload_digest,
                    "job_id": job_id,
                },
            )
            envelope = {"job_id": job_id, "job": materialized, "status": "queued"}
            _atomic_write_json(self._envelope_path(job_id), envelope)
        if self.auto_run:
            self._claim_and_run(job_id)
        return job_id

    def _claim_job(self, job_id: str) -> dict[str, Any] | None:
        with self._job_lock(job_id):
            if self._terminal_state(job_id):
                return None
            envelope_path = self._envelope_path(job_id)
            if not envelope_path.is_file():
                return None
            try:
                envelope = json.loads(envelope_path.read_text(encoding="utf8"))
            except FileNotFoundError:
                return None
            job = envelope.get("job") if isinstance(envelope, dict) else None
            if not isinstance(job, dict):
                job = {}
            token = uuid.uuid4().hex
            claim = {
                "schema_version": 1,
                "job_id": job_id,
                "idempotency_key": job.get("idempotency_key"),
                "job": job,
                "claimed_at": time.time(),
                "pid": os.getpid(),
                "token": token,
            }
            _atomic_write_json(self._claim_path(job_id), claim)
            envelope_path.unlink(missing_ok=True)
            return claim

    def _claim_and_run(self, job_id: str) -> None:
        claim = self._claim_job(job_id)
        if claim is not None:
            self._run(job_id, claim.get("job", {}), claim.get("token"))
            return
        deadline = time.monotonic() + max(30.0, self.claim_lease_seconds)
        while time.monotonic() < deadline:
            if self._terminal_state(job_id):
                return
            time.sleep(0.005)

    def _heartbeat(self, claim_path: Path, stop: threading.Event) -> None:
        interval = max(0.02, self.claim_lease_seconds / 3.0)
        while not stop.wait(interval):
            try:
                os.utime(claim_path, None)
            except OSError:
                return

    def _publish_failed(self, job_id: str, job: dict[str, Any], exc: BaseException) -> None:
        record = {
            "job_id": job_id,
            "index": job.get("index") if isinstance(job, dict) else None,
            "error": f"{type(exc).__name__}: {exc}",
        }
        with self._job_lock(job_id):
            if self._terminal_state(job_id) is None:
                _atomic_write_json(self.root / "failed" / f"{job_id}.json", record)

    def _run(
        self,
        job_id: str,
        job: dict[str, Any],
        token: str | None = None,
    ) -> None:
        work = self.root / "work" / job_id
        work.mkdir(parents=True, exist_ok=True)
        claim_path = self._claim_path(job_id)
        stop = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat, args=(claim_path, stop), daemon=True
        )
        heartbeat.start()
        interrupted = False
        try:
            result = self.runner(job, work)
            if not isinstance(result, dict):
                raise ValueError("Chunk runner must return a result object")
            output_name = result.get("output_name")
            if (
                not isinstance(output_name, str)
                or not output_name
                or Path(output_name).name != output_name
            ):
                raise ValueError("Chunk runner returned an unsafe output_name")
            output = work / output_name
            if not output.is_file():
                raise FileNotFoundError(
                    f"Chunk runner did not produce declared output {output_name}"
                )
            with self._job_lock(job_id):
                if self._terminal_state(job_id) is not None:
                    return
                destination = self.root / "done" / f"{job_id}.mkv"
                if os.name == "posix":
                    try:
                        with output.open("rb") as handle:
                            os.fsync(handle.fileno())
                    except OSError:
                        pass
                os.replace(output, destination)
                record = {**result, "job_id": job_id}
                try:
                    _atomic_write_json(
                        self.root / "done" / f"{job_id}.json", record
                    )
                except BaseException:
                    destination.unlink(missing_ok=True)
                    raise
                self._results[job_id] = record
        except (KeyboardInterrupt, SystemExit):
            interrupted = True
            raise
        except BaseException as exc:
            self._publish_failed(job_id, job, exc)
        finally:
            stop.set()
            heartbeat.join(timeout=1.0)
            shutil.rmtree(work, ignore_errors=True)
            if not interrupted:
                with self._job_lock(job_id):
                    claim_path.unlink(missing_ok=True)

    @staticmethod
    def _claim_is_stale(
        claim_path: Path, claim: Any, lease_seconds: float
    ) -> bool:
        try:
            age = time.time() - claim_path.stat().st_mtime
        except OSError:
            return False
        if age > lease_seconds:
            return True
        pid = claim.get("pid") if isinstance(claim, dict) else None
        if isinstance(pid, int) and os.name == "posix" and pid != os.getpid():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            except OSError:
                return False
        return False

    def _recover_stale_claims(self) -> list[str]:
        reclaimed: list[str] = []
        for claim_path in sorted((self.root / "claims").glob("*.json")):
            job_id = claim_path.stem
            try:
                observed = json.loads(claim_path.read_text(encoding="utf8"))
            except (OSError, json.JSONDecodeError):
                observed = None
            if (
                observed is not None
                and not self._claim_is_stale(
                    claim_path, observed, self.claim_lease_seconds
                )
                and self._terminal_state(job_id) is None
            ):
                continue
            with self._job_lock(job_id):
                if not claim_path.is_file():
                    continue
                try:
                    claim = json.loads(claim_path.read_text(encoding="utf8"))
                except (OSError, json.JSONDecodeError):
                    claim = None
                if self._terminal_state(job_id) is not None:
                    claim_path.unlink(missing_ok=True)
                    shutil.rmtree(self.root / "work" / job_id, ignore_errors=True)
                    continue
                if not self._claim_is_stale(
                    claim_path, claim, self.claim_lease_seconds
                ):
                    continue
                envelope_path = self._envelope_path(job_id)
                if isinstance(claim, dict) and isinstance(claim.get("job"), dict):
                    if not envelope_path.exists():
                        _atomic_write_json(
                            envelope_path,
                            {
                                "job_id": job_id,
                                "job": claim["job"],
                                "status": "queued",
                                "recovered": True,
                            },
                        )
                claim_path.unlink(missing_ok=True)
                shutil.rmtree(self.root / "work" / job_id, ignore_errors=True)
                reclaimed.append(job_id)
        return reclaimed

    def _cleanup_orphans(self) -> list[str]:
        removed: list[str] = []
        done_dir = self.root / "done"
        for artifact in sorted(done_dir.glob("*.mkv")):
            job_id = artifact.stem
            if (done_dir / f"{job_id}.json").is_file():
                continue
            with self._job_lock(job_id):
                if not artifact.exists():
                    continue
                if not (done_dir / f"{job_id}.json").is_file():
                    artifact.unlink(missing_ok=True)
                    removed.append(job_id)
        for record in sorted(done_dir.glob("*.json")):
            job_id = record.stem
            if (done_dir / f"{job_id}.mkv").is_file():
                continue
            with self._job_lock(job_id):
                if not record.exists():
                    continue
                if not (done_dir / f"{job_id}.mkv").is_file():
                    record.unlink(missing_ok=True)
                    if job_id not in removed:
                        removed.append(job_id)
        work_dir = self.root / "work"
        for work in sorted(work_dir.iterdir()):
            if not work.is_dir():
                continue
            job_id = work.name
            with self._job_lock(job_id):
                if not (
                    self._claim_path(job_id).is_file()
                    or self._envelope_path(job_id).is_file()
                ):
                    shutil.rmtree(work, ignore_errors=True)
        return removed

    def recover(self) -> dict[str, Any]:
        """Reclaim abandoned claims and remove orphaned outputs or work dirs."""
        reclaimed = self._recover_stale_claims()
        orphans = self._cleanup_orphans()
        return {"reclaimed": reclaimed, "orphans_removed": orphans}

    def drain_once(self) -> str | None:
        """Process the oldest queued envelope; returns its job id or None."""
        self._recover_stale_claims()
        for path in sorted((self.root / "queue").glob("*.json")):
            job_id = path.stem
            claim = self._claim_job(job_id)
            if claim is None:
                continue
            self._run(job_id, claim.get("job", {}), claim.get("token"))
            return job_id
        self._cleanup_orphans()
        return None

    def drain_all(self) -> int:
        count = 0
        while self.drain_once() is not None:
            count += 1
        return count

    def poll(self, job_id: str) -> str:
        return self._state(job_id)

    def result(self, job_id: str) -> dict[str, Any] | None:
        for name in ("done", "failed"):
            path = self.root / name / f"{job_id}.json"
            if path.is_file():
                try:
                    return json.loads(path.read_text(encoding="utf8"))
                except FileNotFoundError:
                    continue
        return None

    def fetch(self, job_id: str, destination: Path) -> Path:
        source = self.root / "done" / f"{job_id}.mkv"
        if not source.is_file():
            raise FileNotFoundError(f"Chunk job {job_id} has no completed output")
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    def cancel(self, job_id: str) -> None:
        with self._job_lock(job_id):
            if self._terminal_state(job_id) is not None:
                return
            _atomic_write_json(
                self.root / "cancelled" / f"{job_id}.json",
                {"job_id": job_id, "status": "cancelled"},
            )
            self._envelope_path(job_id).unlink(missing_ok=True)


class HttpQueueError(RuntimeError):
    """Raised when an HTTP chunk queue returns an invalid or failed response."""


class HttpQueueAdapter:
    """HTTP control-plane adapter for remote chunk queues.

    The wire contract is deliberately small and mirrors ``ChunkAdapter``:
    ``POST /jobs``, ``GET /jobs/<id>``, ``GET /jobs/<id>/result``,
    ``GET /jobs/<id>/output`` and ``POST /jobs/<id>/cancel``. Credentials are
    sent only in the ``Authorization`` header and are never logged or embedded
    in an exception message.
    """

    _STATES = ("queued", "running", "done", "failed", "cancelled")
    _ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 30.0,
    ):
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("HttpQueueAdapter requires an absolute http(s) base URL")
        if "?" in base_url or "#" in base_url:
            raise ValueError("HttpQueueAdapter base URL must not contain a query or fragment")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise ValueError("HTTP timeout must be positive")

    def _request(
        self,
        method: str,
        suffix: str,
        *,
        body: dict[str, Any] | None = None,
        allow_missing: bool = False,
    ) -> bytes | None:
        url = f"{self.base_url}{suffix}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf8")
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except HTTPError as exc:
            if allow_missing and exc.code == 404:
                return None
            # Do not include headers or the URL query in the error message.
            raise HttpQueueError(
                f"HTTP queue {method} {suffix} failed with status {exc.code}"
            ) from None
        except URLError as exc:
            raise HttpQueueError(
                f"HTTP queue {method} {suffix} failed: {type(exc.reason).__name__}"
            ) from None

    @staticmethod
    def _json(payload: bytes | None, operation: str) -> Any:
        if payload is None:
            return None
        try:
            return json.loads(payload.decode("utf8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HttpQueueError(f"HTTP queue {operation} returned invalid JSON") from exc

    def _validate_id(self, job_id: str) -> str:
        if not isinstance(job_id, str) or not self._ID.match(job_id):
            raise ValueError("Invalid HTTP queue job id")
        return job_id

    def submit(self, job: dict[str, Any]) -> str:
        payload = self._json(
            self._request("POST", "/jobs", body={"job": dict(job)}), "submit"
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("job_id"), str):
            raise HttpQueueError("HTTP queue submit response is missing job_id")
        return self._validate_id(payload["job_id"])

    def poll(self, job_id: str) -> str:
        path = f"/jobs/{self._validate_id(job_id)}"
        payload = self._json(self._request("GET", path), "poll")
        if not isinstance(payload, dict) or payload.get("status") not in self._STATES:
            raise HttpQueueError("HTTP queue poll response has an invalid status")
        return payload["status"]

    def result(self, job_id: str) -> dict[str, Any] | None:
        identifier = self._validate_id(job_id)
        payload = self._json(
            self._request("GET", f"/jobs/{identifier}/result", allow_missing=True),
            "result",
        )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise HttpQueueError("HTTP queue result response must be an object")
        return payload

    def fetch(self, job_id: str, destination: Path) -> Path:
        identifier = self._validate_id(job_id)
        payload = self._request("GET", f"/jobs/{identifier}/output")
        if payload is None:
            raise FileNotFoundError(f"HTTP chunk job {identifier} has no output")
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_bytes(payload)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()
        return destination

    def cancel(self, job_id: str) -> None:
        identifier = self._validate_id(job_id)
        self._request("POST", f"/jobs/{identifier}/cancel", body={"job_id": identifier})


def _make_jobs(
    scene: Scene,
    *,
    props: dict[str, Any] | None,
    root: Path,
    width: int | None,
    height: int | None,
    transparent: bool,
    start: int,
    end: int | None,
    chunk_size: int,
) -> tuple[list[ChunkJob], int, int, int, Fraction]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    resolved_props = resolve_props(scene, props)
    with SceneEvaluator(
        scene,
        props=resolved_props,
        root=root,
        width=width,
        height=height,
        transparent=transparent,
    ) as evaluator:
        evaluator.validate_assets()
        final = evaluator.duration if end is None else int(end)
        first = int(start)
        if first < 0 or final <= first or final > evaluator.duration:
            raise ValueError(
                f"Chunk range [{first}, {final}) must be nonempty inside [0, {evaluator.duration})"
            )
        effective_width, effective_height, fps = (
            evaluator.width,
            evaluator.height,
            evaluator.fps,
        )
    canonical = canonical_scene_json(scene)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    scene_json = json.loads(canonical)
    jobs: list[ChunkJob] = []
    index = 0
    for cursor in range(first, final, chunk_size):
        chunk_end = min(final, cursor + chunk_size)
        jobs.append(
            ChunkJob(
                index=index,
                output_name=f"chunk_{index:05d}.mkv",
                scene=scene_json,
                scene_digest=digest,
                props=resolved_props,
                root=str(root.resolve()),
                width=width,
                height=height,
                transparent=transparent,
                start_frame=cursor,
                end_frame=chunk_end,
            )
        )
        index += 1
    return jobs, effective_width, effective_height, final - first, fps


def _concat_chunks(chunks: list[Path], output: Path) -> None:
    listing = output.parent / f"concat-{uuid.uuid4().hex}.txt"
    with listing.open("w", encoding="utf8") as handle:
        for path in chunks:
            escaped = str(path.resolve()).replace("'", "'\\''")
            handle.write(f"file '{escaped}'\n")
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(listing),
        "-map",
        "0:v:0",
        "-c",
        "copy",
        str(output),
    ]
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log
        )
        _wait_process(proc, None, log)
    listing.unlink()


def _finalize_delivery(
    staged: Path,
    destination: Path,
    *,
    scene: Scene,
    props: dict[str, Any] | None,
    root: Path,
    mux_audio: bool,
    overwrite: bool,
    cancelled: Any,
) -> None:
    suffix = destination.suffix.lower()
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        work = Path(temporary)
        if suffix in ("", ".mkv") and not mux_audio:
            _install(staged, destination, overwrite)
            return
        current = work / "video.mkv"
        shutil.copyfile(staged, current)
        if suffix not in ("", ".mkv"):
            encoded = work / f"video_encoded{suffix or '.mp4'}"
            args = [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(current),
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                str(encoded),
            ]
            with tempfile.TemporaryFile() as log:
                proc = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log
                )
                _wait_process(proc, cancelled, log)
            current = encoded
        if mux_audio:
            wav = work / "audio.wav"
            render_audio(scene, wav, props=props, root=root, cancelled=cancelled)
            muxed = work / f"muxed{suffix or '.mkv'}"
            audio_codec = "aac" if suffix in (".mp4", ".m4v", ".mov") else "pcm_s16le"
            args = [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(current),
                "-i",
                str(wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                audio_codec,
                str(muxed),
            ]
            with tempfile.TemporaryFile() as log:
                proc = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log
                )
                _wait_process(proc, cancelled, log)
            current = muxed
        _install(current, destination, overwrite)


def render_scene_chunks(
    scene: Scene,
    output: Path | str,
    *,
    props: dict[str, Any] | None = None,
    root: Path | str = ".",
    width: int | None = None,
    height: int | None = None,
    transparent: bool = False,
    start: int = 0,
    end: int | None = None,
    chunk_size: int = 8,
    workers: int = 1,
    retries: int = 0,
    adapter: ChunkAdapter | None = None,
    mux_audio: bool = False,
    overwrite: bool = False,
    cancelled: Any = None,
    progress=None,
    poll_interval: float = 0.01,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Render chunks locally or through a cloud adapter and join them.

    Local chunks are rendered losslessly with FFV1 RGBA and joined by FFmpeg's
    concat demuxer with stream copy. A non-MKV destination is encoded from the
    concatenated lossless master. Retries resubmit failed chunks.
    """
    destination = _check_output(Path(output), overwrite)
    if workers <= 0:
        raise ValueError("workers must be positive")
    if retries < 0:
        raise ValueError("retries cannot be negative")
    root_path = Path(root).resolve()
    jobs, width_value, height_value, total_frames, fps = _make_jobs(
        scene,
        props=props,
        root=root_path,
        width=width,
        height=height,
        transparent=transparent,
        start=start,
        end=end,
        chunk_size=chunk_size,
    )
    resolved_props = resolve_props(scene, props)
    attempts: dict[int, int] = {job.index: 0 for job in jobs}
    completed_frames = 0
    started = time.monotonic()

    def check_timeout() -> None:
        if timeout is not None and time.monotonic() - started > timeout:
            raise TimeoutError("Distributed scene render timed out")

    with tempfile.TemporaryDirectory(
        prefix=".scene-chunks-", dir=destination.parent
    ) as temporary:
        work = Path(temporary)
        outputs: dict[int, Path] = {}
        if adapter is None:
            if workers == 1:
                for job in jobs:
                    while True:
                        if _is_cancelled(cancelled):
                            raise InterruptedError("Scene render cancelled")
                        attempts[job.index] += 1
                        chunk_dir = work / f"chunk-{job.index:05d}"
                        try:
                            result = execute_chunk_job(
                                job.model_dump(mode="json"), chunk_dir, cancelled
                            )
                            outputs[job.index] = chunk_dir / result["output_name"]
                            completed_frames += result["frames"]
                            _progress(
                                progress,
                                "chunk",
                                completed_frames,
                                total_frames,
                            )
                            break
                        except InterruptedError:
                            raise
                        except Exception as exc:
                            if attempts[job.index] > retries:
                                raise ValueError(
                                    f"Chunk {job.index} failed after {attempts[job.index]} attempts: {exc}"
                                ) from exc
            else:
                with concurrent.futures.ProcessPoolExecutor(
                    max_workers=min(workers, len(jobs)),
                    mp_context=multiprocessing.get_context("spawn"),
                ) as pool:
                    pending = {
                        pool.submit(
                            execute_chunk_job,
                            job.model_dump(mode="json"),
                            str(work / f"chunk-{job.index:05d}"),
                        ): job
                        for job in jobs
                    }
                    while pending:
                        if _is_cancelled(cancelled):
                            for future in pending:
                                future.cancel()
                            raise InterruptedError("Scene render cancelled")
                        check_timeout()
                        done, _ = concurrent.futures.wait(
                            pending, timeout=poll_interval, return_when=concurrent.futures.FIRST_COMPLETED
                        )
                        for future in done:
                            job = pending.pop(future)
                            try:
                                result = future.result()
                            except Exception as exc:
                                attempts[job.index] += 1
                                if attempts[job.index] > retries:
                                    raise ValueError(
                                        f"Chunk {job.index} failed after {attempts[job.index]} attempts: {exc}"
                                    ) from exc
                                pending[
                                    pool.submit(
                                        execute_chunk_job,
                                        job.model_dump(mode="json"),
                                        str(work / f"chunk-{job.index:05d}"),
                                    )
                                ] = job
                                continue
                            attempts[job.index] = attempts[job.index] or 1
                            outputs[job.index] = (
                                work / f"chunk-{job.index:05d}" / result["output_name"]
                            )
                            completed_frames += result["frames"]
                            _progress(progress, "chunk", completed_frames, total_frames)
        else:
            job_ids: dict[int, str] = {}
            try:
                for job in jobs:
                    if _is_cancelled(cancelled):
                        raise InterruptedError("Scene render cancelled")
                    attempts[job.index] += 1
                    job_ids[job.index] = adapter.submit(job.model_dump(mode="json"))
                while job_ids:
                    if _is_cancelled(cancelled):
                        raise InterruptedError("Scene render cancelled")
                    check_timeout()
                    for index in list(job_ids):
                        job_id = job_ids[index]
                        state = adapter.poll(job_id)
                        if state == "done":
                            result = adapter.result(job_id)
                            if result is None:
                                raise ValueError(f"Adapter lost result for {job_id}")
                            fetched = adapter.fetch(
                                job_id,
                                work / f"chunk-{index:05d}" / result["output_name"],
                            )
                            outputs[index] = fetched
                            completed_frames += int(result["frames"])
                            _progress(
                                progress, "chunk", completed_frames, total_frames
                            )
                            del job_ids[index]
                        elif state in ("failed", "cancelled"):
                            result = adapter.result(job_id) or {}
                            del job_ids[index]
                            if attempts[index] > retries:
                                raise ValueError(
                                    f"Chunk {index} failed after {attempts[index]} attempts: "
                                    f"{result.get('error', state)}"
                                )
                            attempts[index] += 1
                            job = jobs[index]
                            if state == "cancelled":
                                raise InterruptedError("Scene render cancelled")
                            job_ids[index] = adapter.submit(
                                job.model_dump(mode="json")
                            )
                    if job_ids:
                        time.sleep(poll_interval)
            except BaseException:
                for pending_id in job_ids.values():
                    try:
                        adapter.cancel(pending_id)
                    except Exception:
                        pass
                raise
        if len(outputs) != len(jobs):
            raise RuntimeError("Chunk renderer did not produce every chunk")
        ordered = [outputs[index] for index in sorted(outputs)]
        if len(ordered) == 1:
            staged = work / "staged.mkv"
            shutil.copyfile(ordered[0], staged)
        else:
            staged = work / "staged.mkv"
            _concat_chunks(ordered, staged)
        if _is_cancelled(cancelled):
            raise InterruptedError("Scene render cancelled")
        _finalize_delivery(
            staged,
            destination,
            scene=scene,
            props=resolved_props,
            root=root_path,
            mux_audio=mux_audio,
            overwrite=overwrite,
            cancelled=cancelled,
        )
    _progress(progress, "finished", total_frames, total_frames)
    return {
        "path": str(destination),
        "frames": total_frames,
        "width": width_value,
        "height": height_value,
        "fps": str(fps),
        "chunks": [
            {
                "index": job.index,
                "start": job.start_frame,
                "end": job.end_frame,
                "attempts": attempts[job.index],
            }
            for job in jobs
        ],
        "workers": workers,
        "retries": retries,
        "adapter": type(adapter).__name__ if adapter is not None else "local",
        "bytes": destination.stat().st_size,
    }


render_distributed = render_scene_chunks


# ---------------------------------------------------------------------------
# Scene bundles


def _font_files(layers: tuple[Layer, ...]) -> set[str]:
    fonts: set[str] = set()
    for layer in _walk_layers(layers):
        if isinstance(layer, TextLayer) and layer.font_file:
            fonts.add(layer.font_file)
        elif isinstance(layer, CaptionsLayer):
            for cue in layer.cues:
                if cue.font_file:
                    fonts.add(cue.font_file)
        elif isinstance(layer, CardLayer):
            for line in layer.card.lines:
                if line.font_file:
                    fonts.add(line.font_file)
    return fonts


def _bundle_files(scene: Scene, root: Path) -> list[tuple[str, Path, str | None]]:
    entries: list[tuple[str, Path, str | None]] = []
    seen: set[str] = set()
    for asset in scene.assets:
        base = root.resolve()
        path = (base / asset.path).resolve()
        if not path.is_relative_to(base):
            raise ValueError(f"Scene asset {asset.id} escapes the project root")
        if not path.is_file():
            raise ValueError(f"Missing scene asset {asset.id}: {asset.path}")
        relative = path.relative_to(base).as_posix()
        if relative in seen:
            continue
        seen.add(relative)
        entries.append((relative, path, asset.fingerprint))
    for font in sorted(_font_files(scene.layers)):
        base = root.resolve()
        path = (base / font).resolve()
        if not path.is_relative_to(base):
            raise ValueError(f"Font file escapes the project root: {font}")
        if not path.is_file():
            raise ValueError(f"Missing font file: {font}")
        relative = path.relative_to(base).as_posix()
        if relative in seen:
            continue
        seen.add(relative)
        entries.append((relative, path, None))
    return entries


def bundle_scene(
    scene: Scene,
    output: Path | str,
    *,
    props: dict[str, Any] | None = None,
    root: Path | str = ".",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Bundle a scene, its declared assets and fonts for offline delivery.

    Output is a directory or a deterministic ``.zip`` archive containing
    ``scene.scene.json``, ``bundle.json`` and project-root-relative files. No
    source code is downloaded or executed.
    """
    destination = Path(output).resolve()
    if destination.exists() and not overwrite:
        raise FileExistsError(f"Bundle already exists: {destination}")
    if not destination.parent.is_dir():
        raise ValueError(f"Bundle parent directory does not exist: {destination.parent}")
    root_path = Path(root).resolve()
    resolved_props = resolve_props(scene, props)
    scene_text = canonical_scene_json(scene)
    entries = _bundle_files(scene, root_path)
    records = []
    payload_files: list[tuple[str, Path, bytes | None]] = []
    for relative, path, expected in entries:
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if expected is not None and expected != digest:
            raise ValueError(
                f"Asset fingerprint mismatch for {relative}: expected {expected}, found {digest}"
            )
        records.append(
            {"path": relative, "sha256": digest, "size": len(data), "fingerprint": expected}
        )
        payload_files.append((relative, path, data))
    scene_digest = hashlib.sha256(scene_text.encode()).hexdigest()
    manifest = {
        "schema_version": 1,
        "scene_id": scene.id,
        "scene_digest": scene_digest,
        "props": resolved_props,
        "width": scene.width,
        "height": scene.height,
        "fps": str(scene.fps),
        "duration_in_frames": scene.duration_in_frames,
        "files": records,
    }
    manifest_bytes = json.dumps(
        manifest, sort_keys=True, indent=2, ensure_ascii=False
    ).encode("utf8")
    staged = destination.parent / f".bundle-{uuid.uuid4().hex}"
    try:
        if destination.suffix.lower() == ".zip":
            with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
                def add(name: str, data: bytes) -> None:
                    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(info, data)

                add("scene.scene.json", scene_text.encode())
                add("bundle.json", manifest_bytes)
                for relative, path, data in payload_files:
                    add(relative, data if data is not None else path.read_bytes())
            if destination.exists():
                destination.unlink()
            os.replace(staged, destination)
        else:
            staged.mkdir(parents=True)
            (staged / "scene.scene.json").write_bytes(scene_text.encode())
            (staged / "bundle.json").write_bytes(manifest_bytes)
            for relative, _, data in payload_files:
                target = staged / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data or b"")
            if destination.exists():
                if destination.is_dir():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()
            os.replace(staged, destination)
    except BaseException:
        if staged.exists():
            if staged.is_dir():
                shutil.rmtree(staged, ignore_errors=True)
            else:
                staged.unlink(missing_ok=True)
        raise
    return {
        "path": str(destination),
        "manifest": manifest,
        "bytes": destination.stat().st_size if destination.is_file() else sum(
            path.stat().st_size for path in destination.rglob("*") if path.is_file()
        ),
    }


def verify_bundle(bundle: Path | str) -> dict[str, Any]:
    """Verify a bundle's manifest and every file digest."""
    path = Path(bundle).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Bundle not found: {path}")

    def load(name: str) -> bytes:
        if path.is_dir():
            return (path / name).read_bytes()
        with zipfile.ZipFile(path) as archive:
            return archive.read(name)

    manifest = json.loads(load("bundle.json").decode("utf8"))
    if manifest.get("schema_version") != 1:
        raise ValueError("Unsupported bundle schema version")
    scene_bytes = load("scene.scene.json")
    if hashlib.sha256(scene_bytes).hexdigest() != manifest.get("scene_digest"):
        raise ValueError("Bundle scene digest mismatch")
    for item in manifest.get("files", []):
        data = load(item["path"])
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(f"Bundle file digest mismatch: {item['path']}")
    return manifest


