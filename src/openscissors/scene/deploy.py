"""Bundling, chunked local rendering and cloud-worker adapters for scenes."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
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


class DirectoryQueueAdapter:
    """Durable filesystem envelope queue with an optional inline worker runner.

    Envelopes are plain JSON records that a remote worker fleet can pick up.
    ``auto_run=True`` executes each submitted job in the local worker process,
    which makes the adapter directly useful for local distributed rendering as
    well as a test double for remote control planes.
    """

    def __init__(
        self,
        directory: Path | str,
        *,
        auto_run: bool = True,
        runner=None,
    ):
        self.root = Path(directory).resolve()
        self.auto_run = auto_run
        self.runner = runner or execute_chunk_job
        for name in ("queue", "work", "done", "failed", "cancelled"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self._results: dict[str, dict[str, Any]] = {}

    def _envelope_path(self, job_id: str) -> Path:
        return self.root / "queue" / f"{job_id}.json"

    def _state(self, job_id: str) -> str:
        if (self.root / "done" / f"{job_id}.json").is_file():
            return "done"
        if (self.root / "failed" / f"{job_id}.json").is_file():
            return "failed"
        if (self.root / "cancelled" / f"{job_id}.json").is_file():
            return "cancelled"
        if (self.root / "work" / job_id).exists():
            return "running"
        if self._envelope_path(job_id).is_file():
            return "queued"
        return "unknown"

    def submit(self, job: dict[str, Any]) -> str:
        job_id = f"job-{uuid.uuid4().hex[:16]}"
        materialized = dict(job)
        materialized.setdefault(
            "idempotency_key",
            hashlib.sha256(
                json.dumps(job, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        )
        envelope = {"job_id": job_id, "job": materialized, "status": "queued"}
        path = self._envelope_path(job_id)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(envelope, sort_keys=True, separators=(",", ":")),
            encoding="utf8",
        )
        os.replace(temporary, path)
        if self.auto_run:
            self._run(job_id, materialized)
        return job_id

    def _run(self, job_id: str, job: dict[str, Any]) -> None:
        envelope = self._envelope_path(job_id)
        if envelope.exists():
            envelope.unlink()
        work = self.root / "work" / job_id
        work.mkdir(parents=True, exist_ok=True)
        try:
            result = self.runner(job, work)
            output = work / result["output_name"]
            destination = self.root / "done" / f"{job_id}.mkv"
            os.replace(output, destination)
            record = {**result, "job_id": job_id}
            (self.root / "done" / f"{job_id}.json").write_text(
                json.dumps(record, sort_keys=True, separators=(",", ":")),
                encoding="utf8",
            )
            self._results[job_id] = record
        except BaseException as exc:
            record = {
                "job_id": job_id,
                "index": job.get("index"),
                "error": f"{type(exc).__name__}: {exc}",
            }
            (self.root / "failed" / f"{job_id}.json").write_text(
                json.dumps(record, sort_keys=True, separators=(",", ":")),
                encoding="utf8",
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def drain_once(self) -> str | None:
        """Process the oldest queued envelope; returns its job id or None."""
        queue = sorted((self.root / "queue").glob("*.json"))
        if not queue:
            return None
        path = queue[0]
        envelope = json.loads(path.read_text(encoding="utf8"))
        job_id = envelope["job_id"]
        self._run(job_id, envelope["job"])
        return job_id

    def drain_all(self) -> int:
        count = 0
        while self.drain_once() is not None:
            count += 1
        return count

    def poll(self, job_id: str) -> str:
        return self._state(job_id)

    def result(self, job_id: str) -> dict[str, Any] | None:
        path = self.root / "done" / f"{job_id}.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf8"))
        path = self.root / "failed" / f"{job_id}.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf8"))
        return None

    def fetch(self, job_id: str, destination: Path) -> Path:
        source = self.root / "done" / f"{job_id}.mkv"
        if not source.is_file():
            raise FileNotFoundError(f"Chunk job {job_id} has no completed output")
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        return destination

    def cancel(self, job_id: str) -> None:
        if self.poll(job_id) in ("done", "failed", "cancelled"):
            return
        envelope = self._envelope_path(job_id)
        if envelope.is_file():
            target = self.root / "cancelled" / f"{job_id}.json"
            os.replace(envelope, target)
        else:
            (self.root / "cancelled" / f"{job_id}.json").write_text(
                json.dumps({"job_id": job_id, "status": "cancelled"}),
                encoding="utf8",
            )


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
                    max_workers=min(workers, len(jobs))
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


